"""Tests for DB-backed runtime config overlay endpoints."""

from __future__ import annotations

import datetime as dt
import json

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm
from pydantic import ValidationError
from sqlalchemy import delete, select

from scribe.api import routes as routes_module
from scribe.api.auth import clear_jwks_cache, new_extension_token, token_hash
from scribe.config import RUNTIME_CONFIG, RuntimeConfigSpec, Settings, parse_runtime_config_value, settings
from scribe.db.models import AppConfig, ExtensionToken, Owner, User
from scribe.main import app

TEST_TOKEN = "test-config-token"
MACHINE_TOKEN = "test-machine-token"
EXTERNAL_CLIENT = ("external-client", 50000)


def _client(db_session) -> TestClient:
    app.dependency_overrides[routes_module.get_session] = lambda: db_session
    return TestClient(app, headers={"Authorization": f"Bearer {TEST_TOKEN}"})


def _clear_config(session) -> None:
    session.execute(delete(AppConfig))
    session.commit()


def _settings_snapshot() -> dict[str, object]:
    snapshot = {key: getattr(settings, key) for key in RUNTIME_CONFIG}
    snapshot["config_api_bearer_token"] = settings.config_api_bearer_token
    snapshot["trusted_cidrs"] = settings.trusted_cidrs
    snapshot["machine_bearer_token"] = settings.machine_bearer_token
    snapshot["auth_allowed_emails"] = settings.auth_allowed_emails
    snapshot["auth_clerk_issuer"] = settings.auth_clerk_issuer
    snapshot["auth_clerk_jwks_url"] = settings.auth_clerk_jwks_url
    snapshot["auth_clerk_jwks_json"] = settings.auth_clerk_jwks_json
    snapshot["clerk_publishable_key"] = settings.clerk_publishable_key
    snapshot["clerk_frontend_api"] = settings.clerk_frontend_api
    return snapshot


def _restore_settings(snapshot: dict[str, object], sources: set[str]) -> None:
    for key, value in snapshot.items():
        setattr(settings, key, value)
    settings._runtime_sources = set(sources)


def test_get_config_uses_env_fallback(db_session):
    snapshot = _settings_snapshot()
    sources = set(settings._runtime_sources)
    try:
        _clear_config(db_session)
        settings.config_api_bearer_token = TEST_TOKEN
        settings._runtime_sources = set()
        settings.daily_spend_cap_usd = 12.5

        client = _client(db_session)
        resp = client.get("/api/config")

        assert resp.status_code == 200
        item = resp.json()["config"]["daily_spend_cap_usd"]
        assert item == {"value": 12.5, "source": "env", "mutable": True}
        owner = resp.json()["config"]["default_owner_email"]
        assert owner == {"value": settings.default_owner_email, "source": "env", "mutable": True}
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)
        _restore_settings(snapshot, sources)
        _clear_config(db_session)


def test_get_config_applies_db_override(db_session):
    snapshot = _settings_snapshot()
    sources = set(settings._runtime_sources)
    try:
        _clear_config(db_session)
        settings.config_api_bearer_token = TEST_TOKEN
        db_session.add(AppConfig(key="public_base_url", value="https://scribe.example.test"))
        db_session.commit()
        settings.runtime_overlay({"public_base_url": "https://scribe.example.test"})

        client = _client(db_session)
        resp = client.get("/api/config")

        assert resp.status_code == 200
        item = resp.json()["config"]["public_base_url"]
        assert item["value"] == "https://scribe.example.test/"
        assert item["source"] == "db"
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)
        _restore_settings(snapshot, sources)
        _clear_config(db_session)


def test_post_config_sparse_update_preserves_other_rows(db_session):
    snapshot = _settings_snapshot()
    sources = set(settings._runtime_sources)
    try:
        _clear_config(db_session)
        settings.config_api_bearer_token = TEST_TOKEN
        db_session.add(AppConfig(key="public_base_url", value="https://old.example.test"))
        db_session.commit()
        settings.runtime_overlay({"public_base_url": "https://old.example.test"})

        client = _client(db_session)
        resp = client.post("/api/config", json={"daily_spend_cap_usd": 3.75})

        assert resp.status_code == 200
        body = resp.json()
        assert body["config"]["daily_spend_cap_usd"]["value"] == 3.75
        assert body["config"]["daily_spend_cap_usd"]["source"] == "db"
        assert body["config"]["public_base_url"]["value"] == "https://old.example.test/"
        assert body["config"]["public_base_url"]["source"] == "db"

        owner_resp = client.post(
            "/api/config",
            json={
                "default_owner_email": " default@example.test ",
                "default_owner_subject": " user_default ",
            },
        )
        assert owner_resp.status_code == 200
        owner_body = owner_resp.json()["config"]
        assert owner_body["default_owner_email"]["value"] == "default@example.test"
        assert owner_body["default_owner_subject"]["value"] == "user_default"
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)
        _restore_settings(snapshot, sources)
        _clear_config(db_session)


def test_post_config_rejects_unknown_key(db_session):
    snapshot = _settings_snapshot()
    sources = set(settings._runtime_sources)
    try:
        _clear_config(db_session)
        settings.config_api_bearer_token = TEST_TOKEN
        client = _client(db_session)

        resp = client.post("/api/config", json={"not_a_setting": True})

        assert resp.status_code == 400
        assert "not_a_setting" in resp.json()["detail"]
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)
        _restore_settings(snapshot, sources)
        _clear_config(db_session)


def test_post_config_rejects_invalid_url(db_session):
    snapshot = _settings_snapshot()
    sources = set(settings._runtime_sources)
    try:
        _clear_config(db_session)
        settings.config_api_bearer_token = TEST_TOKEN
        client = _client(db_session)

        resp = client.post("/api/config", json={"public_base_url": "not a url"})

        assert resp.status_code == 400
        assert "public_base_url" in resp.json()["detail"]
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)
        _restore_settings(snapshot, sources)
        _clear_config(db_session)


def test_post_config_updates_short_description_language(db_session):
    snapshot = _settings_snapshot()
    sources = set(settings._runtime_sources)
    try:
        _clear_config(db_session)
        settings.config_api_bearer_token = TEST_TOKEN
        client = _client(db_session)

        resp = client.post("/api/config", json={"short_description_language": "en"})

        assert resp.status_code == 200
        body = resp.json()
        assert body["config"]["short_description_language"]["value"] == "en"
        assert body["config"]["short_description_language"]["source"] == "db"
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)
        _restore_settings(snapshot, sources)
        _clear_config(db_session)


def test_post_config_updates_display_currency(db_session):
    snapshot = _settings_snapshot()
    sources = set(settings._runtime_sources)
    try:
        _clear_config(db_session)
        settings.config_api_bearer_token = TEST_TOKEN
        client = _client(db_session)

        resp = client.post("/api/config", json={"display_currency": "ils"})

        assert resp.status_code == 200
        body = resp.json()
        assert body["config"]["display_currency"]["value"] == "ILS"
        assert body["config"]["display_currency"]["source"] == "db"
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)
        _restore_settings(snapshot, sources)
        _clear_config(db_session)


def test_post_config_rejects_invalid_display_currency(db_session):
    snapshot = _settings_snapshot()
    sources = set(settings._runtime_sources)
    try:
        _clear_config(db_session)
        settings.config_api_bearer_token = TEST_TOKEN
        client = _client(db_session)

        resp = client.post("/api/config", json={"display_currency": "JPY"})

        assert resp.status_code == 400
        assert "display_currency" in resp.json()["detail"]
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)
        _restore_settings(snapshot, sources)
        _clear_config(db_session)


def test_post_config_rejects_invalid_short_description_language(db_session):
    snapshot = _settings_snapshot()
    sources = set(settings._runtime_sources)
    try:
        _clear_config(db_session)
        settings.config_api_bearer_token = TEST_TOKEN
        client = _client(db_session)

        resp = client.post("/api/config", json={"short_description_language": "de"})

        assert resp.status_code == 400
        assert "short_description_language" in resp.json()["detail"]
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)
        _restore_settings(snapshot, sources)
        _clear_config(db_session)


def test_post_config_returns_restart_required_for_worker_concurrency(db_session):
    snapshot = _settings_snapshot()
    sources = set(settings._runtime_sources)
    try:
        _clear_config(db_session)
        settings.config_api_bearer_token = TEST_TOKEN
        client = _client(db_session)

        resp = client.post("/api/config", json={"worker_concurrency": 4})

        assert resp.status_code == 200
        body = resp.json()
        assert body["config"]["worker_concurrency"]["value"] == 4
        assert body["restart_required"] == ["worker_concurrency"]
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)
        _restore_settings(snapshot, sources)
        _clear_config(db_session)


def test_post_config_rejects_invalid_existing_overlay_before_commit(db_session):
    snapshot = _settings_snapshot()
    sources = set(settings._runtime_sources)
    try:
        _clear_config(db_session)
        settings.config_api_bearer_token = TEST_TOKEN
        db_session.add(AppConfig(key="public_base_url", value="not a url"))
        db_session.commit()
        client = _client(db_session)

        resp = client.post("/api/config", json={"daily_spend_cap_usd": 2.5})

        assert resp.status_code == 400
        row = db_session.get(AppConfig, "daily_spend_cap_usd")
        assert row is None
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)
        _restore_settings(snapshot, sources)
        _clear_config(db_session)


def test_post_config_rejects_read_only_key(db_session):
    snapshot = _settings_snapshot()
    sources = set(settings._runtime_sources)
    original = RUNTIME_CONFIG["bot_wall_retry"]
    try:
        _clear_config(db_session)
        settings.config_api_bearer_token = TEST_TOKEN
        RUNTIME_CONFIG["bot_wall_retry"] = RuntimeConfigSpec("bot_wall_retry", "bool", mutable=False)
        client = _client(db_session)

        resp = client.post("/api/config", json={"bot_wall_retry": True})

        assert resp.status_code == 400
        assert "read-only" in resp.json()["detail"]
    finally:
        RUNTIME_CONFIG["bot_wall_retry"] = original
        app.dependency_overrides.pop(routes_module.get_session, None)
        _restore_settings(snapshot, sources)
        _clear_config(db_session)


def test_post_config_requires_operator_auth_from_external_ip(db_session):
    snapshot = _settings_snapshot()
    sources = set(settings._runtime_sources)
    try:
        _clear_config(db_session)
        app.dependency_overrides[routes_module.get_session] = lambda: db_session
        settings.trusted_cidrs = "192.0.2.0/24"
        settings.machine_bearer_token = MACHINE_TOKEN
        client = TestClient(app, client=EXTERNAL_CLIENT)

        resp = client.post("/api/config", json={"daily_spend_cap_usd": 1.0})

        assert resp.status_code == 401
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)
        _restore_settings(snapshot, sources)
        _clear_config(db_session)


def test_config_allows_access_when_bearer_token_unset(db_session):
    snapshot = _settings_snapshot()
    sources = set(settings._runtime_sources)
    try:
        _clear_config(db_session)
        settings.config_api_bearer_token = ""
        app.dependency_overrides[routes_module.get_session] = lambda: db_session
        client = TestClient(app)

        resp = client.get("/api/config")

        assert resp.status_code == 200
        assert "daily_spend_cap_usd" in resp.json()["config"]
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)
        _restore_settings(snapshot, sources)
        _clear_config(db_session)


CLERK_ISSUER = "https://clerk.example.test"
CLERK_EMAIL = "allowed@example.test"
CLERK_SUBJECT = "user_local_fixture"


@pytest.fixture(scope="module")
def clerk_keys():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    wrong_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    public_jwk.update({"kid": "local-test-key", "alg": "RS256", "use": "sig"})
    return private_key, wrong_private_key, {"keys": [public_jwk]}


@pytest.fixture()
def clerk_auth(clerk_keys):
    snapshot = _settings_snapshot()
    sources = set(settings._runtime_sources)
    _, _, jwks = clerk_keys
    settings.config_api_bearer_token = ""
    settings.trusted_cidrs = "192.0.2.0/24"
    settings.auth_allowed_emails = CLERK_EMAIL
    settings.auth_clerk_issuer = CLERK_ISSUER
    settings.auth_clerk_jwks_url = ""
    settings.auth_clerk_jwks_json = json.dumps(jwks)
    clear_jwks_cache()
    try:
        yield
    finally:
        clear_jwks_cache()
        _restore_settings(snapshot, sources)


def _clerk_token(
    private_key,
    *,
    email: str | None = CLERK_EMAIL,
    issuer: str = CLERK_ISSUER,
    expires_delta: dt.timedelta = dt.timedelta(minutes=5),
) -> str:
    now = dt.datetime.now(dt.UTC)
    claims: dict[str, object] = {
        "iss": issuer,
        "sub": CLERK_SUBJECT,
        "name": "Clerk test user",
        "iat": now,
        "exp": now + expires_delta,
    }
    if email is not None:
        claims["email"] = email
    return jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "local-test-key"})


def _post_config_with_clerk(db_session, token: str):
    _clear_config(db_session)
    app.dependency_overrides[routes_module.get_session] = lambda: db_session
    try:
        return TestClient(app, client=EXTERNAL_CLIENT).post(
            "/api/config",
            headers={"Authorization": f"Bearer {token}"},
            json={"daily_spend_cap_usd": 1.0},
        )
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)
        _clear_config(db_session)


@pytest.fixture()
def operator_user(db_session):
    user = User(
        owner=Owner(display_name="Clerk test user"),
        clerk_subject=CLERK_SUBJECT,
        primary_email=CLERK_EMAIL,
        display_name="Clerk test user",
        role="user",
    )
    db_session.add(user)
    db_session.commit()
    yield user
    db_session.delete(user)
    db_session.delete(user.owner)
    db_session.commit()


def test_config_accepts_active_clerk_admin(db_session, clerk_auth, clerk_keys, operator_user):
    operator_user.role = "admin"
    db_session.commit()
    private_key, _, _ = clerk_keys
    token = _clerk_token(private_key)
    resp = _post_config_with_clerk(db_session, token)
    assert resp.status_code == 200, resp.text


def test_clerk_admin_can_load_spa_admin_data(db_session, clerk_auth, clerk_keys, operator_user, monkeypatch):
    operator_user.role = "admin"
    db_session.commit()
    private_key, _, _ = clerk_keys
    monkeypatch.setitem(app.dependency_overrides, routes_module.get_session, lambda: db_session)
    client = TestClient(
        app, client=EXTERNAL_CLIENT, headers={"Authorization": f"Bearer {_clerk_token(private_key)}"}
    )

    me = client.get("/api/auth/me")
    assert me.status_code == 200, me.text
    assert me.json()["role"] == "admin"
    for path in ("/api/config", "/api/prompts", "/api/prompts/v1", "/api/admin/users"):
        response = client.get(path)
        assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/api/config", None),
        ("POST", "/api/config", {"daily_spend_cap_usd": 1.0}),
        ("POST", "/api/config/rotate-token", None),
        ("DELETE", "/admin/transcripts/1", None),
        ("GET", "/api/jobs/recent-failures", None),
        ("GET", "/api/prompts", None),
        ("POST", "/api/prompts/active", {"version": "v1"}),
        ("POST", "/api/prompts/dry-run", {"version": "v1", "transcript_id": 1}),
        ("GET", "/api/prompts/v1", None),
        ("POST", "/api/prompts/v1", {"body": "fixture prompt"}),
        ("POST", "/transcripts/1/resummarize", None),
        ("POST", "/admin/jobs/1/cancel", None),
        ("GET", "/admin/backup-status", None),
        ("GET", "/admin/daily-report", None),
    ],
)
def test_operator_routes_reject_non_admin_clerk_users(
    db_session, clerk_auth, clerk_keys, operator_user, monkeypatch, method, path, body
):
    monkeypatch.setattr(settings, "auth_allowed_emails", "")
    private_key, _, _ = clerk_keys
    monkeypatch.setitem(app.dependency_overrides, routes_module.get_session, lambda: db_session)

    client = TestClient(app, client=EXTERNAL_CLIENT)
    response = client.request(method, path, headers={"Authorization": f"Bearer {_clerk_token(private_key)}"}, json=body)

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "admin role required"


def test_config_rejects_disabled_clerk_admin(db_session, clerk_auth, clerk_keys, operator_user):
    operator_user.role = "admin"
    operator_user.disabled = True
    db_session.commit()
    private_key, _, _ = clerk_keys

    response = _post_config_with_clerk(db_session, _clerk_token(private_key))

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "Scribe user is disabled"


def test_config_rejects_unknown_clerk_user(db_session, clerk_auth, clerk_keys, monkeypatch):
    private_key, _, _ = clerk_keys
    monkeypatch.setattr(settings, "bootstrap_admin_email", CLERK_EMAIL)

    response = _post_config_with_clerk(db_session, _clerk_token(private_key))

    assert response.status_code == 403, response.text
    assert db_session.scalar(select(User).where(User.clerk_subject == CLERK_SUBJECT)) is None


@pytest.mark.parametrize(("role", "expected_status"), [("user", 403), ("admin", 200)])
def test_operator_extension_token_inherits_role(
    db_session, clerk_auth, operator_user, monkeypatch, role, expected_status
):
    operator_user.role = role
    token = new_extension_token()
    row = ExtensionToken(user_id=operator_user.id, token_hash=token_hash(token), label="Test extension")
    db_session.add(row)
    db_session.commit()
    monkeypatch.setitem(app.dependency_overrides, routes_module.get_session, lambda: db_session)

    try:
        response = TestClient(app, client=EXTERNAL_CLIENT).get(
            "/api/config", headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == expected_status, response.text
    finally:
        db_session.delete(row)
        db_session.commit()


def test_config_rejects_clerk_user_outside_email_allowlist(db_session, clerk_auth, clerk_keys):
    private_key, _, _ = clerk_keys
    token = _clerk_token(private_key, email="other@example.test")
    resp = _post_config_with_clerk(db_session, token)
    assert resp.status_code == 403


def test_config_rejects_clerk_jwt_without_email(db_session, clerk_auth, clerk_keys):
    private_key, _, _ = clerk_keys
    token = _clerk_token(private_key, email=None)
    resp = _post_config_with_clerk(db_session, token)
    assert resp.status_code == 403


@pytest.mark.parametrize(
    ("token_factory", "expected_status"),
    [
        (lambda private_key, _wrong_key: _clerk_token(private_key, expires_delta=dt.timedelta(minutes=-5)), 401),
        (lambda private_key, _wrong_key: _clerk_token(private_key, issuer="https://wrong.example.test"), 401),
        (lambda _private_key, wrong_key: _clerk_token(wrong_key), 401),
        (lambda _private_key, _wrong_key: "not-a-jwt", 401),
    ],
)
def test_config_rejects_invalid_clerk_jwts(db_session, clerk_auth, clerk_keys, token_factory, expected_status):
    private_key, wrong_key, _ = clerk_keys
    token = token_factory(private_key, wrong_key)
    resp = _post_config_with_clerk(db_session, token)
    assert resp.status_code == expected_status


def test_auth_config_is_public_and_reports_trusted_lan(db_session):
    snapshot = _settings_snapshot()
    sources = set(settings._runtime_sources)
    try:
        settings.clerk_publishable_key = "pk_test_public"
        settings.clerk_frontend_api = "clerk.example.test"
        settings.trusted_cidrs = "192.0.2.0/24"
        app.dependency_overrides[routes_module.get_session] = lambda: db_session
        client = TestClient(app, client=("192.0.2.18", 50000))

        resp = client.get("/api/auth/config")

        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-store"
        assert resp.json() == {
            "clerk_publishable_key": "pk_test_public",
            "clerk_frontend_api": "clerk.example.test",
            "trusted_network": True,
        }
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)
        _restore_settings(snapshot, sources)


def test_trusted_lan_can_save_config_without_bearer(db_session):
    snapshot = _settings_snapshot()
    sources = set(settings._runtime_sources)
    try:
        _clear_config(db_session)
        settings.config_api_bearer_token = TEST_TOKEN
        settings.trusted_cidrs = "192.0.2.0/24"
        settings.daily_spend_cap_usd = 7.0
        app.dependency_overrides[routes_module.get_session] = lambda: db_session
        client = TestClient(app, client=("192.0.2.42", 50000))

        resp = client.post("/api/config", json={"daily_spend_cap_usd": 7.0})

        assert resp.status_code == 200
        assert resp.json()["config"]["daily_spend_cap_usd"]["value"] == 7.0
        assert db_session.get(AppConfig, "daily_spend_cap_usd").value == "7.0"
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)
        _restore_settings(snapshot, sources)
        _clear_config(db_session)


def test_parse_runtime_config_rejects_non_finite_float():
    for value in (float("nan"), float("inf"), "-inf"):
        try:
            parse_runtime_config_value("daily_spend_cap_usd", value)
        except ValueError as exc:
            assert "finite" in str(exc) or "number" in str(exc)
        else:
            raise AssertionError(f"accepted non-finite value {value!r}")


def test_parse_runtime_config_rejects_fractional_int():
    for value in (3.9, "3.9"):
        try:
            parse_runtime_config_value("worker_concurrency", value)
        except ValueError as exc:
            assert "integer" in str(exc)
        else:
            raise AssertionError(f"accepted fractional integer {value!r}")


def test_settings_rejects_invalid_trusted_cidr():
    try:
        Settings(trusted_cidrs="192.0.2.0/24,not-a-cidr")
    except ValidationError as exc:
        assert "SCRIBE_TRUSTED_CIDRS contains invalid CIDR" in str(exc)
    else:
        raise AssertionError("accepted malformed trusted CIDR config")


def test_rotate_token_endpoint_requires_operator_auth_from_external_ip(monkeypatch):
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "machine_bearer_token", MACHINE_TOKEN)
    client = TestClient(app, client=EXTERNAL_CLIENT)
    resp = client.post("/api/config/rotate-token", headers={"Authorization": "Bearer wrong"})
    assert resp.status_code == 401


def test_openapi_includes_config_endpoints():
    client = TestClient(app)
    paths = client.get("/openapi.json").json()["paths"]
    assert "/api/config" in paths
    assert "/api/config/rotate-token" in paths


def test_prompt_version_is_not_exposed_as_dead_runtime_config():
    assert "prompt_template_active_version" not in RUNTIME_CONFIG


def test_lan_youtube_cookies_flag_default_off_and_mutable():
    # Default off so multi-user/public deployments keep #308's strict gate.
    assert Settings.model_fields["lan_youtube_cookies_enabled"].default is False
    spec = RUNTIME_CONFIG["lan_youtube_cookies_enabled"]
    assert spec.kind == "bool"
    assert spec.mutable is True
    assert parse_runtime_config_value("lan_youtube_cookies_enabled", "true") is True
    assert parse_runtime_config_value("lan_youtube_cookies_enabled", "off") is False
