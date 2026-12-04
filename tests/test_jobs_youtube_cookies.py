"""POST /jobs youtube_cookies acceptance, auth, validation, and log-safety.

These tests stay DB-free: every failure path (auth gate, size cap, format
check) is reached before the route touches the session. The owner-actor
path is exercised via dependency overrides so we don't need Clerk or the
extension-token tables.
"""
from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient

from scribe.api import routes as routes_module
from scribe.api.auth import Actor
from scribe.api.schemas import (
    YOUTUBE_COOKIES_MAX_BYTES,
    CookieValidationError,
    validate_youtube_cookies,
)
from scribe.config import settings
from scribe.main import app

VALID_COOKIES = (
    "# Netscape HTTP Cookie File\n"
    ".youtube.com\tTRUE\t/\tTRUE\t2147483647\tLOGIN_INFO\topaque-value\n"
    ".youtube.com\tTRUE\t/\tTRUE\t2147483647\tVISITOR_INFO1_LIVE\tabc123\n"
)


def _no_db_session():
    class _Forbidden:
        def __getattr__(self, name):
            raise RuntimeError(f"db_session.{name} touched in pure test")
    yield _Forbidden()


def _owner_actor() -> Actor:
    return Actor(
        kind="extension",
        role="user",
        subject="user_x",
        user_id=42,
        owner_id=7,
        email="owner@example.com",
        display_name="Owner",
    )


def _lan_actor() -> Actor:
    # Trusted-LAN: authenticated but not tied to a human owner.
    return Actor(kind="trusted-lan", role="lan")


def _machine_actor() -> Actor:
    # Machine bearer: a shared infra credential, not an operator session.
    return Actor(kind="machine", role="machine", subject="svc")


@pytest.fixture()
def client():
    app.dependency_overrides[routes_module.get_session] = _no_db_session
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)
        app.dependency_overrides.pop(routes_module.require_actor, None)


def _override_actor(actor: Actor) -> None:
    app.dependency_overrides[routes_module.require_actor] = lambda: actor


# -- pure validator --------------------------------------------------------

def test_validator_accepts_real_netscape_blob():
    validate_youtube_cookies(VALID_COOKIES)


def test_validator_rejects_malformed_line():
    with pytest.raises(CookieValidationError) as exc:
        validate_youtube_cookies("youtube.com only-three\tfields\there\n")
    # Message must not contain any portion of the input.
    assert "youtube" not in str(exc.value).lower()
    assert "only-three" not in str(exc.value)


def test_validator_rejects_oversized_blob():
    blob = "#" + ("x" * (YOUTUBE_COOKIES_MAX_BYTES + 1))
    with pytest.raises(CookieValidationError) as exc:
        validate_youtube_cookies(blob)
    assert "byte limit" in str(exc.value)
    assert "xxx" not in str(exc.value)


def test_validator_rejects_empty_blob():
    with pytest.raises(CookieValidationError):
        validate_youtube_cookies("# only a comment\n\n")


# -- route auth gate -------------------------------------------------------

def test_post_jobs_cookies_from_non_owner_actor_is_403(client):
    # LAN opt-in is off by default (conftest) → strict #308 owner gate applies.
    _override_actor(_lan_actor())
    resp = client.post(
        "/jobs",
        json={
            "url": "https://youtu.be/dQw4w9WgXcQ",
            "youtube_cookies": VALID_COOKIES,
        },
    )
    assert resp.status_code == 403
    body = resp.json()
    assert "owner" in body["detail"].lower()
    # Value never appears in the rejection response.
    assert "LOGIN_INFO" not in resp.text
    assert "opaque-value" not in resp.text


# -- LAN gated-video opt-in (#405) -----------------------------------------

def test_flag_off_lan_cookies_is_403(client, monkeypatch):
    """Explicit flag-off assertion: LAN + cookies → the existing 403."""
    monkeypatch.setattr(settings, "lan_youtube_cookies_enabled", False)
    _override_actor(_lan_actor())
    resp = client.post(
        "/jobs",
        json={"url": "https://youtu.be/dQw4w9WgXcQ", "youtube_cookies": VALID_COOKIES},
    )
    assert resp.status_code == 403
    assert "owner" in resp.json()["detail"].lower()
    assert "LOGIN_INFO" not in resp.text


def test_flag_on_lan_valid_cookies_passes_gate(client, monkeypatch):
    """With the opt-in on, a trusted-LAN actor + valid blob clears the auth
    gate and the validator; it only fails later in the DB path (proving the
    gate no longer blocks it)."""
    monkeypatch.setattr(settings, "lan_youtube_cookies_enabled", True)
    monkeypatch.setattr(settings, "default_owner_subject", "default-subject")
    _override_actor(_lan_actor())

    def _explode(*_a, **_k):
        raise RuntimeError("reached DB path")

    monkeypatch.setattr(routes_module, "initial_video_key", lambda url: "vid")
    monkeypatch.setattr(routes_module, "current_owner", _explode)
    resp = client.post(
        "/jobs",
        json={"url": "https://youtu.be/dQw4w9WgXcQ", "youtube_cookies": VALID_COOKIES},
    )
    # Past the 403 gate and the 422 validator → blew up in the DB path.
    assert resp.status_code == 500


def test_flag_on_lan_invalid_cookies_is_422(client, monkeypatch):
    """The opt-in relaxes the auth gate, not the format check: an invalid blob
    from the LAN still gets a value-free 422."""
    monkeypatch.setattr(settings, "lan_youtube_cookies_enabled", True)
    monkeypatch.setattr(settings, "default_owner_subject", "default-subject")
    _override_actor(_lan_actor())
    secret = "lan_SECRET_marker_2468"
    blob = "youtube.com one-field-only " + secret + "\n"
    resp = client.post(
        "/jobs",
        json={"url": "https://youtu.be/dQw4w9WgXcQ", "youtube_cookies": blob},
    )
    assert resp.status_code == 422
    assert "Netscape" in resp.json()["detail"]
    assert secret not in resp.text


def test_flag_on_lan_oversized_cookies_is_422(client, monkeypatch):
    monkeypatch.setattr(settings, "lan_youtube_cookies_enabled", True)
    monkeypatch.setattr(settings, "default_owner_subject", "default-subject")
    _override_actor(_lan_actor())
    blob = "#" + ("x" * (YOUTUBE_COOKIES_MAX_BYTES + 1))
    resp = client.post(
        "/jobs",
        json={"url": "https://youtu.be/dQw4w9WgXcQ", "youtube_cookies": blob},
    )
    assert resp.status_code == 422
    assert "byte limit" in resp.json()["detail"]


def test_flag_on_machine_bearer_cookies_is_403(client, monkeypatch):
    """A machine bearer is a shared infra credential, not an operator session:
    it stays rejected for cookie submits even with the opt-in on."""
    monkeypatch.setattr(settings, "lan_youtube_cookies_enabled", True)
    _override_actor(_machine_actor())
    resp = client.post(
        "/jobs",
        json={"url": "https://youtu.be/dQw4w9WgXcQ", "youtube_cookies": VALID_COOKIES},
    )
    assert resp.status_code == 403
    assert "owner" in resp.json()["detail"].lower()
    assert "LOGIN_INFO" not in resp.text


def test_flag_on_non_lan_request_cookies_is_403(client, monkeypatch):
    """Even with the opt-in on and a LAN-shaped actor, a request that does not
    originate from the trusted network is rejected (request-level LAN check)."""
    monkeypatch.setattr(settings, "lan_youtube_cookies_enabled", True)
    monkeypatch.setattr(routes_module, "is_trusted_lan_request", lambda request: False)
    _override_actor(_lan_actor())
    resp = client.post(
        "/jobs",
        json={"url": "https://youtu.be/dQw4w9WgXcQ", "youtube_cookies": VALID_COOKIES},
    )
    assert resp.status_code == 403
    assert "LOGIN_INFO" not in resp.text


def test_flag_on_lan_cookies_without_default_owner_is_403(client, monkeypatch):
    """No default owner configured → the LAN exception has no identity to
    attribute the job to, so it must stay closed even with the opt-in on and a
    trusted-LAN caller (else the blob would be stashed for an ownerless job)."""
    monkeypatch.setattr(settings, "lan_youtube_cookies_enabled", True)
    monkeypatch.setattr(settings, "default_owner_subject", "")
    monkeypatch.setattr(settings, "default_owner_email", "")
    _override_actor(_lan_actor())
    resp = client.post(
        "/jobs",
        json={"url": "https://youtu.be/dQw4w9WgXcQ", "youtube_cookies": VALID_COOKIES},
    )
    assert resp.status_code == 403
    assert "owner" in resp.json()["detail"].lower()
    assert "LOGIN_INFO" not in resp.text


def test_flag_on_lan_cookies_via_undeclared_proxy_is_403(client, monkeypatch):
    """Reverse-proxy laundering guard: an X-Forwarded-For header with no
    trusted_proxies configured means the proxy is undeclared and the real
    client is unknown/spoofable, so the LAN cookie exception is refused."""
    monkeypatch.setattr(settings, "lan_youtube_cookies_enabled", True)
    monkeypatch.setattr(settings, "default_owner_subject", "default-subject")
    monkeypatch.setattr(settings, "trusted_proxies", "")
    _override_actor(_lan_actor())
    resp = client.post(
        "/jobs",
        json={"url": "https://youtu.be/dQw4w9WgXcQ", "youtube_cookies": VALID_COOKIES},
        headers={"X-Forwarded-For": "192.0.2.42"},
    )
    assert resp.status_code == 403
    assert "owner" in resp.json()["detail"].lower()
    assert "LOGIN_INFO" not in resp.text


def test_flag_on_lan_cookies_via_declared_proxy_passes_gate(client, monkeypatch):
    """With the proxy topology declared (trusted_proxies set), an
    X-Forwarded-For request is no longer ambiguous and the LAN cookie
    exception applies again — it clears the gate and blows up in the DB path."""
    monkeypatch.setattr(settings, "lan_youtube_cookies_enabled", True)
    monkeypatch.setattr(settings, "default_owner_subject", "default-subject")
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "trusted_proxies", "198.51.100.0/30")
    _override_actor(_lan_actor())

    def _explode(*_a, **_k):
        raise RuntimeError("reached DB path")

    monkeypatch.setattr(routes_module, "initial_video_key", lambda url: "vid")
    monkeypatch.setattr(routes_module, "current_owner", _explode)
    # The peer is the declared proxy; the forwarded client is on the LAN.
    via_proxy = TestClient(app, raise_server_exceptions=False, client=("198.51.100.1", 50000))
    resp = via_proxy.post(
        "/jobs",
        json={"url": "https://youtu.be/dQw4w9WgXcQ", "youtube_cookies": VALID_COOKIES},
        headers={"X-Forwarded-For": "192.0.2.42"},
    )
    assert resp.status_code == 500


def test_post_jobs_no_cookies_from_non_owner_actor_proceeds(client, monkeypatch):
    """The auth gate must only fire when cookies are present — adding the
    optional field shouldn't change behavior for existing callers."""
    _override_actor(_lan_actor())
    # The route will try to touch the DB after passing the cookie gate;
    # we want to confirm we got past the 403, not actually run the query.
    sentinel = object()

    def _explode(*_a, **_k):
        raise RuntimeError("reached DB path")

    monkeypatch.setattr(routes_module, "initial_video_key", lambda url: sentinel and "vid")
    monkeypatch.setattr(routes_module, "current_owner", _explode)
    resp = client.post(
        "/jobs", json={"url": "https://youtu.be/dQw4w9WgXcQ"}
    )
    # We expect a 500 from the _explode hook, NOT a 403.
    assert resp.status_code == 500


# -- route validation ------------------------------------------------------

def test_post_jobs_oversized_cookies_is_422_and_does_not_log_value(client, caplog):
    _override_actor(_owner_actor())
    secret = "SECRET_COOKIE_MARKER_xyz123"
    blob = (
        "# Netscape HTTP Cookie File\n"
        + ".youtube.com\tTRUE\t/\tTRUE\t2147483647\tLOGIN_INFO\t"
        + secret
        + "\n"
        + ("# pad " + "p" * 64 + "\n") * ((YOUTUBE_COOKIES_MAX_BYTES // 70) + 10)
    )
    with caplog.at_level(logging.DEBUG):
        resp = client.post(
            "/jobs",
            json={"url": "https://youtu.be/dQw4w9WgXcQ", "youtube_cookies": blob},
        )
    assert resp.status_code == 422
    assert "byte limit" in resp.json()["detail"]
    assert secret not in resp.text
    # Sanity: secret should not have been emitted to logs either.
    for record in caplog.records:
        assert secret not in record.getMessage()


def test_post_jobs_malformed_cookies_is_422_and_does_not_log_value(client, caplog):
    _override_actor(_owner_actor())
    secret = "another_SECRET_marker_98765"
    blob = "youtube.com one-field-only " + secret + "\n"
    with caplog.at_level(logging.DEBUG):
        resp = client.post(
            "/jobs",
            json={"url": "https://youtu.be/dQw4w9WgXcQ", "youtube_cookies": blob},
        )
    assert resp.status_code == 422
    assert "Netscape" in resp.json()["detail"]
    assert secret not in resp.text
    for record in caplog.records:
        assert secret not in record.getMessage()


def test_post_jobs_invalid_cookies_422_response_omits_input(client):
    """RequestValidationError would normally echo `input` back to the
    caller, leaking the cookie blob. We validate inside the route + raise
    HTTPException ourselves, so the value must never appear in the body."""
    _override_actor(_owner_actor())
    secret = "do-not-leak-this-cookie-value"
    blob = "youtube.com\t" + secret + "\n"  # only 2 tab fields
    resp = client.post(
        "/jobs",
        json={"url": "https://youtu.be/dQw4w9WgXcQ", "youtube_cookies": blob},
    )
    assert resp.status_code == 422
    assert secret not in resp.text


# -- field is optional -----------------------------------------------------

def test_post_jobs_without_field_keeps_existing_shape(client, monkeypatch):
    """The youtube_cookies field is optional — omitting it must behave
    exactly like it did before the field was added."""
    _override_actor(_owner_actor())

    def _explode(*_a, **_k):
        raise RuntimeError("reached DB path")

    monkeypatch.setattr(routes_module, "initial_video_key", lambda url: "vid")
    monkeypatch.setattr(routes_module, "current_owner", _explode)
    resp = client.post("/jobs", json={"url": "https://youtu.be/dQw4w9WgXcQ"})
    assert resp.status_code == 500  # past the cookie gate, blew up in DB path


