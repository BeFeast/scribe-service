"""Tests for the transcription provider chain + per-provider circuit breaker
(see scribe.pipeline.transcribe_providers).

Mirrors tests/test_summary_circuit_breaker.py: the chain machinery and breaker
transitions are exercised with scripted fake providers (no real GPU / network),
plus focused unit tests for the concrete VastProvider / OpenAITranscribeProvider
/ LocalWhisperProvider backends.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from scribe.config import Settings
from scribe.obs import metrics
from scribe.pipeline import summary_providers, transcribe_providers
from scribe.pipeline.transcribe_providers import (
    GroqTranscribeProvider,
    LocalWhisperProvider,
    OpenAITranscribeProvider,
    TranscribeChainError,
    TranscribeProviderError,
    TranscribeProviderTimeoutError,
    TranscribeProviderUnavailableError,
    TranscribeProviderUsageLimitError,
    TranscribeRequest,
    VastProvider,
    build_provider_chain,
    transcribe_with_chain,
)
from scribe.pipeline.whisper_client import (
    TranscribeResult,
    TranscribeTimeoutError,
    WhisperError,
)


@pytest.fixture(autouse=True)
def _reset_breakers() -> None:
    transcribe_providers._reset_breakers_for_test()
    yield
    transcribe_providers._reset_breakers_for_test()


class _Clock:
    """Patchable monotonic clock so tests can fast-forward past the cooldown.

    The reused CircuitBreaker reads time via summary_providers._now, so the
    clock is installed there.
    """

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def advance(self, secs: float) -> None:
        self.now += secs

    def __call__(self) -> float:
        return self.now


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    c = _Clock()
    monkeypatch.setattr(summary_providers, "_now", c)
    return c


def _result(provider: str = "vast", *, cost: float = 0.0) -> TranscribeResult:
    return TranscribeResult(
        transcript_md="# t\n\n## Transcript\n\nhi\n",
        detected_language="en",
        duration_seconds=12.0,
        backend="fake",
        vast_instance_id=0,
        vast_cost=cost,
        provider=provider,
    )


class _FakeProvider:
    """Replays a scripted sequence of results / exceptions."""

    def __init__(self, name: str, script: list[object]) -> None:
        self.name = name
        self.script: list[object] = list(script)
        self.calls = 0

    def transcribe(self, request: TranscribeRequest) -> TranscribeResult:
        self.calls += 1
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item()
        assert isinstance(item, TranscribeResult)
        return item


def _req(tmp_path: Path | None = None) -> TranscribeRequest:
    wav = (tmp_path or Path("/tmp")) / "input-16k.wav"
    return TranscribeRequest(wav=wav, title="t", source_url="https://example/x")


def _counter_value(counter, **labels: str) -> float:
    for metric in counter.collect():
        for sample in metric.samples:
            if not sample.name.endswith("_total"):
                continue
            if all(sample.labels.get(k) == labels[k] for k in labels):
                return float(sample.value)
    return 0.0


def _gauge_value(gauge, **labels: str) -> float:
    for metric in gauge.collect():
        for sample in metric.samples:
            if all(sample.labels.get(k) == labels[k] for k in labels):
                return float(sample.value)
    return 0.0


# ---------- chain: Vast-failure → fallback (AC1) ------------------------------


def test_vast_failure_falls_through_to_fallback_and_records_provider() -> None:
    vast = _FakeProvider(
        "vast",
        script=[TranscribeProviderUnavailableError(reason="vast_unavailable")],
    )
    fallback = _FakeProvider("openai", script=[_result("openai", cost=0.02)])

    result = transcribe_with_chain([vast, fallback], _req())

    assert vast.calls == 1
    assert fallback.calls == 1
    # The chain stamps the serving provider on the result (provider recorded).
    assert result.provider == "openai"


def test_chain_stamps_serving_provider_even_if_result_disagrees() -> None:
    # Provider returns a result mislabelled "vast"; the chain overrides it with
    # the provider's own name so the recorded provider is always authoritative.
    fallback = _FakeProvider("openai", script=[_result("vast")])
    result = transcribe_with_chain([fallback], _req())
    assert result.provider == "openai"


def test_wallclock_timeout_propagates_and_is_not_a_fallthrough() -> None:
    vast = _FakeProvider(
        "vast", script=[TranscribeTimeoutError("transcribe timed out after 5s")]
    )
    fallback = _FakeProvider("openai", script=[_result("openai")])
    with pytest.raises(TranscribeTimeoutError):
        transcribe_with_chain([vast, fallback], _req())
    # Fallback must NOT run once the whole-job budget is blown.
    assert fallback.calls == 0


def test_empty_chain_raises_no_providers() -> None:
    with pytest.raises(TranscribeChainError) as exc:
        transcribe_with_chain([], _req())
    assert exc.value.reason == "no_providers"


def test_all_providers_failed_raises_chain_exhausted() -> None:
    before = _counter_value(metrics.transcribe_chain_outcome_total, outcome="all_failed")
    bad = _FakeProvider(
        "vast", script=[TranscribeProviderUnavailableError(reason="vast_unavailable")]
    )
    with pytest.raises(TranscribeChainError) as exc:
        transcribe_with_chain([bad], _req())
    assert exc.value.reason == "chain_exhausted"
    after = _counter_value(metrics.transcribe_chain_outcome_total, outcome="all_failed")
    assert after == before + 1


def test_chain_outcome_labels(clock: _Clock) -> None:
    first = _counter_value(metrics.transcribe_chain_outcome_total, outcome="success_first")
    transcribe_with_chain([_FakeProvider("vast", [_result("vast")])], _req())
    assert _counter_value(
        metrics.transcribe_chain_outcome_total, outcome="success_first"
    ) == first + 1

    after_fb = _counter_value(
        metrics.transcribe_chain_outcome_total, outcome="success_after_fallback"
    )
    transcribe_with_chain(
        [
            _FakeProvider("vast", [TranscribeProviderUnavailableError(reason="x")]),
            _FakeProvider("openai", [_result("openai")]),
        ],
        _req(),
    )
    assert _counter_value(
        metrics.transcribe_chain_outcome_total, outcome="success_after_fallback"
    ) == after_fb + 1


# ---------- breaker open / close transitions (AC4) ----------------------------


def test_breaker_trips_vast_after_threshold_then_skips_it(clock: _Clock) -> None:
    """Default threshold is 2: after two consecutive Vast failures the breaker
    trips and the third run skips Vast without a call, serving the fallback."""
    assert Settings().transcribe_breaker_threshold == 2
    vast = _FakeProvider(
        "vast",
        script=[
            TranscribeProviderUnavailableError(reason="vast_unavailable"),
            TranscribeProviderUnavailableError(reason="vast_unavailable"),
        ],
    )
    fallback = _FakeProvider("openai", script=[_result("openai")] * 5)

    for _ in range(2):
        transcribe_with_chain([vast, fallback], _req())
    assert vast.calls == 2
    assert transcribe_providers.get_breaker("vast").state == "tripped"
    assert _gauge_value(metrics.transcribe_provider_state, provider="vast") == 2

    skipped_before = _counter_value(
        metrics.transcribe_provider_calls_total, provider="vast", result="skipped_tripped"
    )
    result = transcribe_with_chain([vast, fallback], _req())
    assert result.provider == "openai"
    assert vast.calls == 2  # vast was skipped, not called
    skipped_after = _counter_value(
        metrics.transcribe_provider_calls_total, provider="vast", result="skipped_tripped"
    )
    assert skipped_after == skipped_before + 1


def test_breaker_half_open_trial_success_closes_and_serves_vast_again(
    clock: _Clock,
) -> None:
    vast = _FakeProvider(
        "vast",
        script=[
            TranscribeProviderUnavailableError(reason="vast_unavailable"),
            TranscribeProviderUnavailableError(reason="vast_unavailable"),
            _result("vast"),  # trial after cooldown
            _result("vast"),  # normal call once closed
        ],
    )
    fallback = _FakeProvider("openai", script=[_result("openai")] * 5)

    for _ in range(2):
        transcribe_with_chain([vast, fallback], _req())
    assert transcribe_providers.get_breaker("vast").state == "tripped"

    # Skipped while tripped.
    transcribe_with_chain([vast, fallback], _req())
    assert vast.calls == 2

    clock.advance(601)
    result = transcribe_with_chain([vast, fallback], _req())
    assert result.provider == "vast"  # trial ran and won
    assert vast.calls == 3
    assert transcribe_providers.get_breaker("vast").state == "closed"

    result = transcribe_with_chain([vast, fallback], _req())
    assert result.provider == "vast"
    assert vast.calls == 4


def test_breaker_half_open_trial_failure_re_trips(clock: _Clock) -> None:
    vast = _FakeProvider(
        "vast",
        script=[TranscribeProviderUnavailableError(reason="vast_unavailable")] * 3,
    )
    fallback = _FakeProvider("openai", script=[_result("openai")] * 5)

    for _ in range(2):
        transcribe_with_chain([vast, fallback], _req())
    assert transcribe_providers.get_breaker("vast").state == "tripped"

    clock.advance(601)
    transcribe_with_chain([vast, fallback], _req())  # trial fails
    assert vast.calls == 3
    assert transcribe_providers.get_breaker("vast").state == "tripped"


# ---------- build_provider_chain ----------------------------------------------


def test_build_provider_chain_default_is_vast_only(monkeypatch) -> None:
    monkeypatch.delenv("SCRIBE_TRANSCRIBE_PROVIDERS", raising=False)
    assert Settings().transcribe_providers == ["vast"]
    chain = build_provider_chain(Settings())
    assert [p.name for p in chain] == ["vast"]
    assert isinstance(chain[0], VastProvider)


def test_build_provider_chain_returns_configured_order() -> None:
    s = Settings()
    s.transcribe_providers = ["vast", "openai", "local-whisper"]
    chain = build_provider_chain(s)
    assert [p.name for p in chain] == ["vast", "openai", "local-whisper"]


def test_build_provider_chain_rejects_unknown_provider() -> None:
    s = Settings()
    s.transcribe_providers = ["vast", "bogus"]
    with pytest.raises(ValueError, match="bogus"):
        build_provider_chain(s)


def test_build_provider_chain_forwards_callbacks_only_to_vast() -> None:
    s = Settings()
    s.transcribe_providers = ["vast", "openai"]
    created: list[int] = []
    cb = created.append
    chain = build_provider_chain(s, on_instance_created=cb)
    vast = chain[0]
    assert isinstance(vast, VastProvider)
    assert vast._on_instance_created is cb
    # The hosted provider does not receive Vast lifecycle callbacks.
    assert isinstance(chain[1], OpenAITranscribeProvider)


# ---------- VastProvider translation ------------------------------------------


def test_vast_provider_translates_whisper_error(monkeypatch) -> None:
    def boom(*_a, **_k):
        raise WhisperError("no Vast instance became ready; last error: ...")

    monkeypatch.setattr(transcribe_providers.whisper_client, "transcribe", boom)
    with pytest.raises(TranscribeProviderUnavailableError) as exc:
        VastProvider().transcribe(_req())
    assert exc.value.reason == "vast_unavailable"
    assert "no Vast instance" in exc.value.details


def test_vast_provider_classifies_post_retry_429_as_usage_limit(monkeypatch) -> None:
    """A typed VastRateLimitedError (429 survived the client's bounded
    retries, #426) is rate-limit pressure, not an outage."""
    from scribe.pipeline.whisper_client import VastRateLimitedError

    def boom(*_a, **_k):
        raise VastRateLimitedError(
            "Vast API GET /instances/47189946/: HTTP 429: too frequent"
        )

    monkeypatch.setattr(transcribe_providers.whisper_client, "transcribe", boom)
    with pytest.raises(TranscribeProviderUsageLimitError) as exc:
        VastProvider().transcribe(_req())
    assert exc.value.reason == "vast_rate_limited"


def test_vast_provider_aggregated_429_text_stays_unavailable(monkeypatch) -> None:
    """An offers-exhausted error that merely EMBEDS "HTTP 429" text (last
    per-offer error) must not be misread as rate-limit pressure (#426)."""

    def boom(*_a, **_k):
        raise WhisperError(
            "no Vast instance became ready; last error: Vast API GET /instances/: "
            "HTTP 429: too frequent; blacklisted host_ids=[]"
        )

    monkeypatch.setattr(transcribe_providers.whisper_client, "transcribe", boom)
    with pytest.raises(TranscribeProviderUnavailableError) as exc:
        VastProvider().transcribe(_req())
    assert exc.value.reason == "vast_unavailable"


def test_vast_provider_propagates_wallclock_timeout(monkeypatch) -> None:
    def boom(*_a, **_k):
        raise TranscribeTimeoutError("transcribe timed out after 1800s")

    monkeypatch.setattr(transcribe_providers.whisper_client, "transcribe", boom)
    with pytest.raises(TranscribeTimeoutError):
        VastProvider().transcribe(_req())


def test_vast_provider_forwards_lifecycle_callbacks(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def fake_transcribe(wav, **kwargs):
        seen.update(kwargs)
        return _result("vast", cost=0.01)

    monkeypatch.setattr(
        transcribe_providers.whisper_client, "transcribe", fake_transcribe
    )
    cb = lambda _i: None  # noqa: E731
    provider = VastProvider(on_instance_created=cb, check_monthly_cap=lambda: None)
    result = provider.transcribe(_req())
    assert result.vast_cost == 0.01
    assert seen["on_instance_created"] is cb
    assert callable(seen["check_monthly_cap"])


# ---------- OpenAITranscribeProvider ------------------------------------------


class _FakeResp:
    def __init__(self, status_code: int, payload: dict | None = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self) -> dict:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def _openai_settings(**overrides) -> Settings:
    s = Settings()
    s.openai_transcribe_api_key = "test-key"
    s.openai_transcribe_max_job_cost_usd = 0.50
    s.openai_transcribe_cost_per_minute_usd = 0.006
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


def test_openai_unavailable_without_api_key() -> None:
    s = Settings()
    s.openai_transcribe_api_key = ""
    with pytest.raises(TranscribeProviderUnavailableError) as exc:
        OpenAITranscribeProvider(s).transcribe(_req())
    assert exc.value.reason == "openai_no_api_key"


def test_openai_success_builds_result_and_cost(monkeypatch, tmp_path) -> None:
    wav = tmp_path / "input-16k.wav"
    wav.write_bytes(b"RIFFfake")
    posted: dict = {}

    def fake_post(url, **kwargs):
        posted["url"] = url
        posted["data"] = kwargs.get("data")
        return _FakeResp(
            200,
            payload={"text": "hello world", "language": "en", "duration": 120.0},
        )

    monkeypatch.setattr(transcribe_providers.httpx, "post", fake_post)
    req = TranscribeRequest(wav=wav, title="My Title", source_url="https://e/x")
    result = OpenAITranscribeProvider(_openai_settings()).transcribe(req)

    assert result.provider == "openai"
    assert "hello world" in result.transcript_md
    assert "# My Title" in result.transcript_md
    assert result.detected_language == "en"
    # 120s = 2 min * $0.006 = $0.012
    assert result.vast_cost == pytest.approx(0.012)
    assert posted["url"].endswith("/audio/transcriptions")


def test_openai_cost_cap_rejects_before_upload(monkeypatch, tmp_path) -> None:
    wav = tmp_path / "input-16k.wav"
    wav.write_bytes(b"RIFFfake")
    called = {"post": False}

    def fake_post(*_a, **_k):
        called["post"] = True
        return _FakeResp(200, payload={"text": "x"})

    monkeypatch.setattr(transcribe_providers.httpx, "post", fake_post)
    # 2h of audio at $0.006/min = $0.72 > $0.50 cap.
    req = TranscribeRequest(
        wav=wav, title="t", source_url="https://e/x", duration_seconds=7200
    )
    with pytest.raises(TranscribeProviderError) as exc:
        OpenAITranscribeProvider(_openai_settings()).transcribe(req)
    assert exc.value.reason == "openai_cost_cap"
    assert called["post"] is False  # no money spent


def test_openai_429_is_usage_limit(monkeypatch, tmp_path) -> None:
    wav = tmp_path / "input-16k.wav"
    wav.write_bytes(b"x")
    monkeypatch.setattr(
        transcribe_providers.httpx, "post", lambda *_a, **_k: _FakeResp(429, text="slow down")
    )
    with pytest.raises(TranscribeProviderUsageLimitError):
        OpenAITranscribeProvider(_openai_settings()).transcribe(_req(tmp_path))


def test_openai_5xx_is_unavailable(monkeypatch, tmp_path) -> None:
    wav = tmp_path / "input-16k.wav"
    wav.write_bytes(b"x")
    monkeypatch.setattr(
        transcribe_providers.httpx, "post", lambda *_a, **_k: _FakeResp(503, text="down")
    )
    with pytest.raises(TranscribeProviderUnavailableError):
        OpenAITranscribeProvider(_openai_settings()).transcribe(_req(tmp_path))


def test_openai_timeout_is_timeout(monkeypatch, tmp_path) -> None:
    import httpx as _httpx

    wav = tmp_path / "input-16k.wav"
    wav.write_bytes(b"x")

    def boom(*_a, **_k):
        raise _httpx.TimeoutException("timed out")

    monkeypatch.setattr(transcribe_providers.httpx, "post", boom)
    with pytest.raises(TranscribeProviderTimeoutError):
        OpenAITranscribeProvider(_openai_settings()).transcribe(_req(tmp_path))


# ---------- LocalWhisperProvider ----------------------------------------------


def test_local_whisper_unavailable_when_dependency_missing(monkeypatch, tmp_path) -> None:
    # Force `from faster_whisper import WhisperModel` to raise ImportError,
    # regardless of whether the optional dependency is installed.
    monkeypatch.setitem(sys.modules, "faster_whisper", None)
    wav = tmp_path / "input-16k.wav"
    wav.write_bytes(b"x")
    with pytest.raises(TranscribeProviderUnavailableError) as exc:
        LocalWhisperProvider().transcribe(_req(tmp_path))
    assert exc.value.reason == "faster_whisper_missing"


# ---------- settings defaults -------------------------------------------------


def test_settings_defaults_match_issue_spec() -> None:
    s = Settings()
    assert s.transcribe_providers == ["vast"]
    assert s.transcribe_breaker_window_secs == 900
    assert s.transcribe_breaker_threshold == 2
    assert s.transcribe_breaker_cooldown_secs == 600


@pytest.mark.parametrize("failure_kind", ["transfer", "remote_command"])
def test_vast_deadline_before_outer_timer_does_not_fall_through(monkeypatch, failure_kind):
    from scribe.pipeline import whisper_client as wc

    def expire(context, *_args, **_kwargs):
        context.deadline = wc.time.monotonic() - 1
        assert not context._cancelled
        if failure_kind == "transfer":
            context.raise_if_cancelled()
        raise WhisperError("command timed out after remaining job budget")

    monkeypatch.setattr(wc, "_transcribe_impl", expire)
    fallback = _FakeProvider("openai", script=[_result("openai")])
    with pytest.raises(TranscribeTimeoutError):
        transcribe_with_chain([VastProvider(), fallback], _req())
    assert fallback.calls == 0


# ---------- GroqTranscribeProvider + upload preparation -----------------------


def _groq_settings(**overrides) -> Settings:
    s = Settings()
    s.groq_transcribe_api_key = "gsk-test"
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


def test_groq_registered_and_built_in_chain_order() -> None:
    s = Settings()
    s.transcribe_providers = ["vast", "groq"]
    chain = build_provider_chain(s)
    assert [p.name for p in chain] == ["vast", "groq"]
    assert isinstance(chain[1], GroqTranscribeProvider)


def test_groq_defaults() -> None:
    s = Settings()
    assert s.groq_transcribe_base_url == "https://api.groq.com/openai/v1"
    assert s.groq_transcribe_model == "whisper-large-v3-turbo"
    assert s.groq_transcribe_max_upload_mb < 25


def test_groq_unavailable_without_api_key() -> None:
    s = Settings()
    s.groq_transcribe_api_key = ""
    with pytest.raises(TranscribeProviderUnavailableError) as exc:
        GroqTranscribeProvider(s).transcribe(_req())
    assert exc.value.reason == "groq_no_api_key"
    assert "SCRIBE_GROQ_TRANSCRIBE_API_KEY" in exc.value.details


def test_groq_success_normalizes_language_name(monkeypatch, tmp_path) -> None:
    wav = tmp_path / "input-16k.wav"
    wav.write_bytes(b"RIFFfake")
    posted: dict = {}

    def fake_post(url, **kwargs):
        posted["url"] = url
        posted["data"] = kwargs["data"]
        posted["auth"] = kwargs["headers"]["Authorization"]
        posted["ctype"] = kwargs["files"]["file"][2]
        return _FakeResp(200, payload={"text": " shalom ", "language": "Hebrew", "duration": 60.0})

    monkeypatch.setattr(transcribe_providers.httpx, "post", fake_post)
    result = GroqTranscribeProvider(_groq_settings()).transcribe(
        TranscribeRequest(wav=wav, title="T", source_url="https://e/x")
    )
    assert posted["url"] == "https://api.groq.com/openai/v1/audio/transcriptions"
    assert posted["data"]["model"] == "whisper-large-v3-turbo"
    assert posted["auth"] == "Bearer gsk-test"
    assert posted["ctype"] == "audio/wav"  # small wav goes as-is, lossless
    assert result.provider == "groq"
    assert result.detected_language == "he"
    assert "shalom" in result.transcript_md
    assert result.vast_cost == pytest.approx(0.04 / 60)


def test_groq_joins_slices_in_order(monkeypatch, tmp_path) -> None:
    from scribe.pipeline import ffmpeg as ff

    wav = tmp_path / "input-16k.wav"
    wav.write_bytes(b"x")
    chunks = []
    for i in range(3):
        p = tmp_path / f"upload-{i:03d}.ogg"
        p.write_bytes(b"ogg")
        chunks.append(ff.UploadChunk(path=p, content_type="audio/ogg", offset_seconds=i * 600.0))
    seen: dict = {}

    def fake_prepare(src, workdir, *, max_bytes, bitrate_kbps):
        seen["max_bytes"] = max_bytes
        seen["bitrate"] = bitrate_kbps
        return chunks

    replies = iter([
        {"text": "one", "language": "english", "duration": 600.0},
        {"text": "two", "language": "russian", "duration": 600.0},
        {"text": "three", "language": "english", "duration": 300.0},
    ])
    names: list[str] = []

    def fake_post(url, **kwargs):
        names.append(kwargs["files"]["file"][0])
        return _FakeResp(200, payload=next(replies))

    monkeypatch.setattr(transcribe_providers.ffmpeg, "prepare_upload_chunks", fake_prepare)
    monkeypatch.setattr(transcribe_providers.httpx, "post", fake_post)
    result = GroqTranscribeProvider(_groq_settings()).transcribe(_req(tmp_path))
    assert names == ["upload-000.ogg", "upload-001.ogg", "upload-002.ogg"]
    assert "one two three" in result.transcript_md
    assert result.detected_language == "en"
    assert result.duration_seconds == pytest.approx(1500.0)
    assert "3 slices" in result.backend
    assert seen["max_bytes"] == int(24.0 * 1024 * 1024)
    assert seen["bitrate"] == 32


def test_groq_request_phase_observed_per_slice(monkeypatch, tmp_path) -> None:
    """#527: each hosted upload+ASR call lands in the phase histogram."""
    from prometheus_client import REGISTRY

    from scribe.pipeline import ffmpeg as ff

    wav = tmp_path / "input-16k.wav"
    wav.write_bytes(b"x")
    chunks = []
    for i in range(2):
        p = tmp_path / f"upload-{i:03d}.ogg"
        p.write_bytes(b"ogg")
        chunks.append(ff.UploadChunk(path=p, content_type="audio/ogg", offset_seconds=i * 600.0))
    monkeypatch.setattr(
        transcribe_providers.ffmpeg, "prepare_upload_chunks", lambda *_a, **_k: chunks
    )
    monkeypatch.setattr(
        transcribe_providers.httpx, "post",
        lambda *_a, **_k: _FakeResp(200, payload={"text": "hi", "language": "en", "duration": 600.0}),
    )
    labels = {"provider": "groq", "phase": "request"}
    prep_labels = {"provider": "groq", "phase": "prepare"}
    name = "scribe_transcribe_provider_phase_seconds_count"
    before = REGISTRY.get_sample_value(name, labels) or 0.0
    before_prep = REGISTRY.get_sample_value(name, prep_labels) or 0.0
    GroqTranscribeProvider(_groq_settings()).transcribe(_req(tmp_path))
    assert REGISTRY.get_sample_value(name, prep_labels) == before_prep + 1
    assert REGISTRY.get_sample_value(name, labels) == before + 2
    assert REGISTRY.get_sample_value(name, {"provider": "groq", "phase": "reserve"}) is None


def test_groq_slice_429_is_usage_limit(monkeypatch, tmp_path) -> None:
    wav = tmp_path / "input-16k.wav"
    wav.write_bytes(b"x")
    monkeypatch.setattr(
        transcribe_providers.httpx, "post", lambda *_a, **_k: _FakeResp(429, text="rate")
    )
    with pytest.raises(TranscribeProviderUsageLimitError) as exc:
        GroqTranscribeProvider(_groq_settings()).transcribe(_req(tmp_path))
    assert exc.value.reason == "groq_usage_limit"


def test_groq_audio_prep_failure_advances_chain(monkeypatch, tmp_path) -> None:
    from scribe.pipeline import ffmpeg as ff

    def boom(*_a, **_k):
        raise ff.FfmpegError("opus encode failed")

    monkeypatch.setattr(transcribe_providers.ffmpeg, "prepare_upload_chunks", boom)
    with pytest.raises(TranscribeProviderError) as exc:
        GroqTranscribeProvider(_groq_settings()).transcribe(_req(tmp_path))
    assert exc.value.reason == "groq_audio_prep"


def _sine_wav(path: Path, seconds: int) -> Path:
    import subprocess

    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi",
         "-i", f"sine=frequency=440:duration={seconds}", "-ar", "16000", "-ac", "1", str(path)],
        check=True,
    )
    return path


@pytest.mark.skipif(__import__("shutil").which("ffmpeg") is None, reason="needs ffmpeg")
def test_prepare_upload_chunks_passthrough_compress_and_split(tmp_path) -> None:
    from scribe.pipeline import ffmpeg as ff

    wav = _sine_wav(tmp_path / "input-16k.wav", 120)  # ~3.8 MB
    size = wav.stat().st_size

    same = ff.prepare_upload_chunks(wav, tmp_path / "a", max_bytes=size + 1)
    assert [c.path for c in same] == [wav]

    small = ff.prepare_upload_chunks(wav, tmp_path / "b", max_bytes=size // 2)
    assert len(small) == 1 and small[0].content_type == "audio/ogg"
    opus_size = small[0].path.stat().st_size
    assert opus_size < size // 4

    sliced = ff.prepare_upload_chunks(wav, tmp_path / "c", max_bytes=opus_size // 2)
    assert len(sliced) >= 2
    assert all(c.path.stat().st_size <= opus_size // 2 for c in sliced)
    assert [c.offset_seconds for c in sliced] == sorted(c.offset_seconds for c in sliced)
    assert sliced[0].offset_seconds == 0.0


# ---------- chain: hosted fallback after the Vast wall-clock timeout ----------


class _FastFake(_FakeProvider):
    fallback_after_timeout = True


def test_vast_wallclock_timeout_falls_through_to_hosted_fallback() -> None:
    vast = _FakeProvider("vast", script=[TranscribeTimeoutError("transcribe timed out after 1800s")])
    slow = _FakeProvider("local-whisper", script=[_result("local-whisper")])
    groq = _FastFake("groq", script=[_result("groq")])
    attempts: list[tuple[str, str]] = []
    result = transcribe_with_chain([vast, slow, groq], _req(), attempts=attempts)
    assert result.provider == "groq"
    assert slow.calls == 0
    assert [a[0] for a in attempts] == ["vast", "local-whisper", "groq"]
    assert attempts[1][1] == "skipped_after_timeout"
    assert attempts[0][1].startswith("timeout")


def test_vast_wallclock_timeout_still_raises_without_hosted_fallback() -> None:
    vast = _FakeProvider("vast", script=[TranscribeTimeoutError("t")])
    slow = _FakeProvider("local-whisper", script=[_result("local-whisper")])
    with pytest.raises(TranscribeTimeoutError):
        transcribe_with_chain([vast, slow], _req())
    assert slow.calls == 0


def test_hosted_providers_are_marked_fast() -> None:
    assert GroqTranscribeProvider.fallback_after_timeout is True
    assert OpenAITranscribeProvider.fallback_after_timeout is True
    assert getattr(LocalWhisperProvider, "fallback_after_timeout", False) is False
    assert getattr(VastProvider, "fallback_after_timeout", False) is False
