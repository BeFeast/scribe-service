"""Operator retry while the transcription chain is tripped (#478).

Pure breaker-helper tests always run; the route and worker-claim tests need
SCRIBE_TEST_DATABASE_URL (Postgres) like the rest of the DB suite.
"""
from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from scribe.api import routes as routes_module
from scribe.config import settings
from scribe.db.models import Job, JobStatus, Transcript
from scribe.main import app
from scribe.pipeline import summary_providers, transcribe_providers
from scribe.pipeline.downloader import DownloadResult
from scribe.pipeline.summary_providers import CircuitBreaker
from scribe.pipeline.transcribe_providers import TranscribeChainError
from scribe.worker import loop as worker_loop
from scribe.worker.loop import _claim_next_job

COOLDOWN_S = 600.0
TRIAL_WAIT_S = 60
MAX_WAIT_S = 3600
PROVIDERS = ["vast", "openai"]


class _Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def advance(self, secs: float) -> None:
        self.now += secs

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _reset_breakers():
    transcribe_providers._reset_breakers_for_test()
    yield
    transcribe_providers._reset_breakers_for_test()


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    c = _Clock()
    monkeypatch.setattr(summary_providers, "_now", c)
    return c


@pytest.fixture()
def chain(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setattr(settings, "transcribe_providers", list(PROVIDERS))
    monkeypatch.setattr(settings, "transcribe_recovery_trial_wait_secs", TRIAL_WAIT_S)
    monkeypatch.setattr(settings, "transcribe_recovery_max_wait_secs", MAX_WAIT_S)
    return PROVIDERS


def _trip(name: str, *, cooldown_secs: float = COOLDOWN_S) -> CircuitBreaker:
    breaker = CircuitBreaker(name, window_secs=60, threshold=1, cooldown_secs=cooldown_secs)
    transcribe_providers._breakers[name] = breaker
    breaker.record("unavailable", mode="allow")
    assert breaker.state == "tripped"
    return breaker


def _closed(name: str) -> CircuitBreaker:
    breaker = CircuitBreaker(name, window_secs=60, threshold=1, cooldown_secs=COOLDOWN_S)
    transcribe_providers._breakers[name] = breaker
    return breaker


def _trial_held(name: str, clock: _Clock) -> CircuitBreaker:
    """A breaker whose half-open trial another job is running right now."""
    breaker = _trip(name, cooldown_secs=10)
    clock.advance(11)
    assert breaker.acquire() == "trial"
    clock.advance(-11)
    return breaker


def _wait(names=PROVIDERS) -> float | None:
    return transcribe_providers.chain_wait_seconds(names, trial_wait_secs=TRIAL_WAIT_S)


# ---------- breaker helpers (no DB) -------------------------------------------


def test_skip_wait_counts_down_and_does_not_half_open(clock):
    breaker = _trip("vast")
    assert breaker.skip_wait() == pytest.approx(COOLDOWN_S)
    clock.advance(200)
    assert breaker.skip_wait() == pytest.approx(COOLDOWN_S - 200)
    clock.advance(COOLDOWN_S)
    assert breaker.skip_wait() is None
    # Read-only: the breaker only moves to half_open on the next acquire().
    assert breaker.state == "tripped"


def test_skip_wait_reports_held_trial_and_never_claims_it(clock):
    breaker = _trip("vast", cooldown_secs=10)
    clock.advance(11)
    assert breaker.skip_wait() is None
    assert breaker.acquire() == "trial"
    assert breaker.skip_wait() == 0.0
    breaker.release(mode="trial")
    assert breaker.skip_wait() is None
    assert breaker.acquire() == "trial"
    assert _closed("openai").skip_wait() is None


def test_chain_wait_all_tripped_returns_earliest_end(clock):
    _trip("vast", cooldown_secs=600)
    _trip("openai", cooldown_secs=120)
    assert _wait() == pytest.approx(120)


def test_chain_wait_held_trial_counts_as_short_backoff(clock):
    _trip("vast", cooldown_secs=600)
    _trial_held("openai", clock)
    assert _wait() == pytest.approx(TRIAL_WAIT_S)
    # A cooldown ending before the backoff still wins.
    _trip("vast", cooldown_secs=20)
    assert _wait() == pytest.approx(20)


@pytest.mark.parametrize("other_state", ["closed", "trial_free", "never_created", "cooldown_over"])
def test_chain_wait_none_when_any_provider_can_serve(clock, other_state):
    _trip("vast")
    if other_state == "closed":
        _closed("openai")
    elif other_state == "trial_free":
        breaker = _trip("openai", cooldown_secs=10)
        clock.advance(11)
        assert breaker.acquire() == "trial"
        breaker.release(mode="trial")
        assert breaker.state == "half_open"
    elif other_state == "cooldown_over":
        _trip("openai", cooldown_secs=10)
        clock.advance(11)
    assert _wait() is None


def test_chain_wait_none_for_empty_chain():
    assert _wait([]) is None


def test_chain_skipped_entirely_only_when_no_provider_was_called():
    skipped = [("vast", "skipped_tripped"), ("openai", "skipped_tripped")]
    assert transcribe_providers.chain_skipped_entirely(
        TranscribeChainError(reason="chain_exhausted", attempts=skipped)
    )
    assert not transcribe_providers.chain_skipped_entirely(
        TranscribeChainError(reason="chain_exhausted", attempts=[skipped[0], ("openai", "unavailable: 503")])
    )
    assert not transcribe_providers.chain_skipped_entirely(
        TranscribeChainError(reason="chain_exhausted", attempts=[skipped[0], ("openai", "budget_skip: cap")])
    )
    assert not transcribe_providers.chain_skipped_entirely(TranscribeChainError(reason="no_providers"))


def _recovery(deadline_in: float | None = MAX_WAIT_S) -> Job:
    deadline = None if deadline_in is None else dt.datetime.now(dt.UTC) + dt.timedelta(seconds=deadline_in)
    return Job(url="https://youtu.be/x", video_id="x", status=JobStatus.downloading, defer_deadline=deadline)


def test_defer_until_only_for_recoveries_within_deadline(clock, chain):
    _trip("vast", cooldown_secs=600)
    _trip("openai", cooldown_secs=300)
    before = dt.datetime.now(dt.UTC)
    run_at = worker_loop._recovery_defer_until(_recovery())
    assert run_at is not None
    assert before + dt.timedelta(seconds=299) <= run_at <= dt.datetime.now(dt.UTC) + dt.timedelta(seconds=301)
    # Plain jobs (no deadline) are never deferred: they fail as before.
    assert worker_loop._recovery_defer_until(_recovery(None)) is None
    # Cap: a deadline already passed, or one before the next possible run.
    assert worker_loop._recovery_defer_until(_recovery(-1)) is None
    assert worker_loop._recovery_defer_until(_recovery(200)) is None


def test_defer_until_requeues_at_once_when_trial_ended_after_skip(clock, chain):
    _closed("vast")
    _closed("openai")
    assert worker_loop._recovery_defer_until(_recovery()) is None
    run_at = worker_loop._recovery_defer_until(_recovery(), chain_skipped=True)
    assert run_at is not None
    assert run_at <= dt.datetime.now(dt.UTC)


# ---------- admin retry route + worker claim (Postgres) -----------------------


@pytest.fixture()
def client(db_session):
    app.dependency_overrides[routes_module.get_session] = lambda: db_session
    with TestClient(app) as tc:
        yield tc
    app.dependency_overrides.pop(routes_module.get_session, None)


def _seed_chain_exhausted(session, video_id: str) -> Job:
    job = Job(
        url=f"https://youtu.be/{video_id}", video_id=video_id, status=JobStatus.failed,
        error="chain_exhausted: all providers skipped (tripped)",
    )
    session.add(job)
    session.commit()
    return job


def test_retry_all_tripped_is_delayed_until_cooldown_end(client, db_session, clock, chain):
    _trip("vast", cooldown_secs=600)
    _trip("openai", cooldown_secs=300)
    old = _seed_chain_exhausted(db_session, "retrytrip01")

    before = dt.datetime.now(dt.UTC)
    resp = client.post(f"/admin/jobs/{old.id}/retry")
    after = dt.datetime.now(dt.UTC)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "queued"
    assert body["not_before"] is not None

    new = db_session.get(Job, body["job_id"])
    assert new.status == JobStatus.queued
    assert new.not_before is not None
    # Earliest cooldown end (openai, 300 s), not the longest one.
    assert before + dt.timedelta(seconds=299) <= new.not_before <= after + dt.timedelta(seconds=301)
    assert dt.datetime.fromisoformat(body["not_before"]) == new.not_before

    db_session.refresh(old)
    assert old.error.endswith(f"recovered as job {new.id}")


@pytest.mark.parametrize("other_state", ["closed", "trial_free"])
def test_retry_partially_tripped_queues_immediately(client, db_session, clock, chain, other_state):
    _trip("vast")
    if other_state == "closed":
        _closed("openai")
    else:
        _trip("openai", cooldown_secs=10)
        clock.advance(11)
    old = _seed_chain_exhausted(db_session, f"retrypart{other_state[:2]}")

    resp = client.post(f"/admin/jobs/{old.id}/retry")
    assert resp.status_code == 201, resp.text
    assert resp.json().get("not_before") is None
    new = db_session.get(Job, resp.json()["job_id"])
    assert new.not_before is None
    # Every recovery can still be deferred by the worker, up to the cap.
    assert new.defer_deadline is not None


def test_retry_while_trial_held_is_delayed_by_trial_backoff(client, db_session, clock, chain):
    _trip("vast")
    _trial_held("openai", clock)
    old = _seed_chain_exhausted(db_session, "retrytrial1")

    before = dt.datetime.now(dt.UTC)
    resp = client.post(f"/admin/jobs/{old.id}/retry")
    assert resp.status_code == 201, resp.text
    new = db_session.get(Job, resp.json()["job_id"])
    assert new.not_before is not None
    assert before + dt.timedelta(seconds=TRIAL_WAIT_S - 1) <= new.not_before
    assert new.not_before <= dt.datetime.now(dt.UTC) + dt.timedelta(seconds=TRIAL_WAIT_S + 1)


def _seed_partial(session, job: Job) -> Transcript:
    transcript = Transcript(
        job_id=job.id, video_id=job.video_id, title="partial", transcript_md="text", summary_md=None,
    )
    session.add(transcript)
    session.commit()
    return transcript


def test_retry_with_reusable_partial_transcript_is_not_delayed(client, db_session, clock, chain):
    """Summary-only recovery (#478 review): the worker resumes the partial
    without calling ASR, so a tripped transcription chain must not delay it."""
    _trip("vast")
    _trip("openai")
    old = _seed_chain_exhausted(db_session, "retrypartial1")
    old.error = "SummarizeError: Summary generation failed."
    db_session.commit()
    _seed_partial(db_session, old)

    resp = client.post(f"/admin/jobs/{old.id}/retry")
    assert resp.status_code == 201, resp.text
    assert resp.json().get("not_before") is None
    assert db_session.get(Job, resp.json()["job_id"]).not_before is None


def test_second_retry_while_delayed_recovery_pending_is_409(client, db_session, clock, chain):
    _trip("vast")
    _trip("openai")
    old = _seed_chain_exhausted(db_session, "retrytrip02")

    first = client.post(f"/admin/jobs/{old.id}/retry")
    assert first.status_code == 201, first.text
    pending_id = first.json()["job_id"]
    db_session.refresh(old)
    marker_after_first = old.error

    second = client.post(f"/admin/jobs/{old.id}/retry")
    assert second.status_code == 409
    detail = second.json()["detail"]
    assert str(pending_id) in detail
    assert "pending until" in detail

    db_session.refresh(old)
    assert old.error == marker_after_first
    assert old.error.count("recovered as job") == 1


def test_recent_failures_exposes_chain_cooldown(client, db_session, clock, chain):
    job = _seed_chain_exhausted(db_session, "retrytrip03")

    rows = client.get("/api/jobs/recent-failures").json()["jobs"]
    assert rows and all(r.get("retry_not_before") is None for r in rows)

    _trip("vast", cooldown_secs=600)
    _trip("openai", cooldown_secs=90)
    rows = {r["id"]: r for r in client.get("/api/jobs/recent-failures").json()["jobs"]}
    assert rows[job.id]["retry_after_seconds"] == 90
    assert rows[job.id]["retry_not_before"] is not None


def test_recent_failures_does_not_delay_summary_only_retry(client, db_session, clock, chain):
    needs_asr = _seed_chain_exhausted(db_session, "retrytrip04")
    summary_only = _seed_chain_exhausted(db_session, "retrytrip05")
    _seed_partial(db_session, summary_only)
    _trip("vast", cooldown_secs=600)
    _trip("openai", cooldown_secs=90)

    rows = {r["id"]: r for r in client.get("/api/jobs/recent-failures?limit=50").json()["jobs"]}
    assert rows[needs_asr.id]["retry_after_seconds"] == 90
    assert rows[needs_asr.id]["retry_not_before"] is not None
    assert rows[summary_only.id].get("retry_after_seconds") is None
    assert rows[summary_only.id].get("retry_not_before") is None


def test_worker_claim_skips_jobs_until_not_before(db_session):
    db_session.execute(delete(Job))
    db_session.commit()
    now = dt.datetime.now(dt.UTC)
    delayed = Job(
        url="https://youtu.be/claimdelay1", video_id="claimdelay1",
        status=JobStatus.queued, not_before=now + dt.timedelta(minutes=10),
    )
    db_session.add(delayed)
    db_session.commit()
    try:
        assert _claim_next_job(db_session) is None
        db_session.refresh(delayed)
        assert delayed.status == JobStatus.queued

        ready = Job(url="https://youtu.be/claimready1", video_id="claimready1", status=JobStatus.queued)
        db_session.add(ready)
        db_session.commit()
        claimed = _claim_next_job(db_session)
        assert claimed is not None and claimed.id == ready.id

        delayed.not_before = now - dt.timedelta(seconds=1)
        db_session.commit()
        claimed = _claim_next_job(db_session)
        assert claimed is not None and claimed.id == delayed.id
        assert claimed.status == JobStatus.downloading
    finally:
        db_session.execute(delete(Job).where(Job.video_id.in_(["claimdelay1", "claimready1"])))
        db_session.commit()


# ---------- worker: recovery re-deferral (Postgres) ----------------------------


class _NeverCalled:
    def __init__(self, name: str) -> None:
        self.name = name

    def transcribe(self, request):  # pragma: no cover - failing here is the bug
        raise AssertionError(f"provider {self.name} must not be called")


@pytest.fixture()
def worker_seams(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """Stub download/ffmpeg/webhook/alerts; record what the worker did."""
    seen: dict[str, list] = {"downloads": [], "webhooks": [], "terminal": []}
    audio = tmp_path / "audio.m4a"
    audio.write_text("audio", encoding="utf-8")
    wav = tmp_path / "input-16k.wav"
    wav.write_bytes(b"RIFF")
    hooks: dict[str, object] = {"on_download": None}

    def download(url, *_a, **_k):
        seen["downloads"].append(url)
        if hooks["on_download"] is not None:
            hooks["on_download"]()
        video_id = url.rsplit("/", 1)[-1]
        return DownloadResult(audio_path=audio, title="t", video_id=video_id, duration_seconds=60)

    monkeypatch.setattr(worker_loop.downloader, "download_audio", download)
    monkeypatch.setattr(worker_loop.ffmpeg, "to_wav_16k_mono", lambda *_a, **_k: wav)
    monkeypatch.setattr(
        worker_loop.transcribe_providers, "build_provider_chain",
        lambda **_k: [_NeverCalled(name) for name in PROVIDERS],
    )
    monkeypatch.setattr(worker_loop, "_deliver_webhook", lambda _s, job: seen["webhooks"].append(job.id))
    monkeypatch.setattr(
        worker_loop.alerts, "observe_job_terminal",
        lambda job_id, *, failed, error: seen["terminal"].append((job_id, failed)),
    )
    seen["hooks"] = [hooks]
    return seen


def _queued_recovery(session, video_id: str, *, deadline_in: float | None = MAX_WAIT_S) -> Job:
    session.execute(delete(Job).where(Job.video_id == video_id))
    now = dt.datetime.now(dt.UTC)
    job = Job(
        url=f"https://youtu.be/{video_id}", video_id=video_id, status=JobStatus.downloading,
        # The route's original delay already passed: this is the claim.
        not_before=now - dt.timedelta(seconds=1),
        defer_deadline=None if deadline_in is None else now + dt.timedelta(seconds=deadline_in),
    )
    session.add(job)
    session.commit()
    return job


def test_claimed_recovery_redefers_when_cooldown_was_extended(db_session, clock, chain, worker_seams):
    """Stale snapshot (#478 review, HIGH 1): a late failure of a call that got
    `allow` before the trip restarted the cooldown after the retry stored its
    `not_before`. The claimed recovery goes back to the queue until the new
    cooldown end instead of failing with chain_exhausted."""
    _trip("vast", cooldown_secs=COOLDOWN_S)
    _trip("openai", cooldown_secs=COOLDOWN_S)
    job = _queued_recovery(db_session, "redefer01")

    before = dt.datetime.now(dt.UTC)
    worker_loop.process_job(db_session, job)
    db_session.refresh(job)

    assert job.status == JobStatus.queued
    assert job.error is None
    assert before + dt.timedelta(seconds=COOLDOWN_S - 1) <= job.not_before
    assert job.not_before <= dt.datetime.now(dt.UTC) + dt.timedelta(seconds=COOLDOWN_S + 1)
    # Deferred before downloading; no failure webhook, no failure-streak input.
    assert worker_seams["downloads"] == []
    assert worker_seams["webhooks"] == []
    assert worker_seams["terminal"] == []


def test_recovery_losing_half_open_trial_race_is_requeued(db_session, clock, chain, worker_seams):
    """Half-open stampede (#478 review, HIGH 2): recoveries released at the
    same cooldown end all pass the pre-check; one takes the trial and the
    rest see every provider skipped. Those are requeued for the trial
    backoff, not failed."""
    _trip("vast", cooldown_secs=10)
    _trip("openai", cooldown_secs=10)
    clock.advance(11)  # cooldowns over: the pre-check lets the job through

    def sibling_takes_trials():
        for name in PROVIDERS:
            assert transcribe_providers._breakers[name].acquire() == "trial"

    worker_seams["hooks"][0]["on_download"] = sibling_takes_trials
    job = _queued_recovery(db_session, "redefer02")

    before = dt.datetime.now(dt.UTC)
    worker_loop.process_job(db_session, job)
    db_session.refresh(job)

    assert worker_seams["downloads"] == [job.url]
    assert job.status == JobStatus.queued
    assert job.error is None
    assert before + dt.timedelta(seconds=TRIAL_WAIT_S - 1) <= job.not_before
    assert job.not_before <= dt.datetime.now(dt.UTC) + dt.timedelta(seconds=TRIAL_WAIT_S + 1)
    assert worker_seams["webhooks"] == []
    assert worker_seams["terminal"] == []


@pytest.mark.parametrize("deadline_in", [None, -1, 30])
def test_chain_skip_fails_as_before_without_or_past_deferral_cap(
    db_session, clock, chain, worker_seams, deadline_in,
):
    """Non-recovery jobs, and recoveries whose cap is spent (or would be by
    the next run), still fail with chain_exhausted, webhook and alert input."""
    _trip("vast", cooldown_secs=COOLDOWN_S)
    _trip("openai", cooldown_secs=COOLDOWN_S)
    job = _queued_recovery(db_session, f"redefer03{deadline_in}".replace("-", "m"), deadline_in=deadline_in)

    worker_loop.process_job(db_session, job)
    db_session.refresh(job)

    assert job.status == JobStatus.failed
    assert "chain_exhausted: all providers skipped (tripped)" in job.error
    assert worker_seams["webhooks"] == [job.id]
    assert worker_seams["terminal"] == [(job.id, True)]


def test_redeferred_recovery_is_claimed_again_after_not_before(db_session, clock, chain, worker_seams):
    db_session.execute(delete(Job))
    db_session.commit()
    _trip("vast", cooldown_secs=COOLDOWN_S)
    _trip("openai", cooldown_secs=COOLDOWN_S)
    job = _queued_recovery(db_session, "redefer04")
    worker_loop.process_job(db_session, job)
    db_session.refresh(job)
    assert job.status == JobStatus.queued
    assert _claim_next_job(db_session) is None

    job.not_before = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
    db_session.commit()
    claimed = _claim_next_job(db_session)
    assert claimed is not None and claimed.id == job.id


# ---------- review follow-ups: deadline cap and settings validation -----------


def test_retry_delay_is_capped_at_defer_deadline(client, db_session, clock, chain):
    # Cooldown (7200 s) longer than the max wait (3600 s): not_before must not
    # outlive defer_deadline, or the worker could never take the terminal path.
    _trip("vast", cooldown_secs=7200)
    _trip("openai", cooldown_secs=7200)
    old = _seed_chain_exhausted(db_session, "retrycap01")

    resp = client.post(f"/admin/jobs/{old.id}/retry")
    assert resp.status_code == 201, resp.text
    new = db_session.get(Job, resp.json()["job_id"])
    assert new.not_before is not None
    assert new.defer_deadline is not None
    assert new.not_before <= new.defer_deadline


@pytest.mark.parametrize("value", [0, -5])
def test_trial_wait_must_be_positive(value):
    from pydantic import ValidationError

    from scribe.config import Settings

    with pytest.raises(ValidationError):
        Settings(transcribe_recovery_trial_wait_secs=value)


def test_max_wait_must_not_be_negative():
    from pydantic import ValidationError

    from scribe.config import Settings

    with pytest.raises(ValidationError):
        Settings(transcribe_recovery_max_wait_secs=-1)
    assert Settings(transcribe_recovery_max_wait_secs=0).transcribe_recovery_max_wait_secs == 0
