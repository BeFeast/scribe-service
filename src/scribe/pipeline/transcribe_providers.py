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
from the configured fallback instead. Providers are opt-in and cost-capped:

  * `elevenlabs`    — ElevenLabs Speech-to-Text (word timings, speakers).
                      Billed in account credits shared with dictation; a
                      monthly Scribe cap and an account reserve route jobs to
                      the next provider before the account runs dry.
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

import calendar
import logging
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import httpx

from scribe.alerts import breaker_listener, send_admin_alert
from scribe.config import Settings
from scribe.config import settings as default_settings
from scribe.obs import metrics
from scribe.pipeline import ffmpeg, whisper_client
from scribe.pipeline.segments import (
    covers_text,
    render_timestamped_text,
    segments_from_payload,
    segments_from_words,
    speaker_count,
)
from scribe.pipeline.summary_providers import CircuitBreaker
from scribe.pipeline.whisper_client import (
    TranscribeResult,
    TranscribeTimeoutError,
    VastRateLimitedError,
    WhisperError,
)

__all__ = [
    "CircuitBreaker",
    "ElevenLabsBudget",
    "ElevenLabsSubscription",
    "ElevenLabsTranscribeProvider",
    "GroqTranscribeProvider",
    "LocalWhisperProvider",
    "OpenAITranscribeProvider",
    "PROVIDER_REGISTRY",
    "TranscribeChainError",
    "TranscribeProvider",
    "TranscribeProviderError",
    "TranscribeProviderSkippedError",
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


class TranscribeProviderSkippedError(TranscribeProviderError):
    """Provider was not called because of a local, per-job decision (credit
    budget, budget store unreadable). The chain moves on without recording an
    outcome on the breaker, so a refusal never disables the provider for the
    jobs that do fit."""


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

    `duration_seconds` is the yt-dlp / ffprobe duration hint (may be None) used
    by hosted providers to estimate cost before uploading. Hosted providers can
    consume `source_audio` directly (single-pass or passthrough) while WAV-only
    providers (Vast, local-whisper) materialize `wav` lazily via `ensure_wav()`.
    """

    wav: Path | None
    title: str
    source_url: str
    model_size: str = "large-v3-turbo"
    compute_type: str = "float16"
    language: str = "auto"
    beam_size: int = 5
    duration_seconds: int | None = None
    source_audio: Path | None = None
    source_has_video: bool = False
    workdir: Path | None = None
    prepare_wav: Callable[[], Path] | None = None

    def ensure_wav(self) -> Path:
        if self.wav is None:
            if self.prepare_wav is None:
                raise ValueError("TranscribeRequest has neither wav nor prepare_wav")
            self.wav = self.prepare_wav()
        return self.wav

    def hosted_audio_path(self) -> Path:
        if self.source_audio is not None:
            return self.source_audio
        return self.ensure_wav()

    def upload_workdir(self, provider_name: str) -> Path:
        base = self.workdir if self.workdir is not None else self.hosted_audio_path().parent
        return base / f"{provider_name}-upload"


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
        breaker.on_transition = breaker_listener("transcribe")
        _breakers[name] = breaker
        metrics.transcribe_provider_state.labels(provider=name).set(
            _STATE_VALUES[breaker.state]
        )
    return breaker


def chain_wait_seconds(names: list[str], *, trial_wait_secs: float) -> float | None:
    """Seconds until the chain `names` may serve again, when it cannot now.

    Returns None when the chain is empty or the next run would call at least
    one provider: its breaker is `closed` (or was never created), `half_open`
    with the trial free, or `tripped` with the cooldown over. Otherwise every
    provider would be skipped, and the result is the earliest moment one of
    them might take a call: the remaining cooldown of a tripped breaker, or
    `trial_wait_secs` for a breaker whose half_open trial another job holds
    (the trial's end is unknown, so the caller checks back after a backoff).
    Read-only; it never creates a breaker or claims a trial.
    """
    if not names:
        return None
    waits: list[float] = []
    for name in names:
        breaker = _breakers.get(name)
        if breaker is None:
            return None
        wait = breaker.skip_wait()
        if wait is None:
            return None
        waits.append(wait if wait > 0 else float(trial_wait_secs))
    return min(waits)


def chain_wait_for_settings(settings: Settings = default_settings) -> float | None:
    """`chain_wait_seconds` for the configured chain and trial backoff."""
    return chain_wait_seconds(
        settings.transcribe_providers,
        trial_wait_secs=settings.transcribe_recovery_trial_wait_secs,
    )


def chain_skipped_entirely(exc: TranscribeChainError) -> bool:
    """True when `exc` ended a run in which no provider was called at all:
    every attempt was a breaker skip (tripped, or a trial held elsewhere)."""
    return (
        exc.reason == "chain_exhausted"
        and bool(exc.attempts)
        and all(outcome == "skipped_tripped" for _, outcome in exc.attempts)
    )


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

        if request.wav is None and not getattr(provider, "accepts_source_audio", False):
            try:
                request.ensure_wav()
            except BaseException:
                breaker.release(mode=mode)
                raise

        try:
            result = provider.transcribe(request)
        except TranscribeProviderSkippedError as exc:
            breaker.release(mode=mode)
            _publish_state(breaker)
            metrics.transcribe_provider_calls_total.labels(
                provider=name, result="budget_skip"
            ).inc()
            log.info(
                "scribe.transcribe.provider_budget_skip",
                extra={"provider": name, "reason": exc.reason, "details": exc.details},
            )
            local_attempts.append((name, f"budget_skip: {exc.details or exc.reason}"))
            last_error = exc
            had_fallback = True
            continue
        except TranscribeTimeoutError as exc:
            # The whole-job wall-clock budget is gone. Only a fast hosted
            # provider (`fallback_after_timeout`) may still serve the job;
            # with none left in the chain the timeout stays a hard failure.
            remaining = providers[index + 1:]
            if not any(getattr(p, "fallback_after_timeout", False) for p in remaining):
                breaker.release(mode=mode)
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
        except BaseException:
            # Unexpected failure (bug, cancellation): no outcome is recorded,
            # but a half-open trial must not stay claimed forever.
            breaker.release(mode=mode)
            raise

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
        wav = request.ensure_wav()
        try:
            return whisper_client.transcribe(
                wav,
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
    accepts_source_audio = True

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

        audio_src = request.hosted_audio_path()
        prepare_kwargs: dict[str, Any] = {
            "max_bytes": cfg.max_upload_bytes,
            "bitrate_kbps": cfg.bitrate_kbps,
        }
        if request.source_audio is not None and request.source_has_video:
            prepare_kwargs["has_video"] = True
        try:
            with metrics.time_transcribe_provider_phase(self.name, "prepare"):
                chunks = ffmpeg.prepare_upload_chunks(
                    audio_src,
                    request.upload_workdir(self.name),
                    **prepare_kwargs,
                )
        except ffmpeg.FfmpegError as exc:
            raise TranscribeProviderError(
                reason=f"{self.name}_audio_prep", details=str(exc)
            ) from exc

        texts: list[str] = []
        languages: list[str] = []
        segments: list[dict] | None = []
        total_duration = 0.0
        have_duration = True
        for chunk in chunks:
            with metrics.time_transcribe_provider_phase(self.name, "request"):
                payload = self._post(cfg, chunk, request.language)
            text = str(payload.get("text") or "").strip()
            if text:
                texts.append(text)
                chunk_segments = segments_from_payload(
                    payload.get("segments"), offset=chunk.offset_seconds
                )
                # Timings are all-or-nothing: one slice without segments
                # would leave a hole in the timeline.
                if segments is not None and chunk_segments:
                    segments.extend(chunk_segments)
                else:
                    segments = None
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
                transcript_text=render_timestamped_text(segments) if segments else transcript_text,
            ),
            detected_language=detected_language,
            duration_seconds=duration,
            backend=backend,
            vast_instance_id=0,
            vast_cost=cost,
            provider=self.name,
            segments=segments or None,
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


# ElevenLabs language codes are ISO 639-3; Scribe stores ISO 639-1 like the
# Whisper paths do (`transcripts.lang`). Unknown codes pass through.
_ISO639_3_TO_1: dict[str, str] = {
    "eng": "en", "rus": "ru", "heb": "he", "ukr": "uk", "deu": "de", "ger": "de",
    "fra": "fr", "fre": "fr", "spa": "es", "ita": "it", "por": "pt", "nld": "nl",
    "dut": "nl", "pol": "pl", "tur": "tr", "ara": "ar", "fas": "fa", "per": "fa",
    "hin": "hi", "jpn": "ja", "kor": "ko", "cmn": "zh", "zho": "zh", "chi": "zh",
    "yue": "yue", "swe": "sv", "nor": "no", "nob": "no", "dan": "da", "fin": "fi",
    "ces": "cs", "cze": "cs", "slk": "sk", "slo": "sk", "hun": "hu", "ron": "ro",
    "rum": "ro", "bul": "bg", "srp": "sr", "hrv": "hr", "slv": "sl", "ell": "el",
    "gre": "el", "lit": "lt", "lav": "lv", "est": "et", "bel": "be", "kaz": "kk",
    "uzb": "uz", "geo": "ka", "kat": "ka", "hye": "hy", "arm": "hy", "aze": "az",
    "vie": "vi", "tha": "th", "ind": "id", "msa": "ms", "may": "ms", "tgl": "tl",
    "fil": "tl", "yid": "yi", "cat": "ca", "eus": "eu", "baq": "eu", "glg": "gl",
}


def _iso639_1(raw: object) -> str:
    value = str(raw or "").strip().lower()
    if not value:
        return "unknown"
    return _ISO639_3_TO_1.get(value, value)


def _month_before(moment: datetime) -> datetime:
    year, month = (moment.year, moment.month - 1) if moment.month > 1 else (moment.year - 1, 12)
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


@dataclass(frozen=True)
class ElevenLabsSubscription:
    """Credit state of the ElevenLabs account (GET /v1/user/subscription)."""

    used: int
    limit: int
    resets_at: datetime | None

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    def monthly_cap(self, settings_obj: Settings) -> int:
        """Scribe's credit ceiling for this period: a share of the plan limit,
        optionally capped by an absolute value (0 = no absolute ceiling)."""
        cap = int(self.limit * max(0.0, float(settings_obj.elevenlabs_monthly_credit_cap_fraction)))
        absolute = int(settings_obj.elevenlabs_monthly_credit_cap)
        return min(cap, absolute) if absolute > 0 else cap

    def account_reserve(self, settings_obj: Settings) -> int:
        """Credits that must stay free for other ElevenLabs use (dictation, TTS)."""
        share = int(self.limit * max(0.0, float(settings_obj.elevenlabs_account_reserve_fraction)))
        return max(share, int(settings_obj.elevenlabs_account_reserve_credits))

    @property
    def period_start(self) -> datetime:
        """Start of the current billing period: one month before the reset
        (falls back to the start of the calendar month)."""
        if self.resets_at is not None:
            return _month_before(self.resets_at)
        now = datetime.now(UTC)
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


# Last observed subscription, for the ops rollcall; alert sent per period.
_elevenlabs_state_lock = threading.Lock()
_last_subscription: ElevenLabsSubscription | None = None
_alerted_periods: set[datetime] = set()
_subscription_refresh_thread: threading.Thread | None = None
_subscription_refresh_pending = False
# Every subscription read takes a sequence number before its GET; _observe drops
# a response older than the newest one already applied, so a slow background
# refresh cannot overwrite a fresher snapshot (decisions 12.12).
_subscription_fetch_seq = 0
_subscription_applied_seq = 0


def _next_subscription_seq() -> int:
    global _subscription_fetch_seq
    with _elevenlabs_state_lock:
        _subscription_fetch_seq += 1
        return _subscription_fetch_seq


def last_elevenlabs_subscription() -> ElevenLabsSubscription | None:
    with _elevenlabs_state_lock:
        return _last_subscription


def _wait_for_subscription_refresh(timeout: float = 5.0) -> None:
    """Wait for any in-flight background ElevenLabs subscription refresh."""
    with _elevenlabs_state_lock:
        thread = _subscription_refresh_thread
    if thread is not None:
        thread.join(timeout=timeout)


def _reset_elevenlabs_state_for_test() -> None:
    global _last_subscription, _subscription_fetch_seq, _subscription_applied_seq
    global _subscription_refresh_pending
    _wait_for_subscription_refresh()
    with _elevenlabs_state_lock:
        _last_subscription = None
        _subscription_refresh_pending = False
        _alerted_periods.clear()
        _subscription_fetch_seq = 0
        _subscription_applied_seq = 0


@dataclass(frozen=True)
class ElevenLabsCreditLimits:
    period_start: datetime
    monthly_cap: int
    available: int


class ElevenLabsBudget(Protocol):
    """Durable credit ledger shared by every worker (see
    `scribe.worker.elevenlabs_budget`). `reserve` atomically checks the
    monthly Scribe cap and the account headroom and records a reservation,
    or raises `TranscribeProviderSkippedError`. `read_limits` is called while
    the ledger lock is held, so the account reading is fresh relative to
    every other worker's reservations and settlements. `settle` records what
    was billed (0 releases the reservation)."""

    def reserve(
        self,
        *,
        estimate: int,
        read_limits: Callable[[], ElevenLabsCreditLimits],
    ) -> int: ...

    def settle(self, reservation_id: int, credits: int) -> None: ...


class ElevenLabsTranscribeProvider:
    """ElevenLabs Speech-to-Text (`scribe_v3`) with word timings and speakers.

    Opt-in: an empty `elevenlabs_api_key` reports unavailable. Before the
    upload the account's credits are read from `/v1/user/subscription` and two
    guards are checked (see `Settings.elevenlabs_*`): Scribe's own monthly
    credit cap and the account reserve kept free for dictation. A guard hit,
    HTTP 402/429 or a quota error is a usage limit, 401 and 5xx are
    unavailable; either way the chain moves on to the next provider (Groq,
    then Vast) instead of failing the job.

    Words are grouped into timed segments with speaker labels
    (`scribe.pipeline.segments`), and the transcript body is rendered with
    `[HH:MM:SS]` paragraphs. Credits are estimated from the billed audio
    duration and recorded on the result for the monthly cap.
    """

    name = "elevenlabs"
    fallback_after_timeout = True
    accepts_source_audio = True

    def __init__(
        self,
        settings_obj: Settings | None = None,
        *,
        budget: ElevenLabsBudget | None = None,
    ) -> None:
        self._settings = settings_obj or default_settings
        self._budget = budget

    # --- account / budget -------------------------------------------------
    def _headers(self) -> dict[str, str]:
        return {"xi-api-key": self._settings.elevenlabs_api_key.strip()}

    def _url(self, path: str) -> str:
        return f"{self._settings.elevenlabs_base_url.rstrip('/')}{path}"

    def fetch_subscription(self) -> ElevenLabsSubscription:
        seq = _next_subscription_seq()
        sub = self._read_subscription()
        self._observe(sub, seq=seq)
        return sub

    def _read_subscription(self) -> ElevenLabsSubscription:
        try:
            resp = httpx.get(self._url("/v1/user/subscription"), headers=self._headers(), timeout=30)
        except httpx.HTTPError as exc:
            raise TranscribeProviderUnavailableError(
                reason="elevenlabs_transport_error", details=f"subscription: {exc}"
            ) from exc
        if resp.status_code != 200:
            self._raise_for_status(resp, what="subscription")
        try:
            payload = resp.json()
            used = int(payload["character_count"])
            limit = int(payload["character_limit"])
        except (ValueError, KeyError, TypeError) as exc:
            raise TranscribeProviderUnavailableError(
                reason="elevenlabs_bad_response", details=f"subscription: {exc}"
            ) from exc
        reset_raw = payload.get("next_character_count_reset_unix")
        resets_at = (
            datetime.fromtimestamp(int(reset_raw), UTC)
            if isinstance(reset_raw, (int, float)) and reset_raw > 0 else None
        )
        return ElevenLabsSubscription(used=used, limit=limit, resets_at=resets_at)

    def _observe(self, sub: ElevenLabsSubscription, *, seq: int | None = None) -> None:
        global _last_subscription, _subscription_applied_seq
        should_alert = False
        fraction = float(self._settings.elevenlabs_alert_remaining_fraction)
        with _elevenlabs_state_lock:
            if seq is not None:
                if seq < _subscription_applied_seq:
                    return
                _subscription_applied_seq = seq
            _last_subscription = sub
            metrics.elevenlabs_credits_remaining.set(sub.remaining)
            metrics.elevenlabs_credits_limit.set(sub.limit)
            if sub.limit > 0 and fraction > 0 and sub.remaining < sub.limit * fraction:
                period = sub.period_start
                if period not in _alerted_periods:
                    _alerted_periods.add(period)
                    should_alert = True
        if not should_alert:
            return
        resets = sub.resets_at.date().isoformat() if sub.resets_at else "unknown"
        message = (
            f"Scribe: ElevenLabs credits low — {sub.remaining} of {sub.limit} left "
            f"({sub.remaining / sub.limit:.0%}), resets {resets}. Shared with dictation; "
            f"Scribe stops using ElevenLabs below {sub.account_reserve(self._settings)} "
            "and falls back to Groq/Vast."
        )
        log.warning("scribe.transcribe.elevenlabs_credits_low", extra={
            "remaining": sub.remaining, "limit": sub.limit, "resets": resets,
        })
        send_admin_alert(message)

    def _schedule_subscription_refresh(self) -> None:
        """Refresh subscription gauges/alerts off the critical path (#527).

        Credit settlement has already persisted in the ledger and the next job
        reads `/v1/user/subscription` fresh under the ledger lock, so waiting
        synchronously for this telemetry GET only delays transcript persistence
        and summarization. Coalesced to at most one in-flight daemon thread so
        slow responses cannot accumulate threads. A request that arrives while
        a refresh is in flight marks it pending, and the running thread reads
        once more, so the last settled job's spend always reaches the gauges.
        """
        global _subscription_refresh_thread, _subscription_refresh_pending

        def _refresh() -> None:
            global _subscription_refresh_thread, _subscription_refresh_pending
            while True:
                try:
                    self.fetch_subscription()
                except TranscribeProviderError as exc:
                    log.info(
                        "scribe.transcribe.elevenlabs_subscription_refresh_failed",
                        extra={"details": str(exc)},
                    )
                except Exception as exc:  # noqa: BLE001 — telemetry must never crash a background thread
                    log.warning(
                        "scribe.transcribe.elevenlabs_subscription_refresh_failed",
                        extra={"details": f"{type(exc).__name__}: {exc}"},
                    )
                with _elevenlabs_state_lock:
                    if _subscription_refresh_pending:
                        _subscription_refresh_pending = False
                        continue
                    if _subscription_refresh_thread is threading.current_thread():
                        _subscription_refresh_thread = None
                    return

        with _elevenlabs_state_lock:
            if _subscription_refresh_thread is not None and _subscription_refresh_thread.is_alive():
                _subscription_refresh_pending = True
                return
            thread = threading.Thread(
                target=_refresh,
                name="elevenlabs-subscription-refresh",
                daemon=True,
            )
            _subscription_refresh_thread = thread
            thread.start()

    def estimate_credits(self, duration_seconds: float) -> int:
        per_minute = float(self._settings.elevenlabs_credits_per_minute)
        return max(1, math.ceil(duration_seconds / 60.0 * per_minute))

    def _reserve(self, estimate: int) -> int | None:
        """Check both credit guards and reserve `estimate` credits.

        Without a ledger (tests, ad-hoc runs) only the account headroom from
        the subscription is checked. Budget refusals and ledger failures skip
        the provider without affecting its breaker.
        """
        s = self._settings
        if self._budget is None:
            sub = self.fetch_subscription()
            reserve = sub.account_reserve(s)
            if estimate > sub.remaining - reserve:
                metrics.elevenlabs_budget_rejections_total.labels(reason="account_reserve").inc()
                raise TranscribeProviderSkippedError(
                    reason="elevenlabs_account_reserve",
                    details=(
                        f"job needs ~{estimate} credits; account has {sub.remaining} left "
                        f"and keeps {reserve} for dictation"
                    ),
                )
            return None

        subscription: ElevenLabsSubscription | None = None
        subscription_seq: int | None = None

        def read_limits() -> ElevenLabsCreditLimits:
            nonlocal subscription, subscription_seq
            subscription_seq = _next_subscription_seq()
            subscription = self._read_subscription()
            return ElevenLabsCreditLimits(
                period_start=subscription.period_start,
                monthly_cap=subscription.monthly_cap(s),
                available=subscription.remaining - subscription.account_reserve(s),
            )

        try:
            return self._budget.reserve(estimate=estimate, read_limits=read_limits)
        except TranscribeProviderSkippedError as exc:
            label = "monthly_cap" if exc.reason == "elevenlabs_monthly_cap" else "account_reserve"
            if exc.reason in ("elevenlabs_monthly_cap", "elevenlabs_account_reserve"):
                metrics.elevenlabs_budget_rejections_total.labels(reason=label).inc()
            raise
        except TranscribeProviderError:
            raise  # Keep the subscription lookup's provider failure classification.
        except Exception as exc:  # noqa: BLE001 — never pay without a working ledger
            raise TranscribeProviderSkippedError(
                reason="elevenlabs_budget_unavailable",
                details=f"credit ledger failed: {type(exc).__name__}: {exc}",
            ) from exc
        finally:
            # Observing low credits can send a Telegram alert. Release the ledger lock first.
            if subscription is not None:
                try:
                    self._observe(subscription, seq=subscription_seq)
                except Exception as exc:  # noqa: BLE001 — don't let alert I/O mask reserve result
                    log.warning(
                        "scribe.transcribe.elevenlabs_observe_failed",
                        extra={"error": str(exc)},
                    )

    def _settle(self, reservation_id: int | None, credits: int) -> None:
        if reservation_id is None or self._budget is None:
            return
        try:
            self._budget.settle(reservation_id, credits)
        except Exception as exc:  # noqa: BLE001 — accounting must not fail a finished job
            log.warning("scribe.transcribe.elevenlabs_settle_failed", extra={
                "reservation_id": reservation_id, "credits": credits, "error": str(exc),
            })

    # --- HTTP -------------------------------------------------------------
    def _raise_for_status(self, resp: httpx.Response, *, what: str) -> None:
        body = resp.text[:400]
        code = resp.status_code
        if code == 401:
            raise TranscribeProviderUnavailableError(
                reason="elevenlabs_unauthorized", details=f"{what}: 401 {body}"
            )
        if code in (402, 429) or "quota" in body.lower():
            raise TranscribeProviderUsageLimitError(
                reason="elevenlabs_usage_limit", details=f"{what}: {code} {body}"
            )
        if 500 <= code < 600:
            raise TranscribeProviderUnavailableError(
                reason="elevenlabs_5xx", details=f"{what}: {code} {body}"
            )
        raise TranscribeProviderError(reason="elevenlabs_http_error", details=f"{what}: {code} {body}")

    def _post(self, chunk: ffmpeg.UploadChunk, language: str, timeout: float) -> dict[str, Any]:
        s = self._settings
        data: dict[str, str] = {
            "model_id": s.elevenlabs_model,
            "timestamps_granularity": "word",
            "diarize": "true" if s.elevenlabs_diarize else "false",
            "tag_audio_events": "true" if s.elevenlabs_tag_audio_events else "false",
        }
        if s.elevenlabs_no_verbatim:
            data["no_verbatim"] = "true"
        if language and language != "auto":
            data["language_code"] = language
        try:
            files = {"file": (chunk.path.name, chunk.path.read_bytes(), chunk.content_type)}
            resp = httpx.post(
                self._url("/v1/speech-to-text"), headers=self._headers(),
                data=data, files=files, timeout=timeout,
            )
        except httpx.TimeoutException as exc:
            raise TranscribeProviderTimeoutError(
                reason="timeout", details=f"elevenlabs transcribe timed out after {timeout:.0f}s"
            ) from exc
        except httpx.HTTPError as exc:
            raise TranscribeProviderUnavailableError(
                reason="elevenlabs_transport_error", details=str(exc)
            ) from exc
        if resp.status_code != 200:
            self._raise_for_status(resp, what="speech-to-text")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise TranscribeProviderError(
                reason="elevenlabs_bad_response", details=f"non-JSON body: {exc}"
            ) from exc
        if not isinstance(payload, dict):
            raise TranscribeProviderError(
                reason="elevenlabs_bad_response", details=f"expected a JSON object, got {type(payload).__name__}"
            )
        return payload

    # --- provider ---------------------------------------------------------
    def transcribe(self, request: TranscribeRequest) -> TranscribeResult:
        s = self._settings
        if not s.elevenlabs_api_key.strip():
            raise TranscribeProviderUnavailableError(
                reason="elevenlabs_no_api_key", details="SCRIBE_ELEVENLABS_API_KEY not configured"
            )
        # The wav length is exact when already materialized; otherwise use the
        # probed/metadata duration hint.
        wav_seconds = _wav_duration_seconds(request.wav) if request.wav is not None else 0.0
        duration_hint = wav_seconds or float(request.duration_seconds or 0) or 60.0
        audio_src = request.hosted_audio_path()
        prepare_kwargs: dict[str, Any] = {
            "max_bytes": int(s.elevenlabs_max_upload_mb * 1024 * 1024),
            "bitrate_kbps": s.hosted_transcribe_bitrate_kbps,
            "compress_over_bytes": int(s.elevenlabs_compress_over_mb * 1024 * 1024),
        }
        if request.source_audio is not None and request.source_has_video:
            prepare_kwargs["has_video"] = True
        try:
            with metrics.time_transcribe_provider_phase(self.name, "prepare"):
                chunks = ffmpeg.prepare_upload_chunks(
                    audio_src,
                    request.upload_workdir(self.name),
                    **prepare_kwargs,
                )
        except ffmpeg.FfmpegError as exc:
            raise TranscribeProviderError(reason="elevenlabs_audio_prep", details=str(exc)) from exc
        chunk_seconds = [
            max(1.0, (chunks[i + 1].offset_seconds if i + 1 < len(chunks) else duration_hint)
                - chunk.offset_seconds)
            for i, chunk in enumerate(chunks)
        ]
        # Each request is rounded up on its own; one spare credit per request
        # absorbs a billed length slightly over the slice length.
        estimate = sum(self.estimate_credits(secs) + 1 for secs in chunk_seconds)
        with metrics.time_transcribe_provider_phase(self.name, "reserve"):
            reservation = self._reserve(estimate)

        texts: list[str] = []
        segments: list[dict] = []
        timed = True
        languages: list[tuple[str, float | None]] = []
        billed: list[float] = []  # seconds billed per answered (or maybe-billed) slice
        try:
            timeout = max(float(s.elevenlabs_timeout_secs), 0.5 * duration_hint)
            for index, chunk in enumerate(chunks):
                try:
                    with metrics.time_transcribe_provider_phase(self.name, "request"):
                        payload = self._post(chunk, request.language, timeout)
                except TranscribeProviderError as exc:
                    # A lost or unreadable answer may still have been billed:
                    # keep the slice in the ledger. Only an HTTP error status
                    # is a confirmed refusal.
                    if exc.reason in _ELEVENLABS_MAYBE_BILLED:
                        billed.append(chunk_seconds[index])
                    raise
                audio_secs = payload.get("audio_duration_secs")
                billed.append(
                    float(audio_secs) if isinstance(audio_secs, (int, float)) and audio_secs > 0
                    else chunk_seconds[index]
                )
                text = str(payload.get("text") or "").strip()
                prefix = f"c{index + 1}_" if len(chunks) > 1 else ""
                chunk_segments = segments_from_words(
                    payload.get("words"), offset=chunk.offset_seconds, speaker_prefix=prefix
                )
                if text:
                    texts.append(text)
                    # Timings are kept only when they carry the whole text;
                    # otherwise the plain transcript wins (nothing is lost).
                    if not chunk_segments or not covers_text(chunk_segments, text):
                        timed = False
                segments.extend(chunk_segments)
                if payload.get("language_code"):
                    prob = payload.get("language_probability")
                    languages.append((_iso639_1(payload["language_code"]),
                                      float(prob) if isinstance(prob, (int, float)) else None))
        except BaseException:
            # Slices already answered were billed; record them, release the rest.
            self._settle(reservation, sum(self.estimate_credits(secs) for secs in billed))
            raise

        credits = sum(self.estimate_credits(secs) for secs in billed)
        billed_seconds = sum(billed)
        self._settle(reservation, credits)
        metrics.elevenlabs_credits_used_total.inc(credits)
        self._schedule_subscription_refresh()

        if not texts:
            raise TranscribeProviderError(
                reason="empty_response", details="elevenlabs returned empty transcript"
            )
        if not timed:
            log.warning("scribe.transcribe.elevenlabs_partial_timings", extra={
                "segments": len(segments), "chunks": len(chunks),
            })
            segments = []
        codes = [code for code, _ in languages]
        detected_language = (
            max(codes, key=lambda code: (codes.count(code), -codes.index(code))) if codes else "unknown"
        )
        probability = next((p for code, p in languages if code == detected_language), None)
        duration = billed_seconds or duration_hint or None

        speakers = speaker_count(segments)
        backend = f"elevenlabs ({s.elevenlabs_model})"
        if speakers > 1:
            backend += f", {speakers} speakers"
        if len(chunks) > 1:
            backend += f", {len(chunks)} slices"
        body = render_timestamped_text(segments) if segments else " ".join(texts)
        return TranscribeResult(
            transcript_md=_render_transcript_md(
                title=request.title,
                source_url=request.source_url,
                source_audio="ElevenLabs Speech-to-Text API",
                backend=backend,
                detected_language=detected_language,
                language_probability=probability,
                duration=duration,
                transcript_text=body,
            ),
            detected_language=detected_language,
            duration_seconds=duration,
            backend=backend,
            vast_instance_id=0,
            vast_cost=credits * float(s.elevenlabs_usd_per_credit),
            provider=self.name,
            segments=segments or None,
            credits=credits,
        )


# _post failures after which the request may have been processed and billed.
_ELEVENLABS_MAYBE_BILLED = frozenset({"timeout", "elevenlabs_transport_error", "elevenlabs_bad_response"})


def _wav_duration_seconds(wav: Path) -> float:
    """Duration of a 16 kHz mono 16-bit wav from its size (no ffprobe)."""
    try:
        return max(0.0, (wav.stat().st_size - 44) / 32_000)
    except OSError:
        return 0.0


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

        wav = request.ensure_wav()
        language = None if request.language == "auto" else request.language
        try:
            model = WhisperModel(
                s.local_whisper_model_size,
                device="cpu",
                compute_type=s.local_whisper_compute_type,
            )
            segments, info = model.transcribe(
                str(wav),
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
        segments = segments_from_payload(
            [{"start": seg.start, "end": seg.end, "text": seg.text} for seg in collected]
        )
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
                transcript_text=render_timestamped_text(segments) if segments else transcript_text,
            ),
            detected_language=detected_language,
            duration_seconds=duration,
            backend=backend,
            vast_instance_id=0,
            vast_cost=0.0,
            provider=self.name,
            segments=segments,
        )


PROVIDER_REGISTRY: dict[str, type[TranscribeProvider]] = {
    "vast": VastProvider,
    "openai": OpenAITranscribeProvider,
    "groq": GroqTranscribeProvider,
    "elevenlabs": ElevenLabsTranscribeProvider,
    "local-whisper": LocalWhisperProvider,
}


def estimate_cost_usd(
    duration_seconds: float, settings_obj: Settings | None = None
) -> tuple[str | None, float | None]:
    """The first configured provider and what it would take for this much audio.

    Offline: no provider is asked. ``None`` as the price means that it cannot be
    told from the length, as for a rented GPU."""
    s = settings_obj or default_settings
    name = next(iter(s.transcribe_providers or []), None)
    if name is None or duration_seconds <= 0:
        return name, None
    if name == "elevenlabs":
        credits = ElevenLabsTranscribeProvider(s).estimate_credits(duration_seconds)
        return name, credits * float(s.elevenlabs_usd_per_credit)
    if name in ("groq", "openai"):
        per_minute = getattr(s, f"{name}_transcribe_cost_per_minute_usd")
        return name, duration_seconds / 60.0 * float(per_minute)
    return name, None


def build_provider_chain(
    settings_obj: Settings | None = None,
    *,
    on_instance_created=None,
    on_destroy_failed=None,
    on_destroy_succeeded=None,
    check_monthly_cap=None,
    attempt_store: whisper_client.VastAttemptStore | None = None,
    elevenlabs_budget: ElevenLabsBudget | None = None,
) -> list[TranscribeProvider]:
    """Instantiate the configured provider chain.

    Reads provider names from `settings.transcribe_providers`. Unknown names
    raise `ValueError` rather than being silently dropped — a typo in env
    should be surfaced loudly at process start, not buried in a fallback path.
    The Vast lifecycle callbacks are forwarded only to `VastProvider`, and
    `elevenlabs_budget` (the shared credit ledger) only to
    `ElevenLabsTranscribeProvider`; other providers
    ignore them.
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
        elif name == "elevenlabs":
            chain.append(
                ElevenLabsTranscribeProvider(s, budget=elevenlabs_budget)
            )
        else:
            chain.append(PROVIDER_REGISTRY[name](s))
    return chain
