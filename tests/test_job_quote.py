"""GET /jobs/quote: what Scribe has of a video, and the price of its length."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from scribe.api.routes import get_session
from scribe.config import Settings, settings
from scribe.db.models import Job, JobStatus, Transcript
from scribe.main import app
from scribe.pipeline.transcribe_providers import estimate_cost_usd

VIDEO_ID = "quote123456"
URL = f"https://youtu.be/{VIDEO_ID}"


@pytest.fixture()
def client(db_session, monkeypatch):
    monkeypatch.setattr(settings, "transcribe_providers", ["elevenlabs", "groq"])
    monkeypatch.setitem(app.dependency_overrides, get_session, lambda: db_session)
    with TestClient(app) as test_client:
        yield test_client
    db_session.execute(delete(Job).where(Job.video_id == VIDEO_ID))
    db_session.commit()


def _quote(client, **params):
    response = client.get("/jobs/quote", params={"url": URL, **params})
    assert response.status_code == 200, response.text
    return response.json()


def _job(session, status, **fields):
    job = Job(url=URL, video_id=VIDEO_ID, status=status, **fields)
    session.add(job)
    session.flush()
    return job


def test_quote_prices_an_unknown_video_and_creates_nothing(client, db_session):
    before = db_session.scalar(select(func.count()).select_from(Job))
    quote = _quote(client, duration_seconds=20453)
    assert quote["video_id"] == VIDEO_ID
    assert quote["known_job_id"] is None
    assert quote["provider"] == "elevenlabs"
    assert quote["estimated_usd"] == pytest.approx(1.14, abs=0.01)
    assert _quote(client)["estimated_usd"] is None
    assert db_session.scalar(select(func.count()).select_from(Job)) == before


def test_quote_names_running_work_and_then_its_transcript(client, db_session):
    _job(db_session, JobStatus.failed)
    db_session.commit()
    assert _quote(client)["known_job_id"] is None

    running = _job(db_session, JobStatus.transcribing)
    db_session.commit()
    quote = client.get("/jobs/quote", params={"url": f"https://www.youtube.com/watch?v={VIDEO_ID}&t=5"}).json()
    assert (quote["known_job_id"], quote["known_status"]) == (running.id, "transcribing")

    # Also without a summary: the speech is there and paid for.
    running.status = JobStatus.failed
    db_session.add(Transcript(job_id=running.id, video_id=VIDEO_ID, title="T", transcript_md="Speech"))
    db_session.commit()
    quote = _quote(client)
    assert (quote["known_job_id"], quote["known_status"]) == (running.id, "done")


def test_quote_leaves_acceptance_runs_out(client, db_session):
    _job(db_session, JobStatus.queued, acceptance_run_id="scribe-verify-1")
    db_session.commit()
    assert _quote(client)["known_job_id"] is None


@pytest.mark.parametrize(
    ("providers", "expected"),
    [
        (["elevenlabs"], ("elevenlabs", pytest.approx(0.2007, abs=0.001))),
        (["groq", "vast"], ("groq", pytest.approx(0.04))),
        (["vast", "groq"], ("vast", None)),
    ],
)
def test_the_first_provider_gives_the_price_of_an_hour(providers, expected):
    assert estimate_cost_usd(3600, Settings(transcribe_providers=providers)) == expected
