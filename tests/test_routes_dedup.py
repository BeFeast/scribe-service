"""DB-coupled tests for POST /jobs dedup + GET /jobs/<id>.

These require SCRIBE_TEST_DATABASE_URL to point at a real Postgres (scribe
uses ARRAY[Text] which SQLite cannot represent). Skipped by default; CI
provides a postgres service container."""
from __future__ import annotations

import base64
import json
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from scribe.api import routes as routes_module
from scribe.config import settings
from scribe.db.models import Job, JobStatus, Transcript
from scribe.main import app
from scribe.pipeline import summarizer as summarizer_module


@pytest.fixture()
def client(db_session):
    """TestClient that uses our test session for every request via dependency
    override. The session is rolled back per-test (`db_session` fixture)."""
    app.dependency_overrides[routes_module.get_session] = lambda: db_session
    with TestClient(app) as tc:
        yield tc
    app.dependency_overrides.pop(routes_module.get_session, None)


def _unsigned_jwt(claims: dict[str, object]) -> str:
    header = {"alg": "none", "typ": "JWT"}

    def _part(payload: dict[str, object]) -> str:
        raw = json.dumps(payload, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{_part(header)}.{_part(claims)}."


def _seed_done_transcript(
    session,
    *,
    video_id: str,
    title: str = "test",
    url: str | None = None,
    owner_subject: str | None = None,
    owner_email: str | None = None,
):
    job = Job(
        url=url or f"https://youtu.be/{video_id}",
        video_id=video_id,
        status=JobStatus.done,
        title=title,
        owner_subject=owner_subject,
        owner_email=owner_email,
    )
    session.add(job)
    session.flush()
    transcript = Transcript(
        job_id=job.id, video_id=video_id, title=title,
        transcript_md="hello", summary_md="world", tags=["tag1"],
        owner_subject=owner_subject,
        owner_email=owner_email,
    )
    session.add(transcript)
    session.commit()
    return job, transcript


def _seed_partial_transcript(session, *, video_id: str):
    """Whisper-done, summary still NULL — the new partial state from P0.1."""
    job = Job(url=f"https://youtu.be/{video_id}", video_id=video_id, status=JobStatus.failed,
              error="codex died")
    session.add(job)
    session.flush()
    transcript = Transcript(
        job_id=job.id, video_id=video_id, title="partial",
        transcript_md="hello", summary_md=None, tags=None,
    )
    session.add(transcript)
    session.commit()
    return job, transcript


def test_post_jobs_dedup_returns_done_transcript(client, db_session):
    _, transcript = _seed_done_transcript(db_session, video_id="jNQXAC9IVRw")
    resp = client.post("/jobs", json={"url": "https://youtu.be/jNQXAC9IVRw"})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["deduplicated"] is True
    assert body["status"] == "done"
    assert body["transcript"]["id"] == transcript.id


VALID_COOKIES_BLOB = (
    "# Netscape HTTP Cookie File\n"
    ".youtube.com\tTRUE\t/\tTRUE\t2147483647\tLOGIN_INFO\topaque-value\n"
)


def test_post_jobs_with_cookies_stashes_blob_in_jar(client, db_session, monkeypatch):
    """The validated cookie blob must land in the in-process cookie jar
    keyed by the new job_id and must NOT appear on the Job row or in the
    response body. The worker pops it on the download stage (#313)."""
    from scribe.api import cookie_jar
    from scribe.db.models import Owner, User

    monkeypatch.setattr(settings, "auth_test_mode", True)
    owner = Owner(display_name="owner@example.test")
    user = User(
        owner=owner,
        clerk_subject="user_with_cookies",
        primary_email="owner@example.test",
        display_name="owner@example.test",
        role="user",
    )
    db_session.add(user)
    db_session.commit()

    resp = client.post(
        "/jobs",
        json={
            "url": "https://youtu.be/cookiejob42",
            "youtube_cookies": VALID_COOKIES_BLOB,
        },
        headers={
            "X-Scribe-Test-Clerk-Sub": "user_with_cookies",
            "X-Scribe-Test-Email": "owner@example.test",
        },
    )
    assert resp.status_code == 201, resp.text
    job_id = resp.json()["job_id"]
    try:
        assert "LOGIN_INFO" not in resp.text
        assert "opaque-value" not in resp.text
        # The blob was stashed for the worker (popped exactly once).
        assert cookie_jar.take(job_id) == VALID_COOKIES_BLOB
        # No DB column carries the blob — Job has no youtube_cookies attr.
        job = db_session.get(Job, job_id)
        assert job is not None
        assert not hasattr(job, "youtube_cookies")
    finally:
        cookie_jar.discard(job_id)


def test_post_jobs_lan_cookies_rejected_when_flag_off(client, db_session, monkeypatch):
    """Default (#405 opt-in off): a real trusted-LAN request with cookies but
    no owner token still hits the strict #308 gate and 403s before the DB."""
    monkeypatch.setattr(settings, "lan_youtube_cookies_enabled", False)
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")

    resp = client.post(
        "/jobs",
        json={"url": "https://youtu.be/lanoff12345", "youtube_cookies": VALID_COOKIES_BLOB},
    )
    assert resp.status_code == 403, resp.text
    assert "owner" in resp.json()["detail"].lower()
    assert "LOGIN_INFO" not in resp.text


def test_post_jobs_lan_cookies_opt_in_stashes_and_attributes_to_default_owner(
    client, db_session, monkeypatch
):
    """#405 opt-in on: a real trusted-LAN request (no token, direct connection)
    with a valid blob is accepted, queued, attributed to the default owner, and
    the blob is stashed for the worker — never on the Job row or in the
    response."""
    from scribe.api import cookie_jar

    monkeypatch.setattr(settings, "lan_youtube_cookies_enabled", True)
    monkeypatch.setattr(settings, "default_owner_subject", "default-subject")
    monkeypatch.setattr(settings, "default_owner_email", "default@example.test")

    # No X-Forwarded-For: a direct trusted-LAN client (TestClient's peer is
    # trusted). A proxied caller must instead declare trusted_proxies — see
    # test_post_jobs_lan_cookies_via_undeclared_proxy_rejected.
    resp = client.post(
        "/jobs",
        json={"url": "https://youtu.be/lancookie12", "youtube_cookies": VALID_COOKIES_BLOB},
    )
    assert resp.status_code == 201, resp.text
    job_id = resp.json()["job_id"]
    try:
        assert "LOGIN_INFO" not in resp.text
        assert "opaque-value" not in resp.text
        assert cookie_jar.take(job_id) == VALID_COOKIES_BLOB
        job = db_session.get(Job, job_id)
        assert job is not None
        assert job.status == JobStatus.queued
        assert job.owner_subject == "default-subject"
        assert job.owner_email == "default@example.test"
        assert not hasattr(job, "youtube_cookies")
    finally:
        cookie_jar.discard(job_id)


def test_post_jobs_machine_bearer_cookies_rejected_even_with_flag_on(
    client, db_session, monkeypatch
):
    """A machine bearer is a shared infra credential, not an operator session:
    it 403s for cookie submits even with the #405 opt-in on, from the LAN."""
    monkeypatch.setattr(settings, "lan_youtube_cookies_enabled", True)
    monkeypatch.setattr(settings, "machine_bearer_token", "machine-token")
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")

    resp = client.post(
        "/jobs",
        json={"url": "https://youtu.be/lanmach1234", "youtube_cookies": VALID_COOKIES_BLOB},
        headers={"Authorization": "Bearer machine-token"},
    )
    assert resp.status_code == 403, resp.text
    assert "owner" in resp.json()["detail"].lower()
    assert "LOGIN_INFO" not in resp.text


def test_post_jobs_lan_cookies_rejected_without_default_owner(client, db_session, monkeypatch):
    """#405 opt-in on but no default owner configured: the exception has no
    identity to attribute the job to, so a trusted-LAN cookie submit 403s
    before any Job row or jar entry is created."""
    from scribe.api import cookie_jar

    monkeypatch.setattr(settings, "lan_youtube_cookies_enabled", True)
    monkeypatch.setattr(settings, "default_owner_subject", "")
    monkeypatch.setattr(settings, "default_owner_email", "")

    before = db_session.scalar(select(func.count()).select_from(Job))
    resp = client.post(
        "/jobs",
        json={"url": "https://youtu.be/lannoowner1", "youtube_cookies": VALID_COOKIES_BLOB},
    )
    assert resp.status_code == 403, resp.text
    assert "owner" in resp.json()["detail"].lower()
    assert "LOGIN_INFO" not in resp.text
    assert db_session.scalar(select(func.count()).select_from(Job)) == before
    assert cookie_jar.take(resp.json().get("job_id")) is None


def test_post_jobs_lan_cookies_via_undeclared_proxy_rejected(client, db_session, monkeypatch):
    """Reverse-proxy laundering guard: with trusted_proxies unset, an
    X-Forwarded-For header from a trusted peer means an undeclared proxy may
    sit on that trusted address and forward external callers. The request is
    not trusted-LAN at all (a spoofed loopback entry does not help), so
    without a token it 401s before the DB and nothing reaches the jar."""
    from scribe.api import cookie_jar

    monkeypatch.setattr(settings, "lan_youtube_cookies_enabled", True)
    monkeypatch.setattr(settings, "default_owner_subject", "default-subject")
    monkeypatch.setattr(settings, "default_owner_email", "default@example.test")
    monkeypatch.setattr(settings, "trusted_proxies", "")

    before = db_session.scalar(select(func.count()).select_from(Job))
    resp = client.post(
        "/jobs",
        json={"url": "https://youtu.be/lanproxy123", "youtube_cookies": VALID_COOKIES_BLOB},
        headers={"X-Forwarded-For": "127.0.0.1"},
    )
    assert resp.status_code == 401, resp.text
    assert "LOGIN_INFO" not in resp.text
    assert db_session.scalar(select(func.count()).select_from(Job)) == before
    assert cookie_jar.take(resp.json().get("job_id")) is None


def test_post_jobs_without_cookies_leaves_jar_untouched(client, db_session):
    from scribe.api import cookie_jar

    resp = client.post("/jobs", json={"url": "https://youtu.be/nocookies1"})
    assert resp.status_code == 201, resp.text
    job_id = resp.json()["job_id"]
    assert cookie_jar.take(job_id) is None


def test_post_jobs_accepts_x_url_into_queue(client, db_session):
    resp = client.post("/jobs", json={"url": "https://x.com/i/status/2057105488165163198"})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["deduplicated"] is False
    assert body["status"] == "queued"
    assert body["video_id"].startswith("pending:")

    job = db_session.get(Job, body["job_id"])
    assert job is not None
    assert job.url == "https://x.com/i/status/2057105488165163198"
    assert job.video_id == body["video_id"]


def test_post_jobs_persists_default_toggles(client, db_session):
    """Omitting the #296 toggles persists the legacy defaults on the Job row:
    summarize on, notify on, no prompt override."""
    resp = client.post("/jobs", json={"url": "https://youtu.be/deftoggle01"})
    assert resp.status_code == 201, resp.text
    job = db_session.get(Job, resp.json()["job_id"])
    assert job.summarize is True
    assert job.notify is True
    assert job.summary_prompt is None


def test_post_jobs_persists_custom_toggles(client, db_session):
    """summarize/notify/summary_prompt from the request are persisted verbatim."""
    resp = client.post(
        "/jobs",
        json={
            "url": "https://youtu.be/custtoggle1",
            "summarize": False,
            "notify": False,
            "summary_prompt": "Just the TL;DR, three bullets max.",
        },
    )
    assert resp.status_code == 201, resp.text
    job = db_session.get(Job, resp.json()["job_id"])
    assert job.summarize is False
    assert job.notify is False
    assert job.summary_prompt == "Just the TL;DR, three bullets max."


def test_post_jobs_blank_summary_prompt_persists_as_null(client, db_session):
    """A whitespace-only prompt is normalized to NULL so the worker falls back
    to the active template instead of an empty override."""
    resp = client.post(
        "/jobs",
        json={"url": "https://youtu.be/blankprompt", "summary_prompt": "   "},
    )
    assert resp.status_code == 201, resp.text
    job = db_session.get(Job, resp.json()["job_id"])
    assert job.summary_prompt is None


def test_post_jobs_partial_retry_carries_toggles(client, db_session):
    """A partial-dedup resume Job must carry the new submission's toggles so a
    summarize=false re-submit does not force a summary on the resume path."""
    _seed_partial_transcript(db_session, video_id="partialtog1")
    resp = client.post(
        "/jobs",
        json={
            "url": "https://youtu.be/partialtog1",
            "summarize": False,
            "summary_prompt": "Custom resume prompt.",
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["deduplicated"] is True
    retry = db_session.get(Job, body["job_id"])
    assert retry.summarize is False
    assert retry.summary_prompt == "Custom resume prompt."


def test_post_jobs_dedup_partial_links_existing_and_enqueues_retry(client, db_session):
    """Re-submitting a video with a partial transcript (whisper done, summary
    failed) must dedup to the existing Transcript and enqueue a summary-only
    retry: no duplicate Transcript row, and the new Job is queued (the worker's
    resume path then skips download+whisper). Regression for #265: previously a
    partial transcript silently re-ran the full whisper transcription on Vast."""
    old_job, partial = _seed_partial_transcript(db_session, video_id="partial1234")
    transcripts_before = db_session.scalar(select(func.count()).select_from(Transcript))
    jobs_before = db_session.scalar(select(func.count()).select_from(Job))

    resp = client.post("/jobs", json={"url": "https://youtu.be/partial1234"})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["deduplicated"] is True
    assert body["status"] == "queued"
    assert body["transcript"]["id"] == partial.id
    # New retry Job is queued (the worker resume path will summarize-only) and
    # is distinct from the failed owning job — but no new Transcript row exists.
    assert body["job_id"] != old_job.id
    assert db_session.scalar(select(func.count()).select_from(Transcript)) == transcripts_before
    assert db_session.scalar(select(func.count()).select_from(Job)) == jobs_before + 1
    retry = db_session.get(Job, body["job_id"])
    assert retry is not None
    assert retry.status == JobStatus.queued
    assert retry.video_id == partial.video_id


def test_post_jobs_clerk_owner_is_stored(client, db_session):
    token = _unsigned_jwt({"sub": "user_clerk_123", "email": "clerk@example.test", "name": "Clerk User"})

    resp = client.post(
        "/jobs",
        json={"url": "https://youtu.be/clerkown123"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert resp.status_code == 201, resp.text
    job = db_session.get(Job, resp.json()["job_id"])
    assert job.owner_subject == "user_clerk_123"
    assert job.owner_email == "clerk@example.test"
    assert job.owner_display_name == "Clerk User"


def test_post_jobs_trusted_lan_uses_default_owner(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "default_owner_subject", "default-subject")
    monkeypatch.setattr(settings, "default_owner_email", "default@example.test")
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")

    resp = client.post(
        "/jobs",
        json={"url": "https://youtu.be/lanowner12"},
    )

    assert resp.status_code == 201, resp.text
    job = db_session.get(Job, resp.json()["job_id"])
    assert job.owner_subject == "default-subject"
    assert job.owner_email == "default@example.test"


def test_post_jobs_machine_bearer_uses_default_owner(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "default_owner_subject", "default-subject")
    monkeypatch.setattr(settings, "default_owner_email", "default@example.test")
    monkeypatch.setattr(settings, "machine_bearer_token", "machine-token")

    resp = client.post(
        "/jobs",
        json={"url": "https://youtu.be/machown123"},
        headers={"Authorization": "Bearer machine-token"},
    )

    assert resp.status_code == 201, resp.text
    job = db_session.get(Job, resp.json()["job_id"])
    assert job.owner_subject == "default-subject"
    assert job.owner_email == "default@example.test"


def test_post_jobs_dedup_scoped_to_current_owner(client, db_session):
    _seed_done_transcript(
        db_session,
        video_id="ownerdedup1",
        owner_subject="other-owner",
        owner_email="other@example.test",
    )
    token = _unsigned_jwt({"sub": "current-owner", "email": "current@example.test"})

    resp = client.post(
        "/jobs",
        json={"url": "https://youtu.be/ownerdedup1"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert resp.status_code == 201, resp.text
    assert resp.json()["deduplicated"] is False
    job = db_session.get(Job, resp.json()["job_id"])
    assert job.owner_subject == "current-owner"


def test_get_job_returns_transcript_by_video_id(client, db_session):
    """GET /jobs/<id> looks up the transcript by video_id (not job_id) so a
    resumed run that re-parented the transcript still surfaces it."""
    old_job, transcript = _seed_done_transcript(db_session, video_id="resumed1234")
    new_job = Job(
        url="https://youtu.be/resumed1234", video_id="resumed1234", status=JobStatus.done
    )
    db_session.add(new_job)
    db_session.commit()
    # transcript still points at old_job; the GET should still find it via video_id
    resp = client.get(f"/jobs/{new_job.id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["transcript"]["id"] == transcript.id


def test_get_job_uses_provider_aware_source_label_for_x(client, db_session):
    job, transcript = _seed_done_transcript(
        db_session,
        video_id="xstatus123",
        url="https://x.com/example/status/123",
    )

    resp = client.get(f"/jobs/{job.id}")

    assert resp.status_code == 200
    body = resp.json()
    assert body["source_label"] == "Twitter/X"
    assert body["source_url"] == "https://x.com/example/status/123"
    assert body["transcript"]["source_label"] == "Twitter/X"
    assert body["transcript"]["source_url"] == "https://x.com/example/status/123"
    assert body["transcript"]["id"] == transcript.id


def test_get_summary_md_409_on_partial(client, db_session):
    _, transcript = _seed_partial_transcript(db_session, video_id="partial2345")
    resp = client.get(f"/transcripts/{transcript.id}/summary.md")
    assert resp.status_code == 409
    assert "partial" in resp.text.lower()


def test_admin_retry_creates_new_job_and_links_failed(client, db_session):
    """Failed → terminal → retry queues a fresh Job carrying same url+source,
    and the original job's error is annotated with the new job id."""
    old_job, _ = _seed_partial_transcript(db_session, video_id="retryfail123")
    old_job.source = "telegram"
    db_session.commit()
    original_error = old_job.error

    resp = client.post(f"/admin/jobs/{old_job.id}/retry")
    assert resp.status_code == 201, resp.text
    body = resp.json()
    new_job_id = body["job_id"]
    assert new_job_id != old_job.id
    assert body["status"] == "queued"
    assert body["url"] == old_job.url
    assert body["video_id"] == old_job.video_id

    new_job = db_session.get(Job, new_job_id)
    assert new_job is not None
    assert new_job.source == "telegram"
    assert new_job.video_id == old_job.video_id

    db_session.refresh(old_job)
    assert old_job.error is not None
    assert f"recovered as job {new_job_id}" in old_job.error
    # original error message is preserved as a prefix
    assert old_job.error.startswith(original_error)


def test_admin_retry_keeps_the_raw_social_caption(client, db_session):
    """#487: a retried job keeps the preserved raw caption next to the bounded title."""
    old_job, _ = _seed_done_transcript(db_session, video_id="retrycaption1")
    old_job.title = "Bounded title"
    old_job.original_title = "9.9K views · 61 reactions | " + "Caption " * 200
    db_session.commit()

    resp = client.post(f"/admin/jobs/{old_job.id}/retry")
    assert resp.status_code == 201, resp.text
    new_job = db_session.get(Job, resp.json()["job_id"])
    assert new_job.title == "Bounded title"
    assert new_job.original_title == old_job.original_title


def test_admin_retry_creates_new_job_for_done(client, db_session):
    """Done jobs are terminal too — operator can force a fresh run even though
    POST /jobs would otherwise dedup against the existing transcript. The
    original `error` must stay NULL so clients reading `error != null` as a
    failure indicator don't mis-flag a clean terminal job."""
    old_job, _ = _seed_done_transcript(db_session, video_id="retrydone123")
    assert old_job.error is None

    resp = client.post(f"/admin/jobs/{old_job.id}/retry")
    assert resp.status_code == 201, resp.text
    new_job_id = resp.json()["job_id"]
    assert new_job_id != old_job.id

    db_session.refresh(old_job)
    assert old_job.status == JobStatus.done
    assert old_job.error is None


def test_admin_retry_rejects_active_for_same_video(client, db_session):
    """A second retry attempt while the first recovery is still queued/in-flight
    must 409 — otherwise operators can silently fork parallel pipelines and
    double the Vast spend on the same video."""
    old_job, _ = _seed_partial_transcript(db_session, video_id="retryactive1")

    first = client.post(f"/admin/jobs/{old_job.id}/retry")
    assert first.status_code == 201, first.text
    first_new_id = first.json()["job_id"]

    second = client.post(f"/admin/jobs/{old_job.id}/retry")
    assert second.status_code == 409
    detail = second.json()["detail"].lower()
    assert "active" in detail
    assert str(first_new_id) in detail


def test_admin_retry_rejects_non_terminal(client, db_session):
    """Queued/in-flight jobs must not be forked — return 409 and keep state."""
    active = Job(
        url="https://youtu.be/active123abc", video_id="active123abc",
        status=JobStatus.transcribing,
    )
    db_session.add(active)
    db_session.commit()

    resp = client.post(f"/admin/jobs/{active.id}/retry")
    assert resp.status_code == 409
    detail = resp.json()["detail"].lower()
    assert "transcribing" in detail
    assert "non-terminal" in detail

    db_session.refresh(active)
    assert active.status == JobStatus.transcribing
    assert active.error is None


def test_admin_retry_returns_404_for_missing_job(client):
    resp = client.post("/admin/jobs/999999/retry")
    assert resp.status_code == 404


def test_list_transcripts_hides_partials_by_default(client, db_session):
    _, done = _seed_done_transcript(db_session, video_id="doneabc1234", title="done")
    _, partial = _seed_partial_transcript(db_session, video_id="partbcd2345")
    default = client.get("/transcripts").json()
    ids_default = {row["id"] for row in default}
    assert done.id in ids_default
    assert partial.id not in ids_default

    with_partial = client.get("/transcripts", params={"include_partial": True}).json()
    ids_partial = {row["id"] for row in with_partial}
    assert done.id in ids_partial
    assert partial.id in ids_partial


# ---------------------------------------------------------------- resummarize
def _stub_summarizer(monkeypatch, *, summary_md: str = "regenerated summary",
                     tags: list[str] | None = None) -> None:
    """Replace `summarizer.summarize` so /resummarize never shells out to codex.
    The route imports `from scribe.pipeline import summarizer` and calls
    `summarizer.summarize`, so patching the module attribute is sufficient."""
    def _fake(_transcript_md, *, title, lock_timeout=None, **__):
        return summarizer_module.SummaryResult(summary_md=summary_md, tags=tags or [])
    monkeypatch.setattr(summarizer_module, "summarize", _fake)


@pytest.mark.parametrize("partial", [True, False])
def test_resummarize_replaces_long_caption_and_preserves_raw(client, db_session, monkeypatch, partial):
    raw = "Social caption " * 100
    job, transcript = _seed_done_transcript(db_session, video_id=f"title-resummary-{partial}", title=raw)
    if partial:
        transcript.summary_md = None
        job.status = JobStatus.failed
    db_session.commit()
    _stub_summarizer(monkeypatch, summary_md='---\nsource: "[[old]]"\n---\n## TL;DR\n## Память агентов')
    response = client.post(f"/transcripts/{transcript.id}/resummarize")
    assert response.status_code == 200, response.text
    db_session.expire_all()
    assert transcript.title == job.title == "Память агентов"
    assert transcript.original_title == job.original_title == raw
    assert 'source: "[[память-агентов]]"' in transcript.summary_md
    assert routes_module._full(transcript).original_title == raw
    # The stored original keeps the long-title decision available on future retries.
    _stub_summarizer(monkeypatch, summary_md="## Новый заголовок")
    assert client.post(f"/transcripts/{transcript.id}/resummarize").status_code == 200
    db_session.expire_all()
    assert transcript.title == job.title == "Новый заголовок"
    assert transcript.original_title == raw


def test_resummarize_html_redirects_with_flash_cookie(client, db_session, monkeypatch):
    """Web UI button path: a browser POST (Accept: text/html) gets a 303 to the
    detail page with a one-shot flash cookie. Backs PRD §4.9 acceptance:
    'redirect + flash message'."""
    _stub_summarizer(monkeypatch, summary_md="fresh summary", tags=["topic-a"])
    _, transcript = _seed_partial_transcript(db_session, video_id="resumhtmll12")
    csrf = "csrf-token"
    client.cookies.set(routes_module.CSRF_COOKIE, csrf)
    resp = client.post(
        f"/transcripts/{transcript.id}/resummarize",
        data={"csrf_token": csrf},
        headers={"Accept": "text/html"},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    assert resp.headers["location"] == f"/transcripts/{transcript.id}"
    flash = resp.cookies.get(routes_module.FLASH_COOKIE)
    assert flash is not None
    level, _, encoded = flash.partition("|")
    assert level == "success"
    assert "regenerated" in unquote(encoded).lower()

    db_session.refresh(transcript)
    assert transcript.summary_md == "fresh summary"
    assert transcript.tags == ["topic-a"]


def test_resummarize_html_rejects_missing_csrf(client, db_session, monkeypatch):
    _stub_summarizer(monkeypatch)
    _, transcript = _seed_partial_transcript(db_session, video_id="resumcsrf12")
    resp = client.post(
        f"/transcripts/{transcript.id}/resummarize",
        headers={"Accept": "text/html"},
        follow_redirects=False,
    )
    assert resp.status_code == 403


def test_resummarize_json_still_returns_brief(client, db_session, monkeypatch):
    """API clients (Accept: application/json) keep the existing TranscriptBrief
    behavior — the web flow's redirect must not break automation."""
    _stub_summarizer(monkeypatch, summary_md="api summary")
    _, transcript = _seed_partial_transcript(db_session, video_id="resumjsonl12")
    resp = client.post(
        f"/transcripts/{transcript.id}/resummarize",
        headers={"Accept": "application/json"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["id"] == transcript.id
    assert routes_module.FLASH_COOKIE not in resp.cookies


def test_transcript_detail_html_redirects_to_spa(client, db_session):
    _, transcript = _seed_done_transcript(db_session, video_id="detailbtn12")
    resp = client.get(
        f"/transcripts/{transcript.id}",
        headers={"Accept": "text/html"},
        follow_redirects=False,
    )
    assert resp.status_code == 307
    assert resp.headers["location"] == f"/#/transcript/{transcript.id}"


def test_transcript_detail_default_returns_json(client, db_session):
    _, transcript = _seed_done_transcript(db_session, video_id="flashlevel12")
    resp = client.get(f"/transcripts/{transcript.id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == transcript.id
    assert body["job_id"] == transcript.job_id
    assert body["summary_md"] == "world"
    # Issue #384: detail JSON carries only the excerpt, not the full body.
    assert "transcript_md" not in body
    assert body["transcript_excerpt"] == "hello"


def test_transcript_detail_json_uses_provider_aware_source_label_for_x(client, db_session):
    _, transcript = _seed_done_transcript(
        db_session,
        video_id="xdetail123",
        url="https://twitter.com/example/status/123",
    )

    resp = client.get(f"/transcripts/{transcript.id}")

    assert resp.status_code == 200
    body = resp.json()
    assert body["source_label"] == "Twitter/X"
    assert body["source_url"] == "https://twitter.com/example/status/123"


def test_transcript_detail_json_keeps_youtube_source_link(client, db_session):
    _, transcript = _seed_done_transcript(
        db_session,
        video_id="ytlinked12x",
        url="https://www.youtube.com/watch?v=ytlinked12x",
    )

    resp = client.get(f"/transcripts/{transcript.id}")

    assert resp.status_code == 200
    body = resp.json()
    assert body["source_label"] == "YouTube"
    assert body["source_url"] == "https://www.youtube.com/watch?v=ytlinked12x"


def test_resummarize_recovers_same_job_and_transcript(client, db_session, monkeypatch):
    old_job, transcript = _seed_partial_transcript(db_session, video_id="samejob484")
    job_count = db_session.scalar(select(func.count()).select_from(Job))
    transcript_count = db_session.scalar(select(func.count()).select_from(Transcript))
    _stub_summarizer(monkeypatch, summary_md="recovered summary")
    response = client.post(f"/transcripts/{transcript.id}/resummarize")
    assert response.status_code == 200, response.text
    db_session.refresh(old_job)
    db_session.refresh(transcript)
    assert transcript.job_id == old_job.id
    assert old_job.status == JobStatus.done
    assert old_job.error is None
    assert db_session.scalar(select(func.count()).select_from(Job)) == job_count
    assert db_session.scalar(select(func.count()).select_from(Transcript)) == transcript_count


def test_resummarize_rejects_active_worker_without_inference(client, db_session, monkeypatch):
    job, transcript = _seed_partial_transcript(db_session, video_id="activeworker484")
    job.status = JobStatus.summarizing
    db_session.commit()
    def unexpected(*args, **kwargs):
        pytest.fail("active worker must not trigger overlapping inference")
    monkeypatch.setattr(summarizer_module, "summarize", unexpected)
    assert client.post(f"/transcripts/{transcript.id}/resummarize").status_code == 409


def test_resummarize_error_does_not_reflect_custom_provider_text(client, db_session, monkeypatch):
    _, transcript = _seed_partial_transcript(db_session, video_id="safeerror484")
    def fail(*args, **kwargs):
        raise summarizer_module.SummarizeError("unknown-upstream-credential-484")
    monkeypatch.setattr(summarizer_module, "summarize", fail)
    response = client.post(f"/transcripts/{transcript.id}/resummarize")
    assert response.status_code == 502
    assert "unknown-upstream-credential" not in response.text
    assert "transcript is saved" in response.json()["detail"]


def test_resummarize_preserves_worker_promotion(client, db_session, engine, monkeypatch):
    from sqlalchemy.orm import Session
    job, transcript = _seed_partial_transcript(db_session, video_id="promotion484")
    job_id, transcript_id = job.id, transcript.id
    def concurrently_promote(*args, **kwargs):
        with Session(engine) as other:
            saved = other.get(Transcript, transcript_id)
            saved.summary_md = "completed by worker"
            owning = other.get(Job, job_id)
            owning.status = JobStatus.done
            owning.error = None
            other.commit()
        return summarizer_module.SummaryResult(summary_md="late API result", tags=[])
    monkeypatch.setattr(summarizer_module, "summarize", concurrently_promote)
    response = client.post(f"/transcripts/{transcript.id}/resummarize")
    assert response.status_code == 200, response.text
    db_session.refresh(transcript)
    assert transcript.summary_md == "completed by worker"


def test_resummarize_done_transcript_still_regenerates(client, db_session, monkeypatch):
    _, transcript = _seed_done_transcript(db_session, video_id="regenerate484")
    _stub_summarizer(monkeypatch, summary_md="intentional replacement")
    assert client.post(f"/transcripts/{transcript.id}/resummarize").status_code == 200
    db_session.refresh(transcript)
    assert transcript.summary_md == "intentional replacement"


def test_concurrent_resummarize_rejects_second_call(client, db_session, engine, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from sqlalchemy.orm import Session
    _, transcript = _seed_partial_transcript(db_session, video_id="concurrent484")
    transcript_id = transcript.id
    entered, release = threading.Event(), threading.Event()
    calls = []
    def independent_session():
        with Session(engine) as session:
            yield session
    app.dependency_overrides[routes_module.get_session] = independent_session
    def blocking(*args, **kwargs):
        calls.append(1)
        entered.set()
        assert release.wait(10)
        return summarizer_module.SummaryResult(summary_md="one summary", tags=[])
    monkeypatch.setattr(summarizer_module, "summarize", blocking)
    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(client.post, f"/transcripts/{transcript_id}/resummarize")
        try:
            assert entered.wait(5)
            second = client.post(f"/transcripts/{transcript_id}/resummarize")
            assert second.status_code == 409, second.text
        finally:
            release.set()
        assert first.result(timeout=10).status_code == 200
    assert calls == [1]


def test_failed_summary_body_is_safe_in_job_api_and_webhook(client, db_session, monkeypatch):
    import httpx

    from scribe.pipeline import summary_providers
    from scribe.worker import loop
    job, transcript = _seed_partial_transcript(db_session, video_id="webhooksafe484")
    job.callback_url = "http://example.test/hook"
    db_session.commit()
    credential = "unknown-upstream-credential-484"
    provider = summary_providers.OpenAICompatibleProvider(
        name="gateway", base_url="http://example.test/v1", api_key="test", model="test", timeout=1,
    )
    monkeypatch.setattr(summarizer_module, "build_provider_chain", lambda: [provider])
    monkeypatch.setattr(summary_providers.httpx, "post", lambda *args, **kwargs: httpx.Response(
        502, text=f"upstream error {credential}", request=httpx.Request("POST", "http://example.test/v1"),
    ))
    delivered = []
    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self):
            return b""
    def capture(request, **kwargs):
        delivered.append(json.loads(request.data))
        return Response()
    monkeypatch.setattr(loop.urllib.request, "urlopen", capture)
    loop.process_job(db_session, job)
    db_session.refresh(job)
    assert job.status == JobStatus.failed
    assert credential not in job.error
    assert "transcript is saved" in job.error
    assert len(delivered) == 1
    assert credential not in json.dumps(delivered)
    assert credential not in client.get(f"/jobs/{job.id}").text
    db_session.refresh(transcript)
    assert transcript.summary_md is None


def test_post_jobs_wakes_idle_workers(client, db_session):
    """#527: a newly queued job wakes the in-process workers instead of waiting out a poll."""
    from scribe.worker import wakeup

    wakeup.work_ready.clear()
    resp = client.post("/jobs", json={"url": "https://youtu.be/wakeworker1"})
    assert resp.status_code == 201, resp.text
    assert resp.json()["status"] == "queued"
    assert wakeup.work_ready.is_set()
    wakeup.work_ready.clear()
