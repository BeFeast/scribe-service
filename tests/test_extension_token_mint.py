"""Extension-token mint on the trusted LAN with an optional Clerk session (#462).

Trusted-LAN access stays passwordless, but a portable owner-scoped token may
only be minted by a real (JWKS-verified) Clerk user session. Generic LAN
requests keep trusted-LAN actor semantics, and trusted-LAN detection still
comes from the real TCP peer, never from X-Forwarded-For.
"""

from __future__ import annotations

import datetime as dt
import json

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm
from sqlalchemy import delete, select

from scribe.api import routes as routes_module
from scribe.api.auth import Actor, clear_jwks_cache, new_extension_token, token_hash
from scribe.config import settings
from scribe.db.models import ExtensionToken, Job, Owner, User
from scribe.main import app

CLERK_ISSUER = "https://clerk.example.test"
CLERK_EMAIL = "lan-user@example.test"
CLERK_SUBJECT = "user_lan_mint"
LAN_PEER = ("192.0.2.10", 50000)
EXTERNAL_PEER = ("203.0.113.10", 50000)
MACHINE_TOKEN = "test-machine-mint-token"
MINT_DENIED = "extension tokens require a signed-in Scribe user"


@pytest.fixture(scope="module")
def clerk_keys():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    wrong_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    public_jwk.update({"kid": "local-test-key", "alg": "RS256", "use": "sig"})
    return private_key, wrong_private_key, {"keys": [public_jwk]}


def _clerk_token(private_key, *, subject: str = CLERK_SUBJECT, email: str = CLERK_EMAIL) -> str:
    now = dt.datetime.now(dt.UTC)
    claims = {
        "iss": CLERK_ISSUER,
        "sub": subject,
        "email": email,
        "name": "LAN user",
        "iat": now,
        "exp": now + dt.timedelta(minutes=5),
    }
    return jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "local-test-key"})


@pytest.fixture()
def lan_settings(monkeypatch):
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "trusted_proxies", "")
    monkeypatch.setattr(settings, "auth_test_mode", False)
    monkeypatch.setattr(settings, "auth_allowed_emails", "")
    monkeypatch.setattr(settings, "auth_clerk_issuer", "")
    monkeypatch.setattr(settings, "auth_clerk_jwks_url", "")
    monkeypatch.setattr(settings, "auth_clerk_jwks_json", "")
    monkeypatch.setattr(settings, "machine_bearer_token", MACHINE_TOKEN)
    clear_jwks_cache()
    yield
    clear_jwks_cache()


@pytest.fixture()
def clerk_on(lan_settings, clerk_keys, monkeypatch):
    _, _, jwks = clerk_keys
    monkeypatch.setattr(settings, "auth_clerk_issuer", CLERK_ISSUER)
    monkeypatch.setattr(settings, "auth_clerk_jwks_json", json.dumps(jwks))
    clear_jwks_cache()


@pytest.fixture()
def lan_user(db_session):
    db_session.execute(delete(ExtensionToken))
    db_session.commit()
    user = User(
        owner=Owner(display_name="LAN user"),
        clerk_subject=CLERK_SUBJECT,
        primary_email=CLERK_EMAIL,
        display_name="LAN user",
        role="user",
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    yield user
    db_session.execute(delete(ExtensionToken))
    db_session.execute(delete(Job).where(Job.owner_id == user.owner_id))
    owner = user.owner
    db_session.delete(user)
    db_session.delete(owner)
    db_session.commit()


@pytest.fixture()
def client_for(db_session):
    app.dependency_overrides[routes_module.get_session] = lambda: db_session

    def make(peer):
        return TestClient(app, client=peer)

    yield make
    app.dependency_overrides.pop(routes_module.get_session, None)


def _mint(client: TestClient, headers: dict[str, str] | None = None):
    return client.post("/api/auth/extension-token", json={"label": "Chrome"}, headers=headers or {})


def _token_count(db_session) -> int:
    return len(db_session.scalars(select(ExtensionToken)).all())


def test_lan_without_clerk_session_stays_usable_but_cannot_mint(db_session, clerk_on, lan_user, client_for):
    client = client_for(LAN_PEER)

    me = client.get("/api/auth/me")
    assert me.status_code == 200, me.text
    assert me.json()["kind"] == "trusted-lan"
    assert me.json()["user_id"] is None

    resp = _mint(client)
    assert resp.status_code == 403
    assert resp.json()["detail"] == MINT_DENIED
    assert _token_count(db_session) == 0


def test_lan_with_verified_clerk_session_mints_owner_scoped_token(
    db_session, clerk_on, clerk_keys, lan_user, client_for
):
    private_key, _, _ = clerk_keys
    lan = client_for(LAN_PEER)

    resp = _mint(lan, {"Authorization": f"Bearer {_clerk_token(private_key)}"})
    assert resp.status_code == 200, resp.text
    token = resp.json()["token"]
    assert token.startswith("stx_")

    row = db_session.scalar(select(ExtensionToken).where(ExtensionToken.token_hash == token_hash(token)))
    assert row is not None
    assert row.user_id == lan_user.id

    # The token is portable: it authenticates outside the LAN as that user.
    external = client_for(EXTERNAL_PEER)
    job = external.post(
        "/jobs",
        json={"url": "https://youtu.be/LanMint462x"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert job.status_code == 201, job.text
    assert db_session.get(Job, job.json()["job_id"]).owner_id == lan_user.owner_id


def test_generic_lan_request_without_bearer_keeps_lan_actor_after_clerk_sign_in(
    db_session, clerk_on, clerk_keys, lan_user, client_for
):
    """The SPA sends the Clerk JWT only on the mint request; any other LAN
    request carries no bearer and must resolve to the trusted-LAN actor even
    though that user has a Clerk session and a Scribe user row."""
    private_key, _, _ = clerk_keys
    lan = client_for(LAN_PEER)
    assert _mint(lan, {"Authorization": f"Bearer {_clerk_token(private_key)}"}).status_code == 200

    me = lan.get("/api/auth/me")
    assert me.status_code == 200, me.text
    assert me.json()["kind"] == "trusted-lan"
    assert me.json()["role"] == "lan"
    assert me.json()["owner_id"] is None


def test_lan_forged_clerk_jwt_is_rejected_not_downgraded_to_lan(db_session, clerk_on, clerk_keys, lan_user, client_for):
    _, wrong_private_key, _ = clerk_keys
    resp = _mint(client_for(LAN_PEER), {"Authorization": f"Bearer {_clerk_token(wrong_private_key)}"})

    assert resp.status_code == 401
    assert _token_count(db_session) == 0


def test_lan_unverified_jwt_without_clerk_config_cannot_mint(
    db_session, lan_settings, clerk_keys, lan_user, client_for
):
    """Without Clerk configured the LAN accepts an unverified JWT only for
    legacy owner attribution; that is not a real Clerk session."""
    _, wrong_private_key, _ = clerk_keys
    lan = client_for(LAN_PEER)
    headers = {"Authorization": f"Bearer {_clerk_token(wrong_private_key)}"}

    me = lan.get("/api/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    assert me.json()["kind"] == "legacy-clerk"

    resp = _mint(lan, headers)
    assert resp.status_code == 403
    assert resp.json()["detail"] == MINT_DENIED
    assert _token_count(db_session) == 0


def test_extension_token_cannot_mint_another_token(db_session, clerk_on, lan_user, client_for):
    token = new_extension_token()
    db_session.add(ExtensionToken(user_id=lan_user.id, token_hash=token_hash(token), label="seed"))
    db_session.commit()

    for peer in (LAN_PEER, EXTERNAL_PEER):
        resp = _mint(client_for(peer), {"Authorization": f"Bearer {token}"})
        assert resp.status_code == 403, peer
        assert resp.json()["detail"] == MINT_DENIED
    assert _token_count(db_session) == 1


def test_machine_bearer_cannot_mint(db_session, clerk_on, lan_user, client_for):
    for peer in (LAN_PEER, EXTERNAL_PEER):
        resp = _mint(client_for(peer), {"Authorization": f"Bearer {MACHINE_TOKEN}"})
        assert resp.status_code == 403, peer
        assert resp.json()["detail"] == MINT_DENIED
    assert _token_count(db_session) == 0


def test_spoofed_forwarded_for_does_not_make_external_peer_trusted_lan(db_session, clerk_on, lan_user, client_for):
    external = client_for(EXTERNAL_PEER)
    headers = {"X-Forwarded-For": LAN_PEER[0]}

    assert external.get("/api/auth/me", headers=headers).status_code == 401
    assert _mint(external, headers).status_code == 401
    assert _token_count(db_session) == 0


def test_clerk_test_actor_counts_as_session_only_in_test_mode(monkeypatch):
    actor = Actor(kind="clerk-test", role="user", user_id=1, owner_id=1)

    monkeypatch.setattr(settings, "auth_test_mode", True)
    assert routes_module._actor_has_clerk_user_session(actor)

    monkeypatch.setattr(settings, "auth_test_mode", False)
    assert not routes_module._actor_has_clerk_user_session(actor)
    assert routes_module._actor_has_clerk_user_session(Actor(kind="clerk", role="user", user_id=1, owner_id=1))
    for kind, role in (("extension", "user"), ("legacy-clerk", "user"), ("trusted-lan", "lan"), ("machine", "machine")):
        assert not routes_module._actor_has_clerk_user_session(Actor(kind=kind, role=role, user_id=1, owner_id=1))
