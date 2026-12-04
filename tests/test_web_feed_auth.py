"""Auth and owner scoping for the legacy /classic list and /feed.xml RSS feed.

Both used to answer anonymous external callers with every owner's latest
transcripts, and owner attribution trusted the ``sub`` of an unverified JWT.
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm
from starlette.requests import Request

from scribe.api import auth as auth_module
from scribe.api import routes as routes_module
from scribe.api.auth import Actor
from scribe.config import settings
from scribe.db.models import Job, JobStatus, Owner, Transcript, User
from scribe.main import app
from scribe.web import views

CLERK_ISSUER = "https://clerk.example.test"
EXTERNAL = ("203.0.113.10", 50000)
LEGACY_PATHS = ("/classic", "/feed.xml")


def _unsigned_jwt(claims: dict[str, object]) -> str:
    def _part(payload: dict[str, object]) -> str:
        raw = json.dumps(payload, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{_part({'alg': 'none', 'typ': 'JWT'})}.{_part(claims)}."


@pytest.fixture()
def clerk_key(monkeypatch):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    public_jwk.update({"kid": "local-test-key", "alg": "RS256", "use": "sig"})
    monkeypatch.setattr(settings, "auth_clerk_issuer", CLERK_ISSUER)
    monkeypatch.setattr(settings, "auth_clerk_jwks_url", "")
    monkeypatch.setattr(settings, "auth_clerk_jwks_json", json.dumps({"keys": [public_jwk]}))
    monkeypatch.setattr(settings, "auth_allowed_emails", "")
    monkeypatch.setattr(settings, "auth_clerk_authorized_parties", "")
    auth_module.clear_jwks_cache()
    yield private_key
    auth_module.clear_jwks_cache()


def _signed_jwt(private_key, *, sub: str, email: str) -> str:
    now = dt.datetime.now(dt.UTC)
    claims = {"iss": CLERK_ISSUER, "sub": sub, "email": email, "iat": now, "exp": now + dt.timedelta(minutes=5)}
    return jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "local-test-key"})


def _request(*, client: tuple[str, int], bearer: str | None = None) -> Request:
    headers = [(b"authorization", f"Bearer {bearer}".encode())] if bearer else []
    return Request({"type": "http", "method": "GET", "path": "/", "headers": headers, "client": client})


class _CapturingSession:
    """Fake session that records the SELECT so the owner filter can be checked
    without Postgres."""

    def __init__(self) -> None:
        self.statements: list = []

    def scalars(self, stmt):
        self.statements.append(stmt)

        class _Rows:
            def all(self):
                return []

        return _Rows()


def _params(stmt) -> set[object]:
    return set(stmt.compile().params.values())


# --------------------------------------------------------------- no database


@pytest.mark.parametrize("path", LEGACY_PATHS)
def test_anonymous_external_request_is_401(monkeypatch, path):
    monkeypatch.setattr(settings, "trusted_cidrs", "198.51.100.0/24")
    resp = TestClient(app, client=EXTERNAL).get(path)
    assert resp.status_code == 401


@pytest.mark.parametrize("path", LEGACY_PATHS)
def test_forged_unsigned_jwt_is_401_when_clerk_configured(monkeypatch, clerk_key, path):
    monkeypatch.setattr(settings, "trusted_cidrs", "198.51.100.0/24")
    token = _unsigned_jwt({"sub": "victim-owner", "iss": CLERK_ISSUER, "exp": 4102444800})
    resp = TestClient(app, client=EXTERNAL).get(path, headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401


@pytest.mark.parametrize("path", LEGACY_PATHS)
def test_forged_unsigned_jwt_is_401_when_clerk_not_configured(monkeypatch, path):
    monkeypatch.setattr(settings, "trusted_cidrs", "198.51.100.0/24")
    monkeypatch.setattr(settings, "auth_clerk_issuer", "")
    token = _unsigned_jwt({"sub": "victim-owner"})
    resp = TestClient(app, client=EXTERNAL).get(path, headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401


def test_current_owner_ignores_forged_jwt_subject(monkeypatch, clerk_key):
    monkeypatch.setattr(settings, "trusted_cidrs", "198.51.100.0/24")
    monkeypatch.setattr(settings, "default_owner_subject", "default-owner")
    forged = _unsigned_jwt({"sub": "victim-owner", "iss": CLERK_ISSUER, "exp": 4102444800})

    assert auth_module.current_owner(_request(client=EXTERNAL, bearer=forged)) is None
    lan_owner = auth_module.current_owner(_request(client=("198.51.100.5", 1), bearer=forged))
    assert lan_owner is not None and lan_owner.subject == "default-owner"


def test_current_owner_accepts_verified_jwt_subject(monkeypatch, clerk_key):
    monkeypatch.setattr(settings, "trusted_cidrs", "198.51.100.0/24")
    token = _signed_jwt(clerk_key, sub="owner-a", email="a@example.test")
    owner = auth_module.current_owner(_request(client=EXTERNAL, bearer=token))
    assert owner is not None and owner.subject == "owner-a"


def test_current_owner_ignores_unverified_jwt_outside_lan_without_clerk(monkeypatch):
    monkeypatch.setattr(settings, "trusted_cidrs", "198.51.100.0/24")
    monkeypatch.setattr(settings, "auth_clerk_issuer", "")
    forged = _unsigned_jwt({"sub": "victim-owner"})
    assert auth_module.current_owner(_request(client=EXTERNAL, bearer=forged)) is None


@pytest.mark.parametrize("path", LEGACY_PATHS)
def test_trusted_lan_keeps_default_owner_scope(monkeypatch, path):
    monkeypatch.setattr(settings, "default_owner_subject", "default-owner")
    session = _CapturingSession()
    app.dependency_overrides[views.get_session] = lambda: session
    try:
        resp = TestClient(app).get(path)
    finally:
        app.dependency_overrides.pop(views.get_session, None)
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "private, no-store"
    assert "default-owner" in _params(session.statements[-1])


@pytest.mark.parametrize("path", LEGACY_PATHS)
def test_trusted_lan_without_default_owner_is_unfiltered(monkeypatch, path):
    monkeypatch.setattr(settings, "default_owner_subject", "")
    monkeypatch.setattr(settings, "default_owner_email", "")
    session = _CapturingSession()
    app.dependency_overrides[views.get_session] = lambda: session
    try:
        resp = TestClient(app).get(path)
    finally:
        app.dependency_overrides.pop(views.get_session, None)
    assert resp.status_code == 200
    assert "owner_subject =" not in str(session.statements[-1])


def test_scope_to_actor_limits_admin_user_to_own_rows():
    from sqlalchemy import select

    actor = Actor(kind="clerk", role="admin", subject="owner-a", user_id=1, owner_id=11)
    params = _params(views._scope_to_actor(select(Transcript), actor))
    assert params == {11, "owner-a"}


def test_scope_to_actor_rejects_actor_without_owner():
    from fastapi import HTTPException
    from sqlalchemy import select

    with pytest.raises(HTTPException) as exc:
        views._scope_to_actor(select(Transcript), Actor(kind="clerk", role="user"))
    assert exc.value.status_code == 403


# ------------------------------------------------------------------ database


def _seed_user(session, *, email: str, subject: str) -> User:
    user = User(owner=Owner(display_name=email), clerk_subject=subject, primary_email=email, role="user")
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


def _seed_transcript(session, *, video_id: str, title: str, owner_id: int | None, owner_subject: str | None) -> None:
    job = Job(
        url=f"https://youtu.be/{video_id}",
        video_id=video_id,
        status=JobStatus.done,
        owner_id=owner_id,
        owner_subject=owner_subject,
    )
    session.add(job)
    session.flush()
    session.add(
        Transcript(
            job_id=job.id,
            video_id=video_id,
            title=title,
            transcript_md="transcript",
            summary_md="summary body",
            owner_id=owner_id,
            owner_subject=owner_subject,
        )
    )
    session.commit()


@pytest.fixture()
def two_owners(db_session):
    """Two users with one transcript each. Subjects/emails are unique per test
    so rows left by other tests never collide."""
    tag = uuid.uuid4().hex[:8]
    a = {"sub": f"owner-a-{tag}", "email": f"a-{tag}@example.test", "title": f"Alpha Secret {tag}"}
    b = {"sub": f"owner-b-{tag}", "email": f"b-{tag}@example.test", "title": f"Bravo Secret {tag}"}
    for who, vid in ((a, f"fa{tag}"), (b, f"fb{tag}")):
        user = _seed_user(db_session, email=who["email"], subject=who["sub"])
        _seed_transcript(db_session, video_id=vid, title=who["title"], owner_id=user.owner_id,
                         owner_subject=who["sub"])
    app.dependency_overrides[routes_module.get_session] = lambda: db_session
    yield a, b
    app.dependency_overrides.pop(routes_module.get_session, None)


@pytest.mark.parametrize("path", LEGACY_PATHS)
def test_owner_a_cannot_see_owner_b(monkeypatch, two_owners, path):
    a, b = two_owners
    monkeypatch.setattr(settings, "trusted_cidrs", "198.51.100.0/24")
    monkeypatch.setattr(settings, "auth_test_mode", True)
    resp = TestClient(app, client=EXTERNAL).get(
        path,
        headers={"X-Scribe-Test-Clerk-Sub": a["sub"], "X-Scribe-Test-Email": a["email"]},
    )
    assert resp.status_code == 200, resp.text
    assert a["title"] in resp.text
    assert b["title"] not in resp.text


@pytest.mark.parametrize("path", LEGACY_PATHS)
def test_verified_jwt_is_scoped_to_its_owner(monkeypatch, clerk_key, two_owners, path):
    a, b = two_owners
    monkeypatch.setattr(settings, "trusted_cidrs", "198.51.100.0/24")
    token = _signed_jwt(clerk_key, sub=b["sub"], email=b["email"])
    resp = TestClient(app, client=EXTERNAL).get(path, headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.text
    assert b["title"] in resp.text
    assert a["title"] not in resp.text


@pytest.mark.parametrize("path", LEGACY_PATHS)
def test_forged_jwt_for_existing_owner_gets_no_data(monkeypatch, clerk_key, two_owners, path):
    a, _ = two_owners
    monkeypatch.setattr(settings, "trusted_cidrs", "198.51.100.0/24")
    forged = _unsigned_jwt({"sub": a["sub"], "email": a["email"], "iss": CLERK_ISSUER, "exp": 4102444800})
    resp = TestClient(app, client=EXTERNAL).get(path, headers={"Authorization": f"Bearer {forged}"})
    assert resp.status_code == 401
    assert a["title"] not in resp.text


@pytest.mark.parametrize("path", LEGACY_PATHS)
def test_anonymous_external_sees_nothing_with_data_present(monkeypatch, two_owners, path):
    monkeypatch.setattr(settings, "trusted_cidrs", "198.51.100.0/24")
    resp = TestClient(app, client=EXTERNAL).get(path)
    assert resp.status_code == 401
    assert "Secret" not in resp.text


@pytest.mark.parametrize("path", LEGACY_PATHS)
def test_trusted_lan_sees_default_owner_rows(monkeypatch, two_owners, path):
    a, b = two_owners
    monkeypatch.setattr(settings, "default_owner_subject", a["sub"])
    resp = TestClient(app).get(path)
    assert resp.status_code == 200, resp.text
    assert a["title"] in resp.text
    assert b["title"] not in resp.text
