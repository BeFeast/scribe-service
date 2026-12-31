"""Worker-level end-to-end: Vast forced to fail → job completes via the
configured fallback transcription provider, and the transcript records it
(acceptance criteria #1 and #2 of issue #358).

Uses the real provider chain (build_provider_chain + transcribe_with_chain):
the only seams are the Vast GPU call (forced to raise) and the OpenAI HTTP POST
(mocked), so the fallback wiring itself is exercised, not stubbed out.
"""
from __future__ import annotations

import pytest

from scribe.db.models import Job, JobStatus, Transcript
from scribe.pipeline.downloader import DownloadResult


class _FakeResp:
    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = ""

    def json(self) -> dict:
        return self._payload


def test_vast_failure_completes_job_via_openai_fallback(db_session, monkeypatch, tmp_path):
    from scribe.config import settings
    from scribe.pipeline import summarizer as summarizer_module
    from scribe.pipeline import transcribe_providers, whisper_client
    from scribe.worker import loop as worker_loop

    transcribe_providers._reset_breakers_for_test()

    audio = tmp_path / "audio.m4a"
    audio.write_text("audio", encoding="utf-8")
    wav = tmp_path / "input-16k.wav"
    wav.write_bytes(b"RIFFfake-wav-bytes")

    # Opt into the fallback chain and give the hosted provider a key.
    monkeypatch.setattr(settings, "transcribe_providers", ["vast", "openai"])
    monkeypatch.setattr(settings, "openai_transcribe_api_key", "test-key")

    monkeypatch.setattr(
        worker_loop.downloader,
        "download_audio",
        lambda *_a, **_k: DownloadResult(
            audio_path=audio,
            title="fallback video",
            video_id="youtube:fallback",
            duration_seconds=60,
        ),
    )
    monkeypatch.setattr(worker_loop.ffmpeg, "to_wav_16k_mono", lambda *_a, **_k: wav)

    # Vast is forced to fail as if every offer is unavailable.
    def vast_down(*_a, **_k):
        raise whisper_client.WhisperError("no Vast instance became ready; last error: outage")

    monkeypatch.setattr(worker_loop.whisper_client, "transcribe", vast_down)

    # The hosted Whisper API answers successfully.
    def fake_post(url, **_kwargs):
        return _FakeResp(200, {"text": "fallback transcript text", "language": "en", "duration": 60.0})

    monkeypatch.setattr(transcribe_providers.httpx, "post", fake_post)

    monkeypatch.setattr(
        worker_loop.summarizer,
        "summarize",
        lambda *_a, **_k: summarizer_module.SummaryResult(summary_md="summary", tags=["x"]),
    )
    monkeypatch.setattr(worker_loop.shutil, "rmtree", lambda *_a, **_k: None)

    job = Job(
        url="https://youtu.be/fallback",
        video_id="pending:fallback",
        status=JobStatus.downloading,
    )
    db_session.add(job)
    db_session.commit()

    spend_before = _spend(transcribe_providers.metrics, provider="openai")
    worker_loop.process_job(db_session, job)
    transcribe_providers._wait_for_subscription_refresh()

    db_session.refresh(job)
    transcript = db_session.query(Transcript).filter_by(job_id=job.id).one()
    assert job.status == JobStatus.done
    # Provider selection is recorded on the transcript (AC2).
    assert transcript.transcribe_provider == "openai"
    # vast_cost stays NULL for a non-Vast provider (daily cap is Vast-only).
    assert transcript.vast_cost is None
    assert "fallback transcript text" in transcript.transcript_md
    # Hosted spend is surfaced on its own metric line: 60s = 1min * $0.006.
    spend_after = _spend(transcribe_providers.metrics, provider="openai")
    assert spend_after - spend_before == pytest.approx(0.006)


def _spend(metrics_module, *, provider: str) -> float:
    counter = metrics_module.transcribe_provider_spend_usd_total
    for metric in counter.collect():
        for sample in metric.samples:
            if sample.name.endswith("_total") and sample.labels.get("provider") == provider:
                return float(sample.value)
    return 0.0


def test_elevenlabs_job_persists_segments_credits_and_counts_toward_cap(db_session, monkeypatch, tmp_path):
    from datetime import UTC, datetime, timedelta

    from scribe.config import settings
    from scribe.pipeline import summarizer as summarizer_module
    from scribe.pipeline import transcribe_providers
    from scribe.worker import loop as worker_loop

    transcribe_providers._reset_breakers_for_test()
    transcribe_providers._reset_elevenlabs_state_for_test()
    from scribe.db.models import ElevenLabsCreditEntry as _Ledger

    db_session.query(_Ledger).delete()
    db_session.commit()

    audio = tmp_path / "audio.m4a"
    audio.write_text("audio", encoding="utf-8")

    monkeypatch.setattr(settings, "transcribe_providers", ["elevenlabs", "groq", "vast"])
    monkeypatch.setattr(settings, "elevenlabs_api_key", "xi-test")
    monkeypatch.setattr(
        worker_loop.downloader,
        "download_audio",
        lambda *_a, **_k: DownloadResult(
            audio_path=audio, title="meeting", video_id="upload:meeting", duration_seconds=60,
        ),
    )
    monkeypatch.setattr(
        worker_loop.ffmpeg,
        "probe_media",
        lambda *_a, **_k: worker_loop.ffmpeg.MediaProbe(
            has_video=False, has_audio=True, duration_seconds=60,
        ),
    )

    def fail_to_wav(*_a, **_k):
        raise AssertionError("to_wav_16k_mono should not run for ElevenLabs-first jobs")

    monkeypatch.setattr(worker_loop.ffmpeg, "to_wav_16k_mono", fail_to_wav)
    reset = int((datetime.now(UTC) + timedelta(days=10)).timestamp())
    monkeypatch.setattr(
        transcribe_providers.httpx, "get",
        lambda *_a, **_k: _FakeResp(200, {
            "character_count": 1000, "character_limit": 121000,
            "next_character_count_reset_unix": reset,
        }),
    )
    words = [
        {"text": "Shalom.", "start": 0.2, "end": 0.9, "type": "word", "speaker_id": "speaker_0"},
        {"text": "Hi.", "start": 1.5, "end": 2.0, "type": "word", "speaker_id": "speaker_1"},
    ]
    monkeypatch.setattr(
        transcribe_providers.httpx, "post",
        lambda *_a, **_k: _FakeResp(200, {
            "language_code": "heb", "language_probability": 0.99, "text": "Shalom. Hi.",
            "words": words, "audio_duration_secs": 60.0,
        }),
    )
    monkeypatch.setattr(
        worker_loop.summarizer, "summarize",
        lambda *_a, **_k: summarizer_module.SummaryResult(summary_md="summary", tags=["x"]),
    )
    monkeypatch.setattr(worker_loop.shutil, "rmtree", lambda *_a, **_k: None)

    job = Job(url="upload://meeting", video_id="pending:meeting", status=JobStatus.downloading)
    db_session.add(job)
    db_session.commit()
    worker_loop.process_job(db_session, job)
    transcribe_providers._wait_for_subscription_refresh()

    db_session.refresh(job)
    transcript = db_session.query(Transcript).filter_by(job_id=job.id).one()
    assert job.status == JobStatus.done
    assert transcript.transcribe_provider == "elevenlabs"
    assert transcript.lang == "he"
    assert transcript.vast_cost is None
    assert transcript.transcribe_credits == 19  # ceil(1 min × 18.4)
    assert transcript.transcript_segments is not None
    assert len(transcript.transcript_segments) == 2
    assert transcript.transcript_segments[0]["text"] == "Shalom."
    assert transcript.transcript_segments[1]["text"] == "Hi."
    from fastapi.testclient import TestClient

    from scribe.api.routes import get_session
    from scribe.main import app

    expected_words = [[{k: v for k, v in word.items() if k != "speaker_id"}] for word in words]
    assert [seg["words"] for seg in transcript.transcript_segments] == expected_words
    path = f"/transcripts/{transcript.id}/segments.json"
    monkeypatch.setitem(app.dependency_overrides, get_session, lambda: db_session)
    with TestClient(app) as client:
        default = client.get(path).json()["segments"]
        detailed = client.get(path, params={"include": "words"}).json()["segments"]
    assert [seg.pop("words") for seg in detailed] == expected_words
    assert detailed == default
    assert "[00:00:01] Speaker 2: Hi." in transcript.transcript_md

    from scribe.db.models import ElevenLabsCreditEntry
    from scribe.worker import elevenlabs_budget

    entry = db_session.query(ElevenLabsCreditEntry).filter_by(job_id=job.id).one()
    assert (entry.status, entry.estimate, entry.credits) == ("charged", 20, 19)
    factory = worker_loop.sessionmaker(bind=db_session.get_bind())
    assert elevenlabs_budget.credits_used_since(factory, datetime.now(UTC) - timedelta(days=1)) == 19
    # Deleting the transcript does not hide the spend from the monthly cap.
    db_session.delete(transcript)
    db_session.commit()
    assert elevenlabs_budget.credits_used_since(factory, datetime.now(UTC) - timedelta(days=1)) == 19


def test_elevenlabs_ledger_serialises_concurrent_reservations(db_session):
    import threading
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import text

    from scribe.db.models import ElevenLabsCreditEntry
    from scribe.pipeline.transcribe_providers import ElevenLabsCreditLimits, TranscribeProviderSkippedError
    from scribe.worker import elevenlabs_budget
    from scribe.worker import loop as worker_loop

    db_session.query(ElevenLabsCreditEntry).delete()
    db_session.commit()
    factory = worker_loop.sessionmaker(bind=db_session.get_bind())
    budget = elevenlabs_budget.DbElevenLabsBudget(factory)
    period = datetime.now(UTC) - timedelta(days=1)
    results: list[object] = []
    barrier = threading.Barrier(2)

    def tight_headroom():
        return ElevenLabsCreditLimits(period_start=period, monthly_cap=1000, available=20)

    def tight_monthly_cap():
        # A separate connection cannot acquire the lock during the subscription read.
        with factory() as observer:
            assert observer.scalar(
                text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": elevenlabs_budget._LOCK_KEY}
            ) is False
        return ElevenLabsCreditLimits(period_start=period, monthly_cap=30, available=1000)

    def worker():
        barrier.wait()
        try:
            results.append(budget.reserve(estimate=19, read_limits=tight_headroom))
        except TranscribeProviderSkippedError as exc:
            results.append(exc.reason)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(map(str, results))[-1] == "elevenlabs_account_reserve"
    reservation = next(r for r in results if isinstance(r, int))
    budget.settle(reservation, 19)
    with pytest.raises(TranscribeProviderSkippedError) as exc:
        budget.reserve(estimate=19, read_limits=tight_monthly_cap)
    assert exc.value.reason == "elevenlabs_monthly_cap"
    # The account counter has not caught up with the charge yet: a stale
    # reading of 20 spare must not let a second 19-credit job through.
    with pytest.raises(TranscribeProviderSkippedError) as exc:
        budget.reserve(estimate=19, read_limits=tight_headroom)
    assert exc.value.reason == "elevenlabs_account_reserve"
    released = budget.reserve(estimate=5, read_limits=tight_monthly_cap)
    budget.settle(released, 0)
    assert elevenlabs_budget.credits_used_since(factory, period) == 19


def test_elevenlabs_job_rejects_video_only_before_transcribing(db_session, monkeypatch, tmp_path):
    from scribe.config import settings
    from scribe.pipeline import transcribe_providers
    from scribe.worker import loop as worker_loop

    transcribe_providers._reset_breakers_for_test()
    transcribe_providers._reset_elevenlabs_state_for_test()

    silent = tmp_path / "silent.mp4"
    silent.write_bytes(b"mp4")
    monkeypatch.setattr(settings, "transcribe_providers", ["elevenlabs", "vast"])
    monkeypatch.setattr(settings, "elevenlabs_api_key", "xi-test")
    monkeypatch.setattr(
        worker_loop.downloader,
        "download_audio",
        lambda *_a, **_k: DownloadResult(
            audio_path=silent, title="silent", video_id="youtube:silent", duration_seconds=10,
        ),
    )
    monkeypatch.setattr(
        worker_loop.ffmpeg,
        "probe_media",
        lambda *_a, **_k: worker_loop.ffmpeg.MediaProbe(
            has_video=True, has_audio=False, duration_seconds=10,
        ),
    )

    def fail_chain(*_a, **_k):
        raise AssertionError("transcription chain must not run for video-only media")

    monkeypatch.setattr(worker_loop.transcribe_providers, "transcribe_with_chain", fail_chain)
    monkeypatch.setattr(worker_loop.shutil, "rmtree", lambda *_a, **_k: None)

    job = Job(url="https://youtu.be/silent", video_id="pending:silent", status=JobStatus.downloading)
    db_session.add(job)
    db_session.commit()

    worker_loop.process_job(db_session, job)
    transcribe_providers._wait_for_subscription_refresh()
    db_session.refresh(job)
    assert job.status == JobStatus.failed
    assert job.error is not None
    assert worker_loop.ffmpeg.NO_AUDIO_STREAM_MESSAGE in job.error
