"""Transcription provider chain + per-provider circuit breaker.

Mirrors the summary fallback chain (`scribe.pipeline.summary_providers`): each
backend implements the `TranscribeProvider` protocol, and
`transcribe_with_chain` iterates the configured providers in order, consulting a
per-provider `CircuitBreaker` before each call. A trip-relevant failure
(`TranscribeProviderUnavailableError`, `TranscribeProviderUsageLimitError`,
`TranscribeProviderTimeoutError`) is caught and the chain advances to the next
provider; the result records which provider actually served the job.

The primary provider is Vast.ai GPU whisper (`whisper_client.transcribe`). When
Vast offers fail repeatedly (an outage, a thin market, driver mismatches) the
breaker trips and the chain skips Vast for the cooldown window, serving jobs
from the configured fallback instead. Fallbacks are opt-in and cost-capped:

  * `groq`          — Groq hosted whisper-large-v3-turbo (OpenAI-compatible).
  * `openai`        — hosted Whisper API. Both hosted providers are billed per
                      minute; a per-job estimate is checked against a cap
                      before the upload, spend is surfaced on its own metric
                      line, and audio over the upload limit is compressed to
                      Opus / split into slices first.
  * `local-whisper` — CPU `faster-whisper`. Slow but always available; needs no
                      GPU and no network. The dependency is optional — if it is
                      not importable the provider reports unavailable and the
                      chain advances.

The wall-clock guard `TranscribeTimeoutError` (the whole-job budget inside
`whisper_client.transcribe`) is *not* a general fallthrough signal: a job that
already burned its entire transcription budget should fail rather than start
an even slower provider. Only providers marked `fallback_after_timeout` (the
hosted APIs, which answer in seconds) are still tried after it; with none of
them left in the chain the exception propagates unchanged.

Breaker state is in-process; a container restart resets every provider to
`closed`, matching the summary chain's documented contract.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import httpx

from scribe.config import Settings
from scribe.config import settings as default_settings
from scribe.obs import metrics
from scribe.pipeline import ffmpeg, whisper_client
from scribe.pipeline.summary_providers import CircuitBreaker
from scribe.pipeline.whisper_client import (
    TranscribeResult,
    TranscribeTimeoutError,
    VastRateLimitedError,
    WhisperError,
)

__all__ = [
    "CircuitBreaker",
    "GroqTranscribeProvider",
    "LocalWhisperProvider",
    "OpenAITranscribeProvider",
    "PROVIDER_REGISTRY",
    "TranscribeChainError",
    "TranscribeProvider",
    "TranscribeProviderError",
    "TranscribeProviderTimeoutError",
    "TranscribeProviderUnavailableError",
    "TranscribeProviderUsageLimitError",
    "TranscribeRequest",
    "TranscribeResult",
    "VastProvider",
    "build_provider_chain",
    "get_breaker",
    "transcribe_with_chain",
]

log = logging.getLogger("scribe.transcribe_providers")

_STATE_VALUES = {"closed": 0, "half_open": 1, "tripped": 2}
_TRIP_RELEVANT_OUTCOMES = frozenset({"usage_limit", "unavailable", "timeout"})


class TranscribeProviderError(RuntimeError):
    """A transcription provider failed in a way the chain can absorb. The
    chain catches this (and its subclasses) and advances to the next
    provider, treating it like the summary chain treats `ProviderError`."""

    def __init__(self, *, reason: str, details: str = "") -> None:
        msg = f"{reason}: {details}" if details else reason
        super().__init__(msg)
        self.reason = reason
        self.details = details


class TranscribeProviderUsageLimitError(TranscribeProviderError):
    """Provider rejected the call due to a usage cap / cost cap / rate limit."""


class TranscribeProviderUnavailableError(TranscribeProviderError):
    """Provider is unavailable (Vast offers exhausted, 5xx, missing dep, ...)."""


class TranscribeProviderTimeoutError(TranscribeProviderError):
    """A single provider call exceeded its own wall-clock budget."""


class TranscribeChainError(RuntimeError):
    """Every configured provider failed or was skipped (breaker tripped)."""

    def __init__(
        self,
        *,
        reason: str,
        details: str = "",
        attempts: list[tuple[str, str]] | None = None,
    ) -> None:
        msg = f"{reason}: {details}" if details else reason
        super().__init__(msg)
        self.reason = reason
        self.details = details
        self.attempts = list(attempts or [])


@dataclass
class TranscribeRequest:
    """Everything a provider needs to transcribe one job's audio.

    `duration_seconds` is the yt-dlp duration hint (may be None) used by the
    hosted provider to estimate cost before uploading.
    """

    wav: Path
    title: str
    source_url: str
    model_size: str = "large-v3-turbo"
    compute_type: str = "float16"
    language: str = "auto"
    beam_size: int = 5
    duration_seconds: int | None = None


@runtime_checkable
class TranscribeProvider(Protocol):
    """A provider exposes a stable `name` for telemetry plus `transcribe`.

    `transcribe` returns a `TranscribeResult` or raises
    `TranscribeProviderError` for any recoverable failure (so the chain can
    fall through). Hard, non-recoverable conditions (the wall-clock guard)
    should propagate as their original exception type instead.
    """

    name: str

    def transcribe(self, request: TranscribeRequest) -> TranscribeResult: ...


def _classify_error(exc: TranscribeProviderError) -> str:
    """Map a TranscribeProviderError to a metric/breaker outcome label."""
    if isinstance(exc, TranscribeProviderUsageLimitError):
        return "usage_limit"
    if isinstance(exc, TranscribeProviderTimeoutError):
        return "timeout"
    if isinstance(exc, TranscribeProviderUnavailableError):
        return "unavailable"
    return "error"


# ---------- circuit breaker registry -----------------------------------------

_breakers: dict[str, CircuitBreaker] = {}


def get_breaker(name: str) -> CircuitBreaker:
    """Return the module-level breaker for `name`, creating it on first use.

    Configuration is read from `settings` at creation time; like the summary
    chain, in-flight breakers are not reconfigured if settings change later
    (restart-to-reset contract). The reused `CircuitBreaker` primitive lives in
    `summary_providers`, so its monotonic clock is `summary_providers._now`.
    """
    breaker = _breakers.get(name)
    if breaker is None:
        breaker = CircuitBreaker(
            name,
            window_secs=default_settings.transcribe_breaker_window_secs,
            threshold=default_settings.transcribe_breaker_threshold,
            cooldown_secs=default_settings.transcribe_breaker_cooldown_secs,
        )
        _breakers[name] = breaker
        metrics.transcribe_provider_state.labels(provider=name).set(
            _STATE_VALUES[breaker.state]
        )
    return breaker


def _reset_breakers_for_test() -> None:
    """Drop all in-process breakers. Test-only helper."""
    _breakers.clear()


def _publish_state(breaker: CircuitBreaker) -> None:
    metrics.transcribe_provider_state.labels(provider=breaker.name).set(
        _STATE_VALUES[breaker.state]
    )


def transcribe_with_chain(
    providers: list[TranscribeProvider],
    request: TranscribeRequest,
    *,
    attempts: list[tuple[str, str]] | None = None,
) -> TranscribeResult:
    """Try each provider in order, consulting its circuit breaker first.

    Tripped providers are skipped without a call. `TranscribeProviderError`
    (and subclasses) is caught and the chain advances; any other exception
    (notably the `TranscribeTimeoutError` wall-clock guard) propagates
    immediately. On success the result's `provider` field is stamped with the
    serving provider's name.

    Raises `TranscribeChainError(reason="chain_exhausted")` if every provider
    failed or was skipped, or `TranscribeChainError(reason="no_providers")` for
    an empty chain.
    """
    if not providers:
        raise TranscribeChainError(reason="no_providers", details="empty provider chain")

    local_attempts: list[tuple[str, str]] = attempts if attempts is not None else []
    last_error: TranscribeProviderError | None = None
    had_fallback = False

    timed_out: TranscribeTimeoutError | None = None

    for index, provider in enumerate(providers):
        name = getattr(provider, "name", type(provider).__name__)
        if timed_out is not None and not getattr(provider, "fallback_after_timeout", False):
            local_attempts.append((name, "skipped_after_timeout"))
            continue
        breaker = get_breaker(name)
        mode = breaker.acquire()
        _publish_state(breaker)

        if mode == "skip":
            log.info(
                "scribe.transcribe.provider_skipped_tripped",
                extra={"provider": name, "breaker_state": breaker.state},
            )
            metrics.transcribe_provider_calls_total.labels(
                provider=name, result="skipped_tripped"
            ).inc()
            local_attempts.append((name, "skipped_tripped"))
            had_fallback = True
            continue

        try:
            result = provider.transcribe(request)
        except TranscribeTimeoutError as exc:
            # The whole-job wall-clock budget is gone. Only a fast hosted
            # provider (`fallback_after_timeout`) may still serve the job;
            # with none left in the chain the timeout stays a hard failure.
            remaining = providers[index + 1:]
            if not any(getattr(p, "fallback_after_timeout", False) for p in remaining):
                raise
            metrics.transcribe_provider_calls_total.labels(
                provider=name, result="timeout"
            ).inc()
            breaker.record("timeout", mode=mode)
            _publish_state(breaker)
            log.warning(
                "scribe.transcribe.provider_fallback",
                extra={"provider": name, "outcome": "timeout", "reason": "wallclock",
                       "details": str(exc)},
            )
            local_attempts.append((name, f"timeout: {exc}"))
            timed_out = exc
            had_fallback = True
            continue
        except TranscribeProviderError as exc:
            outcome = _classify_error(exc)
            metrics.transcribe_provider_calls_total.labels(
                provider=name, result=outcome
            ).inc()
            breaker.record(outcome, mode=mode)
            _publish_state(breaker)
            log.warning(
                "scribe.transcribe.provider_fallback",
                extra={
                    "provider": name,
                    "outcome": outcome,
                    "reason": exc.reason,
                    "details": exc.details,
                },
            )
            local_attempts.append((name, f"{outcome}: {exc.details or exc.reason}"))
            last_error = exc
            had_fallback = True
            continue

        result.provider = name
        metrics.transcribe_provider_calls_total.labels(
            provider=name, result="success"
        ).inc()
        breaker.record("success", mode=mode)
        _publish_state(breaker)
        local_attempts.append((name, "success"))

        chain_label = "success_after_fallback" if had_fallback else "success_first"
        metrics.transcribe_chain_outcome_total.labels(outcome=chain_label).inc()
        log.info(
            "scribe.transcribe.provider_success",
            extra={"provider": name, "chain_outcome": chain_label},
        )
        return result

    metrics.transcribe_chain_outcome_total.labels(outcome="all_failed").inc()
    if last_error is None and timed_out is not None:
        raise timed_out
    if last_error is None:
        details = "all providers skipped (tripped)"
    else:
        details = f"all providers failed; last={last_error.reason}: {last_error.details}"
    raise TranscribeChainError(
        reason="chain_exhausted", details=details, attempts=local_attempts
    )


# ---------- concrete provider implementations --------------------------------


def _render_transcript_md(
    *,
    title: str,
    source_url: str,
    source_audio: str,
    backend: str,
    detected_language: str,
    language_probability: float | None,
    duration: float | None,
    transcript_text: str,
) -> str:
    """Render transcript markdown matching the Vast remote script's shape so
    downstream parsing/summary is identical regardless of provider."""
    probability_text = "unknown" if language_probability is None else f"{language_probability:.3f}"
    duration_text = "unknown" if duration is None else f"{duration:.2f}s"
    return (
        f"# {title}\n\n"
        "## Metadata\n"
        f"- Source URL: {source_url}\n"
        f"- Source audio: {source_audio}\n"
        f"- Transcription model: {backend}\n"
        f"- Detected language: {detected_language}\n"
        f"- Language probability: {probability_text}\n"
        f"- Duration: {duration_text}\n\n"
        "## Transcript\n\n"
        f"{transcript_text}\n"
    )


class VastProvider:
    """Primary provider: Vast.ai GPU whisper via `whisper_client.transcribe`.

    Holds the worker's instance/lifecycle callbacks so the chain entrypoint
    keeps the exact Vast bookkeeping the worker relied on. `WhisperError`
    (offers exhausted, instance never ready, container failed) is translated
    into `TranscribeProviderUnavailableError` so the chain falls through to a
    configured fallback; a `VastRateLimitedError` (post-retry 429) becomes
    `TranscribeProviderUsageLimitError` ("vast_rate_limited"); the
    `TranscribeTimeoutError` wall-clock guard is left to propagate (hard
    abort).
    """

    name = "vast"

    def __init__(
        self,
        settings_obj: Settings | None = None,
        *,
        on_instance_created=None,
        on_destroy_failed=None,
        on_destroy_succeeded=None,
        check_monthly_cap=None,
        attempt_store: whisper_client.VastAttemptStore | None = None,
    ) -> None:
        self._settings = settings_obj or default_settings
        self._on_instance_created = on_instance_created
        self._on_destroy_failed = on_destroy_failed
        self._on_destroy_succeeded = on_destroy_succeeded
        self._check_monthly_cap = check_monthly_cap
        self._attempt_store = attempt_store

    def transcribe(self, request: TranscribeRequest) -> TranscribeResult:
        try:
            return whisper_client.transcribe(
                request.wav,
                title=request.title,
                source_url=request.source_url,
                model_size=request.model_size,
                compute_type=request.compute_type,
                language=request.language,
                beam_size=request.beam_size,
                on_instance_created=self._on_instance_created,
                on_destroy_failed=self._on_destroy_failed,
                on_destroy_succeeded=self._on_destroy_succeeded,
                check_monthly_cap=self._check_monthly_cap,
                attempt_store=self._attempt_store,
                # The chain has already acquired this provider for the job.
                # A half-open probe gets one rental and another job can trip
                # the breaker while the first rental is running.
                can_retry=lambda: get_breaker(self.name).state == "closed",
            )
        except TranscribeTimeoutError:
            # Whole-job wall-clock budget elapsed — do not chain to a slower
            # provider; let the worker fail the job with the original error.
            raise
        except VastRateLimitedError as exc:
            # Post-retry 429: sustained rate-limit pressure, not an outage —
            # classify like the hosted providers so metrics and webhooks
            # distinguish it from vast_unavailable. (Typed check: aggregated
            # errors that merely embed "HTTP 429" text stay unavailable.)
            raise TranscribeProviderUsageLimitError(
                reason="vast_rate_limited", details=str(exc)
            ) from exc
        except WhisperError as exc:
            raise TranscribeProviderUnavailableError(
                reason="vast_unavailable", details=str(exc)
            ) from exc


# Whisper's language names (as returned by OpenAI-compatible APIs such as
# Groq, which report `"language": "English"`) → ISO 639-1 codes, so a hosted
# fallback stores the same `lang` value as the Vast path (`en`, `ru`, `he`).
_WHISPER_LANGUAGE_CODES: dict[str, str] = {
    "english": "en", "chinese": "zh", "german": "de", "spanish": "es",
    "russian": "ru", "korean": "ko", "french": "fr", "japanese": "ja",
    "portuguese": "pt", "turkish": "tr", "polish": "pl", "catalan": "ca",
    "dutch": "nl", "arabic": "ar", "swedish": "sv", "italian": "it",
    "indonesian": "id", "hindi": "hi", "finnish": "fi", "vietnamese": "vi",
    "hebrew": "he", "ukrainian": "uk", "greek": "el", "malay": "ms",
    "czech": "cs", "romanian": "ro", "danish": "da", "hungarian": "hu",
    "tamil": "ta", "norwegian": "no", "thai": "th", "urdu": "ur",
    "croatian": "hr", "bulgarian": "bg", "lithuanian": "lt", "latin": "la",
    "maori": "mi", "malayalam": "ml", "welsh": "cy", "slovak": "sk",
    "telugu": "te", "persian": "fa", "latvian": "lv", "bengali": "bn",
    "serbian": "sr", "azerbaijani": "az", "slovenian": "sl", "kannada": "kn",
    "estonian": "et", "macedonian": "mk", "breton": "br", "basque": "eu",
    "icelandic": "is", "armenian": "hy", "nepali": "ne", "mongolian": "mn",
    "bosnian": "bs", "kazakh": "kk", "albanian": "sq", "swahili": "sw",
    "galician": "gl", "marathi": "mr", "punjabi": "pa", "sinhala": "si",
    "khmer": "km", "shona": "sn", "yoruba": "yo", "somali": "so",
    "afrikaans": "af", "occitan": "oc", "georgian": "ka", "belarusian": "be",
    "tajik": "tg", "sindhi": "sd", "gujarati": "gu", "amharic": "am",
    "yiddish": "yi", "lao": "lo", "uzbek": "uz", "faroese": "fo",
    "haitian creole": "ht", "pashto": "ps", "turkmen": "tk", "nynorsk": "nn",
    "maltese": "mt", "sanskrit": "sa", "luxembourgish": "lb", "myanmar": "my",
    "tibetan": "bo", "tagalog": "tl", "malagasy": "mg", "assamese": "as",
    "tatar": "tt", "hawaiian": "haw", "lingala": "ln", "hausa": "ha",
    "bashkir": "ba", "javanese": "jw", "sundanese": "su", "cantonese": "yue",
}


def _normalize_language(raw: object) -> str:
    value = str(raw or "").strip().lower()
    if not value:
        return "unknown"
    return _WHISPER_LANGUAGE_CODES.get(value, value)


@dataclass(frozen=True)
class _HostedConfig:
    api_key: str
    base_url: str
    model: str
    timeout_secs: int
    cost_per_minute_usd: float
    max_job_cost_usd: float
    max_upload_bytes: int
    bitrate_kbps: int
    key_env: str
    source_label: str


class _HostedWhisperProvider:
    """OpenAI-compatible `/audio/transcriptions` provider (base class).

    POSTs audio to `${base_url}/audio/transcriptions` with bearer auth and
    `response_format=verbose_json`. Opt-in: an empty api key reports
    unavailable. Cost-capped: when a duration hint is present the per-job
    estimate (duration minutes × cost/minute) is checked against the cap
    before upload, and the realised estimate is surfaced via
    `transcribe_provider_spend_usd_total{provider=<name>}`.

    The 16 kHz mono wav is ~1.9 MB/min, so audio over the per-request upload
    limit is re-encoded to Opus and, if still too large, split into
    contiguous slices (`ffmpeg.prepare_upload_chunks`); slice transcripts are
    joined in order.

    429 → usage_limit; 5xx → unavailable; httpx timeout → timeout; cost-cap
    rejection → generic error (advances the chain without tripping the
    breaker, since it is a per-job budget decision, not an outage).

    `fallback_after_timeout`: a hosted API answers in seconds, so the chain
    may still try it after an earlier provider (Vast) burned the job's whole
    wall-clock budget.
    """

    name = "hosted"
    fallback_after_timeout = True

    def __init__(self, settings_obj: Settings | None = None) -> None:
        self._settings = settings_obj or default_settings

    def _config(self) -> _HostedConfig:  # pragma: no cover - abstract
        raise NotImplementedError

    def _estimate_cost(self, duration_seconds: float | None) -> float | None:
        if duration_seconds is None or duration_seconds <= 0:
            return None
        minutes = duration_seconds / 60.0
        return minutes * float(self._config().cost_per_minute_usd)

    def _post(self, cfg: _HostedConfig, chunk: ffmpeg.UploadChunk, language: str) -> dict[str, Any]:
        url = f"{cfg.base_url.rstrip('/')}/audio/transcriptions"
        headers = {"Authorization": f"Bearer {cfg.api_key}"}
        data: dict[str, str] = {"model": cfg.model, "response_format": "verbose_json"}
        if language and language != "auto":
            data["language"] = language
        try:
            files = {"file": (chunk.path.name, chunk.path.read_bytes(), chunk.content_type)}
            resp = httpx.post(
                url, headers=headers, data=data, files=files, timeout=cfg.timeout_secs
            )
        except httpx.TimeoutException as exc:
            raise TranscribeProviderTimeoutError(
                reason="timeout",
                details=f"{self.name} transcribe timed out after {cfg.timeout_secs}s",
            ) from exc
        except httpx.HTTPError as exc:
            raise TranscribeProviderUnavailableError(
                reason=f"{self.name}_transport_error", details=str(exc)
            ) from exc

        if resp.status_code == 429:
            raise TranscribeProviderUsageLimitError(
                reason=f"{self.name}_usage_limit", details=resp.text[:400]
            )
        if 500 <= resp.status_code < 600:
            raise TranscribeProviderUnavailableError(
                reason=f"{self.name}_5xx", details=f"{resp.status_code}: {resp.text[:400]}"
            )
        if resp.status_code >= 400:
            raise TranscribeProviderError(
                reason=f"{self.name}_http_error",
                details=f"{resp.status_code}: {resp.text[:400]}",
            )
        try:
            payload: dict[str, Any] = resp.json()
        except ValueError as exc:
            raise TranscribeProviderError(
                reason=f"{self.name}_bad_response", details=f"non-JSON body: {exc}"
            ) from exc
        return payload

    def transcribe(self, request: TranscribeRequest) -> TranscribeResult:
        cfg = self._config()
        if not cfg.api_key.strip():
            raise TranscribeProviderUnavailableError(
                reason=f"{self.name}_no_api_key",
                details=f"{cfg.key_env} not configured",
            )

        cap = float(cfg.max_job_cost_usd)
        estimate = self._estimate_cost(request.duration_seconds)
        if estimate is not None and cap > 0 and estimate > cap:
            raise TranscribeProviderError(
                reason=f"{self.name}_cost_cap",
                details=(
                    f"estimated ${estimate:.4f} for {request.duration_seconds}s "
                    f"exceeds per-job cap ${cap:.2f}"
                ),
            )

        try:
            chunks = ffmpeg.prepare_upload_chunks(
                request.wav,
                request.wav.parent / f"{self.name}-upload",
                max_bytes=cfg.max_upload_bytes,
                bitrate_kbps=cfg.bitrate_kbps,
            )
        except ffmpeg.FfmpegError as exc:
            raise TranscribeProviderError(
                reason=f"{self.name}_audio_prep", details=str(exc)
            ) from exc

        texts: list[str] = []
        languages: list[str] = []
        total_duration = 0.0
        have_duration = True
        for chunk in chunks:
            payload = self._post(cfg, chunk, request.language)
            text = str(payload.get("text") or "").strip()
            if text:
                texts.append(text)
            if payload.get("language"):
                languages.append(_normalize_language(payload.get("language")))
            raw_duration = payload.get("duration")
            if isinstance(raw_duration, (int, float)):
                total_duration += float(raw_duration)
            else:
                have_duration = False

        transcript_text = " ".join(texts).strip()
        if not transcript_text:
            raise TranscribeProviderError(
                reason="empty_response", details=f"{self.name} returned empty transcript"
            )
        # The language spoken longest wins; the first slice breaks ties.
        detected_language = (
            max(languages, key=lambda code: (languages.count(code), -languages.index(code)))
            if languages else "unknown"
        )
        duration = total_duration if have_duration and total_duration > 0 else (
            float(request.duration_seconds) if request.duration_seconds else None
        )
        backend = f"{self.name} ({cfg.model})"
        if len(chunks) > 1:
            backend += f", {len(chunks)} slices"
        cost = self._estimate_cost(duration) or 0.0

        return TranscribeResult(
            transcript_md=_render_transcript_md(
                title=request.title,
                source_url=request.source_url,
                source_audio=cfg.source_label,
                backend=backend,
                detected_language=detected_language,
                language_probability=None,
                duration=duration,
                transcript_text=transcript_text,
            ),
            detected_language=detected_language,
            duration_seconds=duration,
            backend=backend,
            vast_instance_id=0,
            vast_cost=cost,
            provider=self.name,
        )


class OpenAITranscribeProvider(_HostedWhisperProvider):
    """Hosted OpenAI Whisper API fallback (`openai_transcribe_*` settings)."""

    name = "openai"

    def _config(self) -> _HostedConfig:
        s = self._settings
        return _HostedConfig(
            api_key=s.openai_transcribe_api_key,
            base_url=s.openai_transcribe_base_url,
            model=s.openai_transcribe_model,
            timeout_secs=s.openai_transcribe_timeout_secs,
            cost_per_minute_usd=s.openai_transcribe_cost_per_minute_usd,
            max_job_cost_usd=s.openai_transcribe_max_job_cost_usd,
            max_upload_bytes=int(s.openai_transcribe_max_upload_mb * 1024 * 1024),
            bitrate_kbps=s.hosted_transcribe_bitrate_kbps,
            key_env="SCRIBE_OPENAI_TRANSCRIBE_API_KEY",
            source_label="OpenAI hosted Whisper API",
        )


class GroqTranscribeProvider(_HostedWhisperProvider):
    """Groq hosted whisper-large-v3-turbo fallback (`groq_transcribe_*`).

    Same model family as the Vast path, served in seconds. The free tier caps
    uploads at 25 MB per request and audio at ~2 h/hour, 8 h/day.
    """

    name = "groq"

    def _config(self) -> _HostedConfig:
        s = self._settings
        return _HostedConfig(
            api_key=s.groq_transcribe_api_key,
            base_url=s.groq_transcribe_base_url,
            model=s.groq_transcribe_model,
            timeout_secs=s.groq_transcribe_timeout_secs,
            cost_per_minute_usd=s.groq_transcribe_cost_per_minute_usd,
            max_job_cost_usd=s.groq_transcribe_max_job_cost_usd,
            max_upload_bytes=int(s.groq_transcribe_max_upload_mb * 1024 * 1024),
            bitrate_kbps=s.hosted_transcribe_bitrate_kbps,
            key_env="SCRIBE_GROQ_TRANSCRIBE_API_KEY",
            source_label="Groq hosted Whisper API",
        )


class LocalWhisperProvider:
    """CPU `faster-whisper` fallback — slow but always available.

    `faster_whisper` is an optional dependency; if it is not importable the
    provider reports unavailable and the chain advances. Produces the same
    transcript markdown shape as the Vast remote script. Cost is zero (local
    compute), so it does not contribute to any spend cap.
    """

    name = "local-whisper"

    def __init__(self, settings_obj: Settings | None = None) -> None:
        self._settings = settings_obj or default_settings

    def transcribe(self, request: TranscribeRequest) -> TranscribeResult:
        s = self._settings
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise TranscribeProviderUnavailableError(
                reason="faster_whisper_missing",
                details="faster-whisper is not installed in this image",
            ) from exc

        language = None if request.language == "auto" else request.language
        try:
            model = WhisperModel(
                s.local_whisper_model_size,
                device="cpu",
                compute_type=s.local_whisper_compute_type,
            )
            segments, info = model.transcribe(
                str(request.wav),
                language=language,
                beam_size=request.beam_size,
                vad_filter=True,
            )
            collected = list(segments)
        except Exception as exc:  # noqa: BLE001 — surface any backend error as provider-unavailable
            raise TranscribeProviderUnavailableError(
                reason="faster_whisper_error", details=f"{type(exc).__name__}: {exc}"
            ) from exc

        transcript_text = " ".join(
            seg.text.strip() for seg in collected if seg.text.strip()
        ).strip()
        if not transcript_text:
            raise TranscribeProviderError(
                reason="empty_response", details="local faster-whisper produced no text"
            )
        duration = max((seg.end for seg in collected), default=None)
        detected_language = getattr(info, "language", None) or "unknown"
        language_probability = getattr(info, "language_probability", None)
        backend = (
            f"faster-whisper ({s.local_whisper_model_size}, "
            f"{s.local_whisper_compute_type}, cpu)"
        )
        return TranscribeResult(
            transcript_md=_render_transcript_md(
                title=request.title,
                source_url=request.source_url,
                source_audio="Local CPU faster-whisper",
                backend=backend,
                detected_language=detected_language,
                language_probability=language_probability,
                duration=duration,
                transcript_text=transcript_text,
            ),
            detected_language=detected_language,
            duration_seconds=duration,
            backend=backend,
            vast_instance_id=0,
            vast_cost=0.0,
            provider=self.name,
        )


PROVIDER_REGISTRY: dict[str, type[TranscribeProvider]] = {
    "vast": VastProvider,
    "openai": OpenAITranscribeProvider,
    "groq": GroqTranscribeProvider,
    "local-whisper": LocalWhisperProvider,
}


def build_provider_chain(
    settings_obj: Settings | None = None,
    *,
    on_instance_created=None,
    on_destroy_failed=None,
    on_destroy_succeeded=None,
    check_monthly_cap=None,
    attempt_store: whisper_client.VastAttemptStore | None = None,
) -> list[TranscribeProvider]:
    """Instantiate the configured provider chain.

    Reads provider names from `settings.transcribe_providers`. Unknown names
    raise `ValueError` rather than being silently dropped — a typo in env
    should be surfaced loudly at process start, not buried in a fallback path.
    The Vast lifecycle callbacks are forwarded only to `VastProvider`; other
    providers ignore them.
    """
    s = settings_obj or default_settings
    names: list[str] = list(s.transcribe_providers) if s.transcribe_providers else []
    unknown = [n for n in names if n not in PROVIDER_REGISTRY]
    if unknown:
        raise ValueError(
            "unknown transcribe providers in SCRIBE_TRANSCRIBE_PROVIDERS: "
            + ", ".join(unknown)
            + f". Known providers: {sorted(PROVIDER_REGISTRY)}"
        )
    chain: list[TranscribeProvider] = []
    for name in names:
        if name == "vast":
            chain.append(
                VastProvider(
                    s,
                    on_instance_created=on_instance_created,
                    on_destroy_failed=on_destroy_failed,
                    on_destroy_succeeded=on_destroy_succeeded,
                    check_monthly_cap=check_monthly_cap,
                    attempt_store=attempt_store,
                )
            )
        else:
            chain.append(PROVIDER_REGISTRY[name](s))
    return chain
