"""ElevenLabs transcription provider: request shape, timed segments, credit
guards and the fallback classification the chain relies on."""
from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from scribe.config import Settings
from scribe.obs import metrics
from scribe.pipeline import transcribe_providers
from scribe.pipeline.transcribe_providers import (
    ElevenLabsSubscription,
    ElevenLabsTranscribeProvider,
    TranscribeProviderError,
    TranscribeProviderSkippedError,
    TranscribeProviderTimeoutError,
    TranscribeProviderUnavailableError,
    TranscribeProviderUsageLimitError,
    TranscribeRequest,
    build_provider_chain,
    transcribe_with_chain,
)
from scribe.pipeline.whisper_client import TranscribeResult

RESET_UNIX = int(datetime(2026, 12, 22, 10, 28, 53, tzinfo=UTC).timestamp())


@pytest.fixture(autouse=True)
def _reset_state():
    transcribe_providers._reset_breakers_for_test()
    transcribe_providers._reset_elevenlabs_state_for_test()
    yield
    transcribe_providers._reset_breakers_for_test()
    transcribe_providers._reset_elevenlabs_state_for_test()


class _Resp:
    def __init__(self, status: int, payload: dict | None = None, text: str = "") -> None:
        self.status_code = status
        self._payload = payload
        self.text = text or (str(payload) if payload is not None else "")

    def json(self) -> dict:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def _settings(**overrides) -> Settings:
    s = Settings()
    s.elevenlabs_api_key = "xi-test"
    for key, value in overrides.items():
        setattr(s, key, value)
    return s


def _sub(used: int = 15_000, limit: int = 121_000) -> dict:
    return {
        "character_count": used,
        "character_limit": limit,
        "next_character_count_reset_unix": RESET_UNIX,
    }


def _words() -> list[dict]:
    def w(text, start, end, speaker, kind="word"):
        return {"text": text, "start": start, "end": end, "type": kind, "speaker_id": speaker}

    sp = {"text": " ", "type": "spacing", "start": 0, "end": 0}
    return [
        w("Shalom", 0.5, 0.9, "speaker_0"), sp, w("everyone.", 1.0, 1.6, "speaker_0"),
        w("[music]", 2.0, 5.0, "speaker_0", "audio_event"),
        w("Thanks", 6.0, 6.4, "speaker_1"), sp, w("Dana.", 6.5, 7.0, "speaker_1"),
    ]


def _stt_payload(**overrides) -> dict:
    payload = {
        "language_code": "heb",
        "language_probability": 0.98,
        "text": "Shalom everyone. [music] Thanks Dana.",
        "words": _words(),
        "audio_duration_secs": 120.0,
    }
    payload.update(overrides)
    return payload


def _wav(tmp_path: Path, seconds: int = 120) -> Path:
    wav = tmp_path / "input-16k.wav"
    wav.write_bytes(b"\0" * (44 + 32_000 * seconds))
    return wav


def _install(monkeypatch, *, sub=None, stt=None, calls=None):
    calls = calls if calls is not None else []
    subs = sub if isinstance(sub, list) else [sub or _Resp(200, _sub())]

    def fake_get(url, **kwargs):
        calls.append(("GET", url, kwargs))
        return subs.pop(0) if len(subs) > 1 else subs[0]

    def fake_post(url, **kwargs):
        calls.append(("POST", url, kwargs))
        if isinstance(stt, Exception):
            raise stt
        return stt or _Resp(200, _stt_payload())

    monkeypatch.setattr(transcribe_providers.httpx, "get", fake_get)
    monkeypatch.setattr(transcribe_providers.httpx, "post", fake_post)
    return calls


def _request(tmp_path: Path, duration: int | None = 120) -> TranscribeRequest:
    return TranscribeRequest(
        wav=_wav(tmp_path), title="Meeting", source_url="upload://x", duration_seconds=duration
    )


class _Budget:
    """In-memory ElevenLabsBudget with the same checks as the DB ledger."""

    def __init__(self, used: int = 0, fail: Exception | None = None) -> None:
        self.used = used
        self.fail = fail
        self.reserved: dict[int, int] = {}
        self.settled: dict[int, int] = {}
        self.calls: list[dict] = []

    def reserve(self, *, estimate, read_limits):
        if self.fail:
            raise self.fail
        limits = read_limits()
        self.calls.append(dict(estimate=estimate, period_start=limits.period_start,
                               monthly_cap=limits.monthly_cap, available=limits.available))
        if estimate + sum(self.reserved.values()) > limits.available:
            raise TranscribeProviderSkippedError(reason="elevenlabs_account_reserve")
        if limits.monthly_cap and self.used + estimate > limits.monthly_cap:
            raise TranscribeProviderSkippedError(reason="elevenlabs_monthly_cap")
        rid = len(self.calls)
        self.reserved[rid] = estimate
        return rid

    def settle(self, rid, credits):
        self.reserved.pop(rid, None)
        self.settled[rid] = credits
        self.used += credits


def test_registered_and_built_with_budget() -> None:
    s = _settings()
    s.transcribe_providers = ["elevenlabs", "groq", "vast"]
    budget = _Budget()
    chain = build_provider_chain(s, elevenlabs_budget=budget)
    assert [p.name for p in chain] == ["elevenlabs", "groq", "vast"]
    assert isinstance(chain[0], ElevenLabsTranscribeProvider)
    assert chain[0]._budget is budget
    assert chain[0].fallback_after_timeout is True


def test_defaults() -> None:
    s = Settings()
    assert s.elevenlabs_api_key == ""
    assert s.elevenlabs_model == "scribe_v3"
    assert s.elevenlabs_diarize is True
    assert s.elevenlabs_compress_over_mb == pytest.approx(64.0)
    assert s.elevenlabs_monthly_credit_cap_fraction == pytest.approx(0.80)
    assert s.elevenlabs_monthly_credit_cap == 0
    assert s.elevenlabs_account_reserve_fraction == pytest.approx(0.10)
    assert s.elevenlabs_alert_remaining_fraction == pytest.approx(0.20)


def test_unavailable_without_api_key(tmp_path) -> None:
    s = Settings()
    s.elevenlabs_api_key = ""
    with pytest.raises(TranscribeProviderUnavailableError) as exc:
        ElevenLabsTranscribeProvider(s).transcribe(_request(tmp_path))
    assert exc.value.reason == "elevenlabs_no_api_key"


def test_success_builds_timed_segments_speakers_and_credits(monkeypatch, tmp_path) -> None:
    calls = _install(monkeypatch)
    before = metrics.elevenlabs_credits_used_total._value.get()
    result = ElevenLabsTranscribeProvider(_settings()).transcribe(_request(tmp_path))

    post = next(c for c in calls if c[0] == "POST")
    assert post[1] == "https://api.elevenlabs.io/v1/speech-to-text"
    assert post[2]["headers"] == {"xi-api-key": "xi-test"}
    data = post[2]["data"]
    assert data["model_id"] == "scribe_v3"
    assert data["diarize"] == "true"
    assert data["tag_audio_events"] == "true"
    assert data["timestamps_granularity"] == "word"
    assert "language_code" not in data
    assert "no_verbatim" not in data

    assert result.detected_language == "he"
    assert result.credits == 37  # ceil(2 min × 18.4)
    assert result.vast_cost == pytest.approx(37 * 22.0 / 121_000)
    assert metrics.elevenlabs_credits_used_total._value.get() - before == 37
    assert result.duration_seconds == pytest.approx(120.0)
    assert result.segments is not None
    timing_only = [{k: v for k, v in s.items() if k != "words"} for s in result.segments]
    assert timing_only == [
        {"start": 0.5, "end": 5.0, "text": "Shalom everyone. [music]", "speaker": "speaker_0"},
        {"start": 6.0, "end": 7.0, "text": "Thanks Dana.", "speaker": "speaker_1"},
    ]
    from scribe.pipeline.segments import words_match_segment_text

    for seg in result.segments:
        assert words_match_segment_text(seg.get("words", []), seg["text"])
    assert result.segments[0]["words"][2]["type"] == "audio_event"
    assert "2 speakers" in result.backend
    assert "[00:00:00] Speaker 1: Shalom everyone. [music]" in result.transcript_md
    assert "[00:00:06] Speaker 2: Thanks Dana." in result.transcript_md
    assert "- Language probability: 0.980" in result.transcript_md
    # Gauges refreshed from the subscription endpoint.
    assert metrics.elevenlabs_credits_remaining._value.get() == 106_000
    assert metrics.elevenlabs_credits_limit._value.get() == 121_000


def test_language_hint_and_no_verbatim_forwarded(monkeypatch, tmp_path) -> None:
    calls = _install(monkeypatch)
    req = _request(tmp_path)
    req.language = "ru"
    ElevenLabsTranscribeProvider(_settings(elevenlabs_no_verbatim=True, elevenlabs_diarize=False)).transcribe(req)
    data = next(c for c in calls if c[0] == "POST")[2]["data"]
    assert data["language_code"] == "ru"
    assert data["no_verbatim"] == "true"
    assert data["diarize"] == "false"


def test_account_reserve_routes_past_elevenlabs(monkeypatch, tmp_path) -> None:
    calls = _install(monkeypatch, sub=_Resp(200, _sub(used=121_000 - 12_020)))
    with pytest.raises(TranscribeProviderSkippedError) as exc:
        ElevenLabsTranscribeProvider(_settings()).transcribe(_request(tmp_path))
    assert exc.value.reason == "elevenlabs_account_reserve"
    assert not any(c[0] == "POST" for c in calls), "no upload when the reserve would be breached"


def test_monthly_cap_refusal_skips_without_upload(monkeypatch, tmp_path) -> None:
    calls = _install(monkeypatch)
    budget = _Budget(used=99_990)
    with pytest.raises(TranscribeProviderSkippedError) as exc:
        ElevenLabsTranscribeProvider(_settings(), budget=budget).transcribe(_request(tmp_path))
    assert exc.value.reason == "elevenlabs_monthly_cap"
    assert budget.calls[0]["period_start"] == datetime(2026, 11, 22, 10, 28, 53, tzinfo=UTC)
    assert budget.calls[0]["available"] == 106_000 - 12_100
    assert budget.calls[0]["monthly_cap"] == 96_800
    assert not any(c[0] == "POST" for c in calls)


def test_reservation_settled_with_billed_credits(monkeypatch, tmp_path) -> None:
    calls = _install(monkeypatch, sub=[_Resp(200, _sub()), _Resp(200, _sub(used=15_037))])
    budget = _Budget(used=1_000)
    result = ElevenLabsTranscribeProvider(_settings(), budget=budget).transcribe(_request(tmp_path))
    transcribe_providers._wait_for_subscription_refresh()
    assert [method for method, _, _ in calls] == ["GET", "POST", "GET"]
    assert budget.calls[0]["available"] == 106_000 - 12_100
    assert metrics.elevenlabs_credits_remaining._value.get() == 105_963
    assert result.credits == 37
    assert budget.settled == {1: 37}
    assert budget.reserved == {}


def test_failed_upload_releases_reservation(monkeypatch, tmp_path) -> None:
    _install(monkeypatch, stt=_Resp(503, text="busy"))
    budget = _Budget()
    with pytest.raises(TranscribeProviderUnavailableError):
        ElevenLabsTranscribeProvider(_settings(), budget=budget).transcribe(_request(tmp_path))
    assert budget.settled == {1: 0}


def test_ledger_failure_skips_paid_call(monkeypatch, tmp_path) -> None:
    calls = _install(monkeypatch)
    budget = _Budget(fail=RuntimeError("db down"))
    with pytest.raises(TranscribeProviderSkippedError) as exc:
        ElevenLabsTranscribeProvider(_settings(), budget=budget).transcribe(_request(tmp_path))
    assert exc.value.reason == "elevenlabs_budget_unavailable"
    assert not any(c[0] == "POST" for c in calls)


def test_concurrent_reservations_share_headroom(monkeypatch, tmp_path) -> None:
    # 12 150 left: one 37-credit job fits above the 12 100 reserve, a second
    # in-flight one does not.
    _install(monkeypatch, sub=_Resp(200, _sub(used=121_000 - 12_150)))
    budget = _Budget()
    provider = ElevenLabsTranscribeProvider(_settings(), budget=budget)
    first = provider._reserve(37)
    with pytest.raises(TranscribeProviderSkippedError):
        provider._reserve(37)
    provider._settle(first, 37)


def test_duration_estimated_from_wav_when_hint_missing(monkeypatch, tmp_path) -> None:
    _install(monkeypatch, sub=_Resp(200, _sub(used=121_000 - 12_030)))
    # 120 s wav → 37 credits; 12 030 left − 37 < 12 000 reserve.
    with pytest.raises(TranscribeProviderSkippedError):
        ElevenLabsTranscribeProvider(_settings()).transcribe(_request(tmp_path, duration=None))


@pytest.mark.parametrize(
    ("status", "text", "error", "reason"),
    [
        (401, "invalid api key", TranscribeProviderUnavailableError, "elevenlabs_unauthorized"),
        (402, "payment required", TranscribeProviderUsageLimitError, "elevenlabs_usage_limit"),
        (429, "too many", TranscribeProviderUsageLimitError, "elevenlabs_usage_limit"),
        (400, '{"detail":{"status":"quota_exceeded"}}', TranscribeProviderUsageLimitError, "elevenlabs_usage_limit"),
        (503, "busy", TranscribeProviderUnavailableError, "elevenlabs_5xx"),
        (422, "bad file", TranscribeProviderError, "elevenlabs_http_error"),
    ],
)
def test_http_errors_are_classified_for_the_chain(monkeypatch, tmp_path, status, text, error, reason) -> None:
    _install(monkeypatch, stt=_Resp(status, text=text))
    with pytest.raises(error) as exc:
        ElevenLabsTranscribeProvider(_settings()).transcribe(_request(tmp_path))
    assert exc.value.reason == reason


@pytest.mark.parametrize("with_ledger", [False, True], ids=["no-ledger", "ledger"])
def test_subscription_401_is_unavailable(monkeypatch, tmp_path, with_ledger) -> None:
    calls = _install(monkeypatch, sub=_Resp(401, text="unauthorized"))
    budget = _Budget() if with_ledger else None
    with pytest.raises(TranscribeProviderUnavailableError) as exc:
        ElevenLabsTranscribeProvider(_settings(), budget=budget).transcribe(_request(tmp_path))
    assert exc.value.reason == "elevenlabs_unauthorized"
    assert [method for method, _, _ in calls] == ["GET"]


def test_timeout_is_provider_timeout(monkeypatch, tmp_path) -> None:
    _install(monkeypatch, stt=httpx.ReadTimeout("slow"))
    with pytest.raises(TranscribeProviderTimeoutError):
        ElevenLabsTranscribeProvider(_settings()).transcribe(_request(tmp_path))


def test_low_credit_alert_once_per_period(monkeypatch, tmp_path) -> None:
    alerts: list[str] = []
    monkeypatch.setattr(transcribe_providers, "send_admin_alert", lambda text: alerts.append(text) or True)
    _install(monkeypatch, sub=_Resp(200, _sub(used=100_000)))  # 21 000 left < 20% of 121 000
    provider = ElevenLabsTranscribeProvider(_settings())
    provider.transcribe(_request(tmp_path))
    provider.transcribe(_request(tmp_path))
    assert len(alerts) == 1
    assert "21000 of 121000" in alerts[0]
    assert "2026-12-22" in alerts[0]


def test_no_alert_when_credits_healthy(monkeypatch, tmp_path) -> None:
    alerts: list[str] = []
    monkeypatch.setattr(transcribe_providers, "send_admin_alert", lambda text: alerts.append(text) or True)
    _install(monkeypatch)
    ElevenLabsTranscribeProvider(_settings()).transcribe(_request(tmp_path))
    assert alerts == []


def test_slices_offset_times_and_prefix_speakers(monkeypatch, tmp_path) -> None:
    from scribe.pipeline import ffmpeg as ff

    chunks = []
    for i in range(2):
        p = tmp_path / f"upload-{i:03d}.ogg"
        p.write_bytes(b"ogg")
        chunks.append(ff.UploadChunk(path=p, content_type="audio/ogg", offset_seconds=i * 1000.0))
    seen: dict = {}

    def fake_prepare(src, workdir, *, max_bytes, bitrate_kbps, compress_over_bytes):
        seen.update(max_bytes=max_bytes, compress=compress_over_bytes)
        return chunks

    monkeypatch.setattr(transcribe_providers.ffmpeg, "prepare_upload_chunks", fake_prepare)
    _install(monkeypatch)
    result = ElevenLabsTranscribeProvider(_settings()).transcribe(_request(tmp_path))
    assert seen["compress"] == int(64.0 * 1024 * 1024)
    assert seen["max_bytes"] == int(500.0 * 1024 * 1024)
    assert [s["speaker"] for s in result.segments] == [
        "c1_speaker_0", "c1_speaker_1", "c2_speaker_0", "c2_speaker_1",
    ]
    assert result.segments[2]["start"] == pytest.approx(1000.5)
    assert "2 slices" in result.backend
    assert result.credits == 74  # 2 × 120 s billed


def test_period_start_handles_month_lengths() -> None:
    sub = ElevenLabsSubscription(used=0, limit=1, resets_at=datetime(2027, 3, 31, tzinfo=UTC))
    assert sub.period_start == datetime(2027, 2, 28, tzinfo=UTC)
    sub = ElevenLabsSubscription(used=0, limit=1, resets_at=datetime(2027, 1, 5, tzinfo=UTC))
    assert sub.period_start == datetime(2026, 12, 5, tzinfo=UTC)


class _Fake:
    def __init__(self, name, outcome, fallback_after_timeout=False):
        self.name = name
        self.outcome = outcome
        self.fallback_after_timeout = fallback_after_timeout
        self.calls = 0

    def transcribe(self, request):
        self.calls += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _ok(provider: str) -> TranscribeResult:
    return TranscribeResult(
        transcript_md="# t\n\n## Transcript\n\nhi\n", detected_language="en", duration_seconds=1.0,
        backend="fake", vast_instance_id=0, vast_cost=0.0, provider=provider,
    )


def test_chain_budget_exhaustion_falls_back_to_groq(tmp_path) -> None:
    eleven = _Fake("elevenlabs", TranscribeProviderUsageLimitError(reason="elevenlabs_monthly_cap"), True)
    groq = _Fake("groq", _ok("groq"), True)
    vast = _Fake("vast", _ok("vast"))
    result = transcribe_with_chain([eleven, groq, vast], _request(tmp_path))
    assert result.provider == "groq"
    assert vast.calls == 0


def test_chain_reaches_vast_when_both_hosted_fail(tmp_path) -> None:
    eleven = _Fake("elevenlabs", TranscribeProviderUnavailableError(reason="elevenlabs_unauthorized"), True)
    groq = _Fake("groq", TranscribeProviderError(reason="groq_cost_cap"), True)
    vast = _Fake("vast", _ok("vast"))
    assert transcribe_with_chain([eleven, groq, vast], _request(tmp_path)).provider == "vast"


def test_second_slice_failure_charges_first_slice(monkeypatch, tmp_path) -> None:
    from scribe.pipeline import ffmpeg as ff

    chunks = []
    for i in range(2):
        p = tmp_path / f"upload-{i:03d}.ogg"
        p.write_bytes(b"ogg")
        chunks.append(ff.UploadChunk(path=p, content_type="audio/ogg", offset_seconds=i * 120.0))
    monkeypatch.setattr(transcribe_providers.ffmpeg, "prepare_upload_chunks", lambda *a, **k: chunks)
    replies = iter([_Resp(200, _stt_payload()), _Resp(429, text="rate")])
    monkeypatch.setattr(transcribe_providers.httpx, "get", lambda *a, **k: _Resp(200, _sub()))
    monkeypatch.setattr(transcribe_providers.httpx, "post", lambda *a, **k: next(replies))
    budget = _Budget()
    with pytest.raises(TranscribeProviderUsageLimitError):
        ElevenLabsTranscribeProvider(_settings(), budget=budget).transcribe(_request(tmp_path, duration=240))
    assert budget.settled == {1: 37}


def test_partial_timings_keep_full_text(monkeypatch, tmp_path) -> None:
    words = [
        {"text": "שלום", "start": 0.1, "end": 0.5, "type": "word", "speaker_id": "speaker_0"},
        {"text": " ", "type": "spacing"},
        {"text": "חסר", "start": None, "end": None, "type": "word", "speaker_id": "speaker_0"},
        {"text": " ", "type": "spacing"},
        {"text": "עולם", "start": 1.0, "end": 1.4, "type": "word", "speaker_id": "speaker_0"},
    ]
    _install(monkeypatch, stt=_Resp(200, _stt_payload(text="שלום חסר עולם", words=words)))
    result = ElevenLabsTranscribeProvider(_settings()).transcribe(_request(tmp_path))
    assert "שלום חסר עולם" in result.transcript_md
    assert result.segments is not None
    assert result.segments[0]["start"] == pytest.approx(0.1)
    assert result.segments[0]["text"] == "שלום חסר עולם"


def test_no_space_speaker_change_keeps_word_timings(monkeypatch, tmp_path) -> None:
    words = [
        {"text": "你好", "start": 0.1, "end": 0.5, "type": "word", "speaker_id": "speaker_0"},
        {"text": "世界", "start": 0.6, "end": 1.0, "type": "word", "speaker_id": "speaker_1"},
    ]
    payload = _stt_payload(language_code="zho", text="你好世界", words=words)
    _install(monkeypatch, stt=_Resp(200, payload))
    result = ElevenLabsTranscribeProvider(_settings()).transcribe(_request(tmp_path))
    assert result.segments is not None
    assert [seg["words"] for seg in result.segments] == [
        [{"text": "你好", "start": 0.1, "end": 0.5, "type": "word"}],
        [{"text": "世界", "start": 0.6, "end": 1.0, "type": "word"}],
    ]


def test_word_split_across_segments_falls_back_to_plain_text(monkeypatch, tmp_path) -> None:
    words = [
        {"text": "now", "start": 0.0, "end": 0.3, "type": "word"},
        {"text": "here", "start": 1.9, "end": 2.1, "type": "word"},
    ]
    _install(monkeypatch, stt=_Resp(200, _stt_payload(text="nowhere", words=words)))
    result = ElevenLabsTranscribeProvider(_settings()).transcribe(_request(tmp_path))
    assert result.segments is None
    assert result.transcript_md.split("## Transcript\n\n", 1)[1].strip() == "nowhere"


def test_words_missing_falls_back_to_plain_text(monkeypatch, tmp_path) -> None:
    _install(monkeypatch, stt=_Resp(200, _stt_payload(words=[])))
    result = ElevenLabsTranscribeProvider(_settings()).transcribe(_request(tmp_path))
    assert result.segments is None
    assert "Shalom everyone. [music] Thanks Dana." in result.transcript_md
    assert "[00:00:00]" not in result.transcript_md


def test_budget_skip_does_not_trip_breaker(tmp_path) -> None:
    skip = TranscribeProviderSkippedError(reason="elevenlabs_monthly_cap")
    groq = _Fake("groq", _ok("groq"), True)
    for _ in range(5):
        eleven = _Fake("elevenlabs", skip, True)
        assert transcribe_with_chain([eleven, groq], _request(tmp_path)).provider == "groq"
        assert eleven.calls == 1
    assert transcribe_providers.get_breaker("elevenlabs").state == "closed"
    eleven_ok = _Fake("elevenlabs", _ok("elevenlabs"), True)
    assert transcribe_with_chain([eleven_ok, groq], _request(tmp_path)).provider == "elevenlabs"


def test_budget_skip_hands_back_half_open_trial(tmp_path, monkeypatch) -> None:
    from scribe.pipeline import summary_providers

    now = [1000.0]
    monkeypatch.setattr(summary_providers, "_now", lambda: now[0])
    breaker = transcribe_providers.get_breaker("elevenlabs")
    breaker.record("unavailable", mode="allow")
    breaker.record("unavailable", mode="allow")
    assert breaker.state == "tripped"
    now[0] += 10_000
    groq = _Fake("groq", _ok("groq"), True)
    transcribe_with_chain(
        [_Fake("elevenlabs", TranscribeProviderSkippedError(reason="elevenlabs_monthly_cap"), True), groq],
        _request(tmp_path),
    )
    assert breaker.state == "half_open"
    assert breaker.acquire() == "trial"


def test_reservation_uses_exact_wav_length_not_metadata_hint(monkeypatch, tmp_path) -> None:
    _install(monkeypatch)
    budget = _Budget()
    # Metadata says 60 s, the wav holds 120 s: reserve for 120 s + margin.
    ElevenLabsTranscribeProvider(_settings(), budget=budget).transcribe(_request(tmp_path, duration=60))
    assert budget.calls[0]["estimate"] == 38


@pytest.mark.parametrize("stt", [httpx.ReadTimeout("lost"), _Resp(200, text="[]")])
def test_unconfirmed_outcome_keeps_slice_charged(monkeypatch, tmp_path, stt) -> None:
    if isinstance(stt, _Resp):
        stt._payload = []
    _install(monkeypatch, stt=stt)
    budget = _Budget()
    with pytest.raises(TranscribeProviderError):
        ElevenLabsTranscribeProvider(_settings(), budget=budget).transcribe(_request(tmp_path))
    assert budget.settled == {1: 37}


def test_audio_event_cannot_hide_a_missing_word(monkeypatch, tmp_path) -> None:
    words = [
        {"text": "Please", "start": 0.0, "end": 0.4, "type": "word"},
        {"text": " ", "type": "spacing"},
        {"text": "[music]", "start": 0.5, "end": 1.0, "type": "audio_event"},
        {"text": " ", "type": "spacing"},
        {"text": "leave", "start": 1.1, "end": 1.4, "type": "word"},
    ]
    _install(monkeypatch, stt=_Resp(200, _stt_payload(text="Please never leave", words=words)))
    result = ElevenLabsTranscribeProvider(_settings()).transcribe(_request(tmp_path))
    assert result.segments is None
    assert "Please never leave" in result.transcript_md


def test_unexpected_exception_hands_back_half_open_trial(tmp_path, monkeypatch) -> None:
    from scribe.pipeline import summary_providers

    now = [1000.0]
    monkeypatch.setattr(summary_providers, "_now", lambda: now[0])
    breaker = transcribe_providers.get_breaker("elevenlabs")
    breaker.record("unavailable", mode="allow")
    breaker.record("unavailable", mode="allow")
    now[0] += 10_000
    with pytest.raises(AttributeError):
        transcribe_with_chain([_Fake("elevenlabs", AttributeError("bug"), True)], _request(tmp_path))
    assert breaker.acquire() == "trial"


def test_reservation_and_settlement_round_each_slice(monkeypatch, tmp_path) -> None:
    from scribe.pipeline import ffmpeg as ff

    wav = tmp_path / "input-16k.wav"
    wav.write_bytes(b"\0" * (44 + 32_000 * 104))
    offsets = [0.0, 27.0, 54.0, 81.0]
    chunks = []
    for i, off in enumerate(offsets):
        p = tmp_path / f"upload-{i:03d}.ogg"
        p.write_bytes(b"ogg")
        chunks.append(ff.UploadChunk(path=p, content_type="audio/ogg", offset_seconds=off))
    monkeypatch.setattr(transcribe_providers.ffmpeg, "prepare_upload_chunks", lambda *a, **k: chunks)
    durations = iter([27.0, 27.0, 27.0, 23.0])
    monkeypatch.setattr(transcribe_providers.httpx, "get", lambda *a, **k: _Resp(200, _sub()))
    monkeypatch.setattr(
        transcribe_providers.httpx, "post",
        lambda *a, **k: _Resp(200, _stt_payload(audio_duration_secs=next(durations))),
    )
    budget = _Budget()
    result = ElevenLabsTranscribeProvider(_settings(), budget=budget).transcribe(
        TranscribeRequest(wav=wav, title="t", source_url="upload://x")
    )
    # ceil(27/60*18.4)=9 ×3 + ceil(23/60*18.4)=8 → 35 billed; +1 spare per request reserved.
    assert result.credits == 35
    assert budget.settled == {1: 35}
    assert budget.calls[0]["estimate"] == 9 * 3 + 8 + 4


@pytest.mark.parametrize(
    ("limit", "overrides", "cap", "reserve"),
    [
        (121_000, {}, 96_800, 12_100),          # Creator
        (600_000, {}, 480_000, 60_000),         # Pro: no config change needed
        (600_000, {"elevenlabs_monthly_credit_cap": 150_000}, 150_000, 60_000),
        (121_000, {"elevenlabs_account_reserve_credits": 20_000}, 96_800, 20_000),
        (600_000, {"elevenlabs_monthly_credit_cap_fraction": 0.5,
                   "elevenlabs_account_reserve_fraction": 0.2}, 300_000, 120_000),
    ],
)
def test_guards_scale_with_plan_limit(limit, overrides, cap, reserve) -> None:
    sub = ElevenLabsSubscription(used=0, limit=limit, resets_at=None)
    s = _settings(**overrides)
    assert sub.monthly_cap(s) == cap
    assert sub.account_reserve(s) == reserve


def test_elevenlabs_uses_source_audio_without_materializing_wav(monkeypatch, tmp_path) -> None:
    calls = _install(monkeypatch)
    src = tmp_path / "source.webm"
    src.write_bytes(b"webm-audio-bytes")
    workdir = tmp_path / "work"

    def fail_wav() -> Path:
        raise AssertionError("WAV should not be materialized when ElevenLabs succeeds")

    req = TranscribeRequest(
        wav=None,
        title="Meeting",
        source_url="https://youtu.be/abc",
        duration_seconds=120,
        source_audio=src,
        source_has_video=False,
        workdir=workdir,
        prepare_wav=fail_wav,
    )
    result = ElevenLabsTranscribeProvider(_settings()).transcribe(req)
    post = next(c for c in calls if c[0] == "POST")
    filename, payload_bytes, content_type = post[2]["files"]["file"]
    assert filename == "source.webm"
    assert payload_bytes == b"webm-audio-bytes"
    assert content_type == "audio/webm"
    assert req.wav is None
    assert result.credits == 37


def test_elevenlabs_forwards_has_video_and_uses_workdir(monkeypatch, tmp_path) -> None:
    from scribe.pipeline import ffmpeg as ff

    src = tmp_path / "uploads" / "clip.mp4"
    src.parent.mkdir()
    src.write_bytes(b"mp4-bytes")
    workdir = tmp_path / "job-tmp"
    ogg = workdir / "elevenlabs-upload" / "upload.ogg"
    ogg.parent.mkdir(parents=True)
    ogg.write_bytes(b"ogg-bytes")
    seen: dict = {}

    def fake_prepare(audio_src, out_dir, **kwargs):
        seen.update(src=audio_src, out_dir=out_dir, kwargs=kwargs)
        return [ff.UploadChunk(path=ogg, content_type="audio/ogg", offset_seconds=0.0)]

    monkeypatch.setattr(transcribe_providers.ffmpeg, "prepare_upload_chunks", fake_prepare)
    _install(monkeypatch)
    req = TranscribeRequest(
        wav=None,
        title="Clip",
        source_url="upload://clip",
        duration_seconds=120,
        source_audio=src,
        source_has_video=True,
        workdir=workdir,
    )
    ElevenLabsTranscribeProvider(_settings()).transcribe(req)
    assert seen["src"] == src
    assert seen["out_dir"] == workdir / "elevenlabs-upload"
    assert seen["kwargs"]["has_video"] is True


def test_chain_materializes_wav_lazily_on_fallback_to_wav_provider(tmp_path) -> None:
    src = tmp_path / "source.webm"
    src.write_bytes(b"webm")
    wav = _wav(tmp_path)
    wav_calls = 0

    def prepare_wav() -> Path:
        nonlocal wav_calls
        wav_calls += 1
        return wav

    class _HostedFail(_Fake):
        accepts_source_audio = True

    class _WavOk(_Fake):
        accepts_source_audio = False

        def transcribe(self, request):
            assert request.wav == wav
            return super().transcribe(request)

    eleven = _HostedFail("elevenlabs", TranscribeProviderUsageLimitError(reason="elevenlabs_usage_limit"), True)
    vast = _WavOk("vast", _ok("vast"))
    req = TranscribeRequest(
        wav=None,
        title="t",
        source_url="https://youtu.be/x",
        duration_seconds=120,
        source_audio=src,
        prepare_wav=prepare_wav,
    )
    result = transcribe_with_chain([eleven, vast], req)
    assert result.provider == "vast"
    assert wav_calls == 1
    assert req.wav == wav


def test_pro_plan_limit_flows_into_reservation(monkeypatch, tmp_path) -> None:
    _install(monkeypatch, sub=_Resp(200, _sub(used=100_000, limit=600_000)))
    budget = _Budget()
    ElevenLabsTranscribeProvider(_settings(), budget=budget).transcribe(_request(tmp_path))
    assert budget.calls[0]["monthly_cap"] == 480_000
    assert budget.calls[0]["available"] == 500_000 - 60_000


def test_direct_passthrough_for_typical_20min_youtube_audio(monkeypatch, tmp_path) -> None:
    """A ~20 MB (20-min @ 128 kbps) YouTube webm uploads directly without ffmpeg re-encode (#527)."""
    calls = _install(monkeypatch)
    src = tmp_path / "video.webm"
    # Sparse 20 MiB file: real st_size without writing 20 MiB of disk blocks,
    # and we stub read_bytes so the test stays fast and low-memory.
    with src.open("wb") as fh:
        fh.truncate(20 * 1024 * 1024)
    monkeypatch.setattr(Path, "read_bytes", lambda self: b"webm-20mb-stub" if self == src else b"")

    def fail_encode(*_a, **_k):
        raise AssertionError("ffmpeg Opus re-encode should not run for <= 32 MB audio-only source")

    monkeypatch.setattr(transcribe_providers.ffmpeg, "_encode_opus", fail_encode)
    req = TranscribeRequest(
        wav=None,
        title="20-min Talk",
        source_url="https://youtu.be/abc12345678",
        duration_seconds=1200,
        source_audio=src,
        source_has_video=False,
        workdir=tmp_path / "work",
    )
    ElevenLabsTranscribeProvider(_settings()).transcribe(req)
    post = next(c for c in calls if c[0] == "POST")
    filename, _payload, content_type = post[2]["files"]["file"]
    assert filename == "video.webm"
    assert content_type == "audio/webm"


def test_post_transcribe_subscription_refresh_runs_off_critical_path(monkeypatch, tmp_path) -> None:
    """Post-transcribe GET /v1/user/subscription must not block transcribe() return (#527)."""
    release_refresh = threading.Event()
    refresh_started = threading.Event()
    get_count = 0

    def fake_get(url, **kwargs):
        nonlocal get_count
        get_count += 1
        if get_count == 1:
            return _Resp(200, _sub(used=15_000))
        refresh_started.set()
        release_refresh.wait(timeout=2.0)
        return _Resp(200, _sub(used=15_368))

    monkeypatch.setattr(transcribe_providers.httpx, "get", fake_get)
    monkeypatch.setattr(
        transcribe_providers.httpx, "post",
        lambda url, **kwargs: _Resp(200, _stt_payload(audio_duration_secs=1200.0)),
    )

    budget = _Budget()
    t0 = time.monotonic()
    result = ElevenLabsTranscribeProvider(_settings(), budget=budget).transcribe(
        _request(tmp_path, duration=1200)
    )
    elapsed = time.monotonic() - t0

    # transcribe() returned without waiting for the blocked refresh GET.
    assert elapsed < 0.5
    assert result.credits == 368
    assert budget.settled == {1: 368}
    assert refresh_started.wait(timeout=2.0)
    release_refresh.set()
    transcribe_providers._wait_for_subscription_refresh()
    assert metrics.elevenlabs_credits_remaining._value.get() == 121_000 - 15_368


def test_post_transcribe_subscription_refresh_error_is_isolated(monkeypatch, tmp_path) -> None:
    """A failure in the background subscription refresh never fails or leaks out of transcribe()."""
    get_count = 0

    def fake_get(url, **kwargs):
        nonlocal get_count
        get_count += 1
        if get_count == 1:
            return _Resp(200, _sub())
        raise httpx.ConnectError("transient network blip")

    monkeypatch.setattr(transcribe_providers.httpx, "get", fake_get)
    monkeypatch.setattr(
        transcribe_providers.httpx, "post",
        lambda url, **kwargs: _Resp(200, _stt_payload()),
    )

    result = ElevenLabsTranscribeProvider(_settings(), budget=_Budget()).transcribe(_request(tmp_path))
    transcribe_providers._wait_for_subscription_refresh()
    assert result.credits == 37


def test_latency_benchmark_20min_elevenlabs_job(monkeypatch, tmp_path) -> None:
    """Scaled timing benchmark proving latency win over the 8 MB re-encode + sync refresh baseline (#527).

    Uses 1:50 scaled realistic delays matching PROD v0.32.12 measurements:
      - Opus CPU re-encode for ~20-min audio: ~20s -> 0.40s
      - ElevenLabs subscription GET:          ~1.5s -> 0.03s
      - ElevenLabs speech-to-text POST:      ~11.0s -> 0.22s
    """
    encode_delay = 0.40
    sub_get_delay = 0.03
    stt_post_delay = 0.22

    src = tmp_path / "talk-20m.webm"
    with src.open("wb") as fh:
        fh.truncate(20 * 1024 * 1024)
    real_read_bytes = Path.read_bytes
    monkeypatch.setattr(
        Path, "read_bytes",
        lambda self: b"webm-20mb-stub" if self == src else real_read_bytes(self),
    )

    encode_calls = 0

    def fake_encode(audio_src: Path, dest: Path, **_kwargs) -> Path:
        nonlocal encode_calls
        encode_calls += 1
        time.sleep(encode_delay)
        dest.write_bytes(b"ogg-stub")
        return dest

    def fake_get(url, **kwargs):
        time.sleep(sub_get_delay)
        return _Resp(200, _sub())

    def fake_post(url, **kwargs):
        time.sleep(stt_post_delay)
        return _Resp(200, _stt_payload(audio_duration_secs=1200.0))

    monkeypatch.setattr(transcribe_providers.ffmpeg, "_encode_opus", fake_encode)
    monkeypatch.setattr(transcribe_providers.httpx, "get", fake_get)
    monkeypatch.setattr(transcribe_providers.httpx, "post", fake_post)

    def _make_req(name: str) -> TranscribeRequest:
        return TranscribeRequest(
            wav=None,
            title="20m Talk",
            source_url="https://youtu.be/abc12345678",
            duration_seconds=1200,
            source_audio=src,
            source_has_video=False,
            workdir=tmp_path / name,
        )

    # Baseline (old 8 MB threshold + synchronous post-transcribe refresh):
    old_provider = ElevenLabsTranscribeProvider(
        _settings(elevenlabs_compress_over_mb=8.0), budget=_Budget()
    )
    t0 = time.monotonic()
    old_provider.transcribe(_make_req("baseline"))
    transcribe_providers._wait_for_subscription_refresh()  # simulate prior synchronous wait
    baseline_s = time.monotonic() - t0
    assert encode_calls == 1

    # Optimized (default 32 MB threshold + async post-transcribe refresh):
    new_provider = ElevenLabsTranscribeProvider(_settings(), budget=_Budget())
    t1 = time.monotonic()
    new_provider.transcribe(_make_req("optimized"))
    optimized_s = time.monotonic() - t1
    transcribe_providers._wait_for_subscription_refresh()
    assert encode_calls == 1  # no encode on optimized path

    # Optimized path avoids both the 0.40s Opus encode and the 0.03s post-STT GET.
    assert baseline_s - optimized_s >= 0.35
    assert optimized_s < baseline_s * 0.55


def test_subscription_refresh_coalesces_inflight_thread(monkeypatch) -> None:
    """Concurrent refresh triggers do not accumulate daemon threads."""
    started = threading.Event()
    release = threading.Event()
    calls = 0

    def fake_get(url, **kwargs):
        nonlocal calls
        calls += 1
        started.set()
        release.wait(timeout=2.0)
        return _Resp(200, _sub(used=20_000))

    monkeypatch.setattr(transcribe_providers.httpx, "get", fake_get)
    provider = ElevenLabsTranscribeProvider(_settings())

    provider._schedule_subscription_refresh()
    assert started.wait(timeout=2.0)
    first_thread = transcribe_providers._subscription_refresh_thread
    provider._schedule_subscription_refresh()
    provider._schedule_subscription_refresh()
    assert transcribe_providers._subscription_refresh_thread is first_thread

    release.set()
    transcribe_providers._wait_for_subscription_refresh()
    # Triggers during the in-flight read collapse into one trailing read, so
    # the spend settled after the first GET started still reaches the gauges.
    assert calls == 2
    assert transcribe_providers._subscription_refresh_thread is None
    assert transcribe_providers._subscription_refresh_pending is False


def test_subscription_refresh_single_flight_under_concurrent_triggers(monkeypatch) -> None:
    """Jobs settling at once from many threads never run two GETs together."""
    release = threading.Event()
    in_flight = 0
    max_in_flight = 0
    calls = 0
    guard = threading.Lock()

    def fake_get(url, **kwargs):
        nonlocal in_flight, max_in_flight, calls
        with guard:
            calls += 1
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        release.wait(timeout=2.0)
        with guard:
            in_flight -= 1
        return _Resp(200, _sub(used=20_000))

    monkeypatch.setattr(transcribe_providers.httpx, "get", fake_get)
    provider = ElevenLabsTranscribeProvider(_settings())
    barrier = threading.Barrier(16)

    def trigger() -> None:
        barrier.wait(timeout=2.0)
        provider._schedule_subscription_refresh()

    workers = [threading.Thread(target=trigger) for _ in range(16)]
    for w in workers:
        w.start()
    for w in workers:
        w.join(timeout=2.0)
    release.set()
    transcribe_providers._wait_for_subscription_refresh()
    assert max_in_flight == 1
    assert 1 <= calls <= 2
    assert transcribe_providers._subscription_refresh_thread is None


def test_background_refresh_does_not_overwrite_newer_reserve_snapshot(monkeypatch, tmp_path) -> None:
    """A slow post-STT refresh must not roll back the next job's ledger-time read."""
    first_started = threading.Event()
    release_first = threading.Event()
    calls = 0

    def fake_get(url, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            first_started.set()
            release_first.wait(timeout=2.0)
            return _Resp(200, _sub(used=10_000))  # stale: started before the reserve read
        return _Resp(200, _sub(used=30_000))

    monkeypatch.setattr(transcribe_providers.httpx, "get", fake_get)
    provider = ElevenLabsTranscribeProvider(_settings(), budget=_Budget())

    provider._schedule_subscription_refresh()
    assert first_started.wait(timeout=2.0)
    provider._reserve(100)
    assert metrics.elevenlabs_credits_remaining._value.get() == 121_000 - 30_000

    release_first.set()
    transcribe_providers._wait_for_subscription_refresh()
    assert metrics.elevenlabs_credits_remaining._value.get() == 121_000 - 30_000
    assert transcribe_providers.last_elevenlabs_subscription().used == 30_000


def test_subscription_observe_ignores_stale_out_of_order_response(monkeypatch) -> None:
    """A slower earlier subscription GET must not overwrite a newer gauge reading."""
    first_started = threading.Event()
    release_first = threading.Event()
    calls = 0

    def fake_get(url, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            first_started.set()
            release_first.wait(timeout=2.0)
            return _Resp(200, _sub(used=10_000))  # stale earlier response
        return _Resp(200, _sub(used=25_000))  # newer response

    monkeypatch.setattr(transcribe_providers.httpx, "get", fake_get)
    provider = ElevenLabsTranscribeProvider(_settings())

    provider._schedule_subscription_refresh()
    assert first_started.wait(timeout=2.0)

    # Newer synchronous fetch completes while the background refresh is still in flight.
    provider.fetch_subscription()
    assert metrics.elevenlabs_credits_remaining._value.get() == 121_000 - 25_000

    # Stale earlier response finishes later and must not roll back the gauges.
    release_first.set()
    transcribe_providers._wait_for_subscription_refresh()
    assert metrics.elevenlabs_credits_remaining._value.get() == 121_000 - 25_000
    assert transcribe_providers.last_elevenlabs_subscription().used == 25_000


def _phase(phase: str, suffix: str = "_count") -> float:
    from prometheus_client import REGISTRY

    return REGISTRY.get_sample_value(
        f"scribe_transcribe_provider_phase_seconds{suffix}",
        {"provider": "elevenlabs", "phase": phase},
    ) or 0.0


def test_reserve_and_request_phases_are_timed_separately(monkeypatch, tmp_path) -> None:
    """#527: /metrics splits upload prep, subscription reserve, and upload+ASR."""
    real_prepare = transcribe_providers.ffmpeg.prepare_upload_chunks

    def fake_prepare(*args, **kwargs):
        time.sleep(0.01)
        return real_prepare(*args, **kwargs)

    def fake_get(url, **kwargs):
        time.sleep(0.02)
        return _Resp(200, _sub())

    def fake_post(url, **kwargs):
        time.sleep(0.06)
        return _Resp(200, _stt_payload())

    monkeypatch.setattr(transcribe_providers.ffmpeg, "prepare_upload_chunks", fake_prepare)
    monkeypatch.setattr(transcribe_providers.httpx, "get", fake_get)
    monkeypatch.setattr(transcribe_providers.httpx, "post", fake_post)
    before = {p: (_phase(p), _phase(p, "_sum")) for p in ("prepare", "reserve", "request")}

    ElevenLabsTranscribeProvider(_settings(), budget=_Budget()).transcribe(_request(tmp_path))
    transcribe_providers._wait_for_subscription_refresh()

    assert _phase("prepare") == before["prepare"][0] + 1
    assert _phase("reserve") == before["reserve"][0] + 1
    assert _phase("request") == before["request"][0] + 1
    assert _phase("prepare", "_sum") - before["prepare"][1] >= 0.008
    assert _phase("request", "_sum") - before["request"][1] >= 0.05
    assert _phase("reserve", "_sum") - before["reserve"][1] >= 0.015


def test_prepare_phase_observed_when_audio_prep_fails(monkeypatch, tmp_path) -> None:
    def boom(*_a, **_k):
        raise transcribe_providers.ffmpeg.FfmpegError("opus encode failed")

    monkeypatch.setattr(transcribe_providers.ffmpeg, "prepare_upload_chunks", boom)
    before = _phase("prepare")
    with pytest.raises(TranscribeProviderError) as exc:
        ElevenLabsTranscribeProvider(_settings(), budget=_Budget()).transcribe(_request(tmp_path))
    assert exc.value.reason == "elevenlabs_audio_prep"
    assert _phase("prepare") == before + 1


def test_request_phase_observed_when_upload_fails(monkeypatch, tmp_path) -> None:
    _install(monkeypatch, stt=_Resp(503, text="down"))
    before = _phase("request")
    with pytest.raises(TranscribeProviderUnavailableError):
        ElevenLabsTranscribeProvider(_settings(), budget=_Budget()).transcribe(_request(tmp_path))
    assert _phase("request") == before + 1
