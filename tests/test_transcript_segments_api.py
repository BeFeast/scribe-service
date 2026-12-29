"""GET /transcripts/{id}/segments.json — legacy shape and ?include=words."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from scribe.api import routes as routes_module
from scribe.db.models import Job, JobStatus, Transcript
from scribe.main import app
from scribe.pipeline.segments import words_match_segment_text


@pytest.fixture()
def client(db_session):
    app.dependency_overrides[routes_module.get_session] = lambda: db_session
    with TestClient(app) as tc:
        yield tc
    app.dependency_overrides.pop(routes_module.get_session, None)


def _seed_timed_transcript(session, *, with_words: bool = True):
    segments = [
        {
            "start": 0.0,
            "end": 1.0,
            "text": "Hello, world.",
            "speaker": "speaker_0",
        }
    ]
    if with_words:
        segments[0]["words"] = [
            {"start": 0.0, "end": 0.4, "text": "Hello,", "type": "word"},
            {"start": 0.5, "end": 1.0, "text": "world.", "type": "word"},
        ]
    job = Job(url="https://youtu.be/segtest", video_id="segtest1", status=JobStatus.done)
    session.add(job)
    session.flush()
    transcript = Transcript(
        job_id=job.id,
        video_id="segtest1",
        title="seg test",
        transcript_md="## Transcript\n\n[00:00:00] Hello, world.",
        summary_md="s",
        tags=["t"],
        transcribe_provider="elevenlabs",
        transcript_segments=segments,
    )
    session.add(transcript)
    session.commit()
    return transcript


def test_segments_json_legacy_omits_words(client, db_session) -> None:
    transcript = _seed_timed_transcript(db_session)
    resp = client.get(f"/transcripts/{transcript.id}/segments.json")
    assert resp.status_code == 200
    body = resp.json()
    assert body["transcript_id"] == transcript.id
    seg = body["segments"][0]
    assert seg["text"] == "Hello, world."
    assert "words" not in seg


def test_segments_json_include_words(client, db_session) -> None:
    transcript = _seed_timed_transcript(db_session)
    resp = client.get(f"/transcripts/{transcript.id}/segments.json", params={"include": "words"})
    assert resp.status_code == 200
    seg = resp.json()["segments"][0]
    assert seg["words"] == [
        {"start": 0.0, "end": 0.4, "text": "Hello,", "type": "word"},
        {"start": 0.5, "end": 1.0, "text": "world.", "type": "word"},
    ]
    assert words_match_segment_text(seg["words"], seg["text"])


def test_segments_json_preserves_null_fields(client, db_session) -> None:
    transcript = _seed_timed_transcript(db_session)
    transcript.transcribe_provider = None
    transcript.transcript_segments = [
        {
            "start": 0.0,
            "end": 1.0,
            "text": "Hello.",
            "words": [
                {"start": None, "end": None, "text": "Hello.", "type": "word"},
            ],
        },
    ]
    db_session.commit()
    path = f"/transcripts/{transcript.id}/segments.json"
    expected = {
        "transcript_id": transcript.id,
        "transcribe_provider": None,
        "speaker_count": 0,
        "segments": [{"start": 0.0, "end": 1.0, "text": "Hello.", "speaker": None}],
    }
    assert client.get(path).json() == expected
    assert client.get(path, params={"include": "speakers"}).json() == expected
    expected["segments"][0]["words"] = transcript.transcript_segments[0]["words"]
    assert client.get(path, params={"include": "words"}).json() == expected


def test_segments_json_include_words_on_legacy_row(client, db_session) -> None:
    transcript = _seed_timed_transcript(db_session, with_words=False)
    response = client.get(
        f"/transcripts/{transcript.id}/segments.json", params={"include": "words"}
    )
    assert response.status_code == 200
    assert "words" not in response.json()["segments"][0]


def test_segments_json_404_without_timings(client, db_session) -> None:
    job = Job(url="https://youtu.be/legacy", video_id="legacy1", status=JobStatus.done)
    db_session.add(job)
    db_session.flush()
    transcript = Transcript(
        job_id=job.id,
        video_id="legacy1",
        title="legacy",
        transcript_md="plain",
        summary_md="s",
        tags=["t"],
        transcript_segments=None,
    )
    db_session.add(transcript)
    db_session.commit()
    resp = client.get(f"/transcripts/{transcript.id}/segments.json")
    assert resp.status_code == 404
