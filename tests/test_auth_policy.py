"""Auth policy tests for protected write/operator routes."""

from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from scribe.api import auth as auth_module
from scribe.api import routes as routes_module
from scribe.config import settings
from scribe.main import app

MACHINE_TOKEN = "machine-test-token"


def _request(peer: str, xff: str | list[str] | None = None) -> Request:
    """A bare request from ``peer``; ``xff`` as a list sends one
    X-Forwarded-For header line per item."""
    lines = [] if xff is None else [xff] if isinstance(xff, str) else xff
    headers = [(b"x-forwarded-for", line.encode()) for line in lines]
    return Request({"type": "http", "headers": headers, "client": (peer, 50000)})


def _external_client(headers: dict[str, str] | None = None) -> TestClient:
    return TestClient(app, headers=headers or {}, client=("203.0.113.10", 50000))


def test_auth_config_remains_public_from_external_ip(monkeypatch):
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "machine_bearer_token", MACHINE_TOKEN)
    client = _external_client()

    config = client.get("/api/auth/config")

    assert config.status_code == 200


@pytest.mark.parametrize(
    "path",
    [
        "/api/config",
        "/api/prompts",
        "/api/prompts/v1",
        "/api/library",
        "/api/jobs/active",
        "/api/jobs/recent-failures",
        "/api/ops",
        "/admin/backup-status",
        "/admin/daily-report",
        "/jobs/1",
        "/transcripts",
        "/transcripts/1",
        "/transcripts/1/summary.md",
        "/transcripts/1/transcript.md",
    ],
)
def test_external_unauthenticated_app_reads_are_401(monkeypatch, path):
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "machine_bearer_token", MACHINE_TOKEN)
    resp = _external_client().get(path)

    assert resp.status_code == 401


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("post", "/jobs", {"json": {"url": "https://youtu.be/dQw4w9WgXcQ"}}),
        ("post", "/api/config", {"json": {"daily_spend_cap_usd": 1.0}}),
        ("post", "/api/prompts/active", {"json": {"version": "v1"}}),
        ("post", "/admin/jobs/1/cancel", {}),
        ("post", "/admin/jobs/1/retry", {}),
        ("delete", "/admin/jobs/1", {}),
        ("delete", "/admin/transcripts/1", {}),
        ("post", "/transcripts/1/resummarize", {"headers": {"Accept": "application/json"}}),
    ],
)
def test_external_unauthenticated_writes_are_401(monkeypatch, method, path, kwargs):
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "machine_bearer_token", MACHINE_TOKEN)
    resp = getattr(_external_client(), method)(path, **kwargs)

    assert resp.status_code == 401


def test_trusted_cidr_write_is_allowed_without_bearer(monkeypatch):
    monkeypatch.setattr(settings, "trusted_cidrs", "203.0.113.0/24")
    monkeypatch.setattr(settings, "machine_bearer_token", MACHINE_TOKEN)
    resp = _external_client().post("/api/prompts/active", json={"version": "not-a-version"})

    assert resp.status_code == 422


def test_trusted_lan_cannot_mint_user_scoped_extension_token(monkeypatch):
    class UntouchedSession:
        def __getattr__(self, name):
            raise AssertionError(f"database must not be touched: {name}")

    monkeypatch.setattr(settings, "trusted_cidrs", "203.0.113.0/24")
    monkeypatch.setattr(settings, "auth_test_mode", False)
    app.dependency_overrides[routes_module.get_session] = lambda: UntouchedSession()
    try:
        resp = _external_client().post(
            "/api/auth/extension-token",
            json={"label": "Chrome"},
        )
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)

    assert resp.status_code == 403
    assert resp.json()["detail"] == "extension tokens require a signed-in Scribe user"


def test_machine_bearer_write_is_allowed(monkeypatch):
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "machine_bearer_token", MACHINE_TOKEN)
    resp = _external_client({"Authorization": f"Bearer {MACHINE_TOKEN}"}).post(
        "/api/prompts/active",
        json={"version": "not-a-version"},
    )

    assert resp.status_code == 422


def test_bad_machine_bearer_is_401(monkeypatch):
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "machine_bearer_token", MACHINE_TOKEN)
    resp = _external_client({"Authorization": "Bearer wrong-token"}).post(
        "/jobs",
        json={"url": "https://youtu.be/dQw4w9WgXcQ"},
    )

    assert resp.status_code == 401


def test_malformed_authorization_header_is_401(monkeypatch):
    monkeypatch.setattr(settings, "trusted_cidrs", "203.0.113.0/24")
    monkeypatch.setattr(settings, "machine_bearer_token", MACHINE_TOKEN)
    resp = _external_client({"Authorization": "Bearer"}).post(
        "/jobs",
        json={"url": "https://youtu.be/dQw4w9WgXcQ"},
    )

    assert resp.status_code == 401


def test_trusted_proxy_xff_drives_cidr_auth(monkeypatch):
    """#348: with a configured trusted proxy, X-Forwarded-For resolves the
    real client IP, so a client on the trusted LAN is allowed while a client
    outside it is not."""
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "trusted_proxies", "198.51.100.0/30")
    monkeypatch.setattr(settings, "machine_bearer_token", MACHINE_TOKEN)
    # Peer is a trusted proxy; XFF claims a client on the trusted LAN.
    inside = TestClient(app, client=("198.51.100.1", 50000)).post(
        "/api/prompts/active",
        json={"version": "not-a-version"},
        headers={"x-forwarded-for": "192.0.2.5"},
    )
    assert inside.status_code == 422  # trusted -> reached validation

    # Same proxy peer, but XFF client is outside the trusted CIDR.
    outside = TestClient(app, client=("198.51.100.1", 50000)).post(
        "/api/prompts/active",
        json={"version": "v1"},
        headers={"x-forwarded-for": "203.0.113.10"},
    )
    assert outside.status_code == 401


def test_trusted_proxy_walks_past_spoofed_leftmost(monkeypatch):
    """#348: XFF is walked right-to-left skipping trusted proxies, so a client
    cannot gain trust by prepending a fake trusted-LAN entry."""
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "trusted_proxies", "198.51.100.0/30")
    monkeypatch.setattr(settings, "machine_bearer_token", MACHINE_TOKEN)
    # Spoofed leftmost LAN IP, but the rightmost non-trusted hop is external.
    resp = TestClient(app, client=("198.51.100.1", 50000)).post(
        "/api/prompts/active",
        json={"version": "v1"},
        headers={"x-forwarded-for": "192.0.2.5, 203.0.113.10"},
    )
    assert resp.status_code == 401


def test_spoofed_xff_from_trusted_peer_without_proxies_is_not_lan(monkeypatch):
    """A reverse proxy or tunnel on a trusted address, not declared in
    trusted_proxies, forwards an internet client that put a trusted-LAN IP in
    X-Forwarded-For. The header must not be honoured, and the forwarded
    request must not inherit the proxy's trusted peer address either."""
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "trusted_proxies", "")
    monkeypatch.setattr(settings, "machine_bearer_token", MACHINE_TOKEN)
    proxy_peer = TestClient(app, client=("192.0.2.9", 50000))
    for xff in ("192.0.2.5", "192.0.2.5, 203.0.113.10", "203.0.113.10"):
        resp = proxy_peer.post(
            "/api/prompts/active",
            json={"version": "v1"},
            headers={"x-forwarded-for": xff},
        )
        assert resp.status_code == 401, xff

    # The same trusted peer without X-Forwarded-For is a direct LAN client.
    direct = proxy_peer.post("/api/prompts/active", json={"version": "not-a-version"})
    assert direct.status_code == 422


def test_client_ip_without_proxies_is_peer_even_from_trusted_peer(monkeypatch):
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "trusted_proxies", "")
    request = _request("192.0.2.9", "192.0.2.5, 203.0.113.10")
    assert auth_module._client_ip(request) == "192.0.2.9"
    assert auth_module.is_trusted_lan_request(request) is False
    assert auth_module.lan_request_proxy_safe(request) is False


def test_client_ip_with_proxies_uses_rightmost_non_proxy(monkeypatch):
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "trusted_proxies", "198.51.100.0/30")
    # Leftmost entry is spoofed by the client; the proxy chain is skipped.
    request = _request("198.51.100.1", "192.0.2.5, 203.0.113.10, 198.51.100.2")
    assert auth_module._client_ip(request) == "203.0.113.10"
    assert auth_module.is_trusted_lan_request(request) is False

    honest = _request("198.51.100.1", "192.0.2.5, 198.51.100.2")
    assert auth_module._client_ip(honest) == "192.0.2.5"
    assert auth_module.is_trusted_lan_request(honest) is True


def test_proxy_warning_when_cidrs_customised_without_proxies(monkeypatch, caplog):
    monkeypatch.setattr(auth_module, "_PROXY_WARNING_EMITTED", False)
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "trusted_proxies", "")
    caplog.set_level(logging.WARNING, logger="scribe.api.auth")

    assert auth_module.warn_if_proxy_undeclared() is True
    assert auth_module.warn_if_proxy_undeclared() is False  # once per process
    warnings = [r for r in caplog.records if "SCRIBE_TRUSTED_PROXIES" in r.getMessage()]
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING


def test_no_proxy_warning_for_default_cidrs_or_declared_proxies(monkeypatch):
    monkeypatch.setattr(auth_module, "_PROXY_WARNING_EMITTED", False)
    monkeypatch.setattr(settings, "trusted_cidrs", "::1/128, 127.0.0.0/8")
    monkeypatch.setattr(settings, "trusted_proxies", "")
    assert auth_module.warn_if_proxy_undeclared() is False

    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "trusted_proxies", "198.51.100.0/30")
    assert auth_module.warn_if_proxy_undeclared() is False


def test_no_trusted_proxy_config_ignores_xff(monkeypatch):
    """#348: without trusted_proxies, XFF is not honoured even if the peer is
    a plausible proxy address — the safe default."""
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "trusted_proxies", "")
    monkeypatch.setattr(settings, "machine_bearer_token", MACHINE_TOKEN)
    resp = TestClient(app, client=("198.51.100.1", 50000)).post(
        "/api/prompts/active",
        json={"version": "v1"},
        headers={"x-forwarded-for": "192.0.2.5"},
    )
    assert resp.status_code == 401


def test_untrusted_peer_with_trusted_proxies_ignores_xff(monkeypatch):
    """#348: if the immediate peer is not a configured proxy, XFF is ignored
    even with trusted_proxies set, so a direct external client cannot spoof."""
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "trusted_proxies", "198.51.100.0/30")
    monkeypatch.setattr(settings, "machine_bearer_token", MACHINE_TOKEN)
    resp = TestClient(app, client=("198.51.100.7", 50000)).post(
        "/api/prompts/active",
        json={"version": "v1"},
        headers={"x-forwarded-for": "192.0.2.5"},
    )
    assert resp.status_code == 401


def test_empty_xff_without_proxies_is_not_lan(monkeypatch):
    """Presence, not value, flags an undeclared proxy: an empty header from a
    trusted peer must not keep trusted-LAN status."""
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "trusted_proxies", "")
    for xff in ("", " ", ","):
        request = _request("192.0.2.9", xff)
        assert auth_module.lan_request_proxy_safe(request) is False, repr(xff)
        assert auth_module.is_trusted_lan_request(request) is False, repr(xff)


def test_comma_only_trusted_proxies_counts_as_undeclared(monkeypatch, caplog):
    """A trusted_proxies value with no parsed entries must not switch the
    undeclared-proxy guard off."""
    monkeypatch.setattr(auth_module, "_PROXY_WARNING_EMITTED", False)
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "trusted_proxies", " , ,")
    request = _request("192.0.2.9", "192.0.2.5")
    assert auth_module._client_ip(request) == "192.0.2.9"
    assert auth_module.lan_request_proxy_safe(request) is False
    assert auth_module.is_trusted_lan_request(request) is False

    caplog.set_level(logging.WARNING, logger="scribe.api.auth")
    assert auth_module.warn_if_proxy_undeclared() is True


def test_multiple_xff_lines_are_read_in_order(monkeypatch):
    """A proxy may append its own X-Forwarded-For line instead of extending
    the client's. Reading only the first line would return the client's
    spoofed value; all lines form one chain."""
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "trusted_proxies", "198.51.100.0/30")
    request = _request("198.51.100.1", ["192.0.2.5", "203.0.113.10"])
    assert auth_module._client_ip(request) == "203.0.113.10"
    assert auth_module.is_trusted_lan_request(request) is False

    via_two_proxies = _request("198.51.100.1", ["192.0.2.5, 203.0.113.10", "198.51.100.2"])
    assert auth_module._client_ip(via_two_proxies) == "203.0.113.10"

    honest = _request("198.51.100.1", ["192.0.2.5", "198.51.100.2"])
    assert auth_module._client_ip(honest) == "192.0.2.5"
    assert auth_module.is_trusted_lan_request(honest) is True


def test_multiple_xff_lines_through_http_stack(monkeypatch):
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "trusted_proxies", "198.51.100.0/30")
    monkeypatch.setattr(settings, "machine_bearer_token", MACHINE_TOKEN)
    resp = TestClient(app, client=("198.51.100.1", 50000)).post(
        "/api/prompts/active",
        json={"version": "v1"},
        headers=[("x-forwarded-for", "192.0.2.5"), ("x-forwarded-for", "203.0.113.10")],
    )
    assert resp.status_code == 401


@pytest.mark.parametrize(
    "xff",
    [
        "",
        "192.0.2.5,,203.0.113.10",
        "192.0.2.5, ",
        "192.0.2.5:443",
        "[2001:db8::5]:443",
        "unknown",
        "_hidden",
        "testclient",
        "192.0.2.5, 203.0.113.10:8080",
        "fe80::1%eth0",
        "2001:db8::5%25eth0",
        "192.0.2.5, 2001:db8::7%1",
    ],
)
def test_ambiguous_xff_chain_from_declared_proxy_is_unresolved(monkeypatch, xff):
    """Empty, blank or non-IP entries (ports, RFC 7239 tokens, the literal
    TestClient host) make the chain ambiguous: the client is unresolved and
    never trusted, whatever the other entries say."""
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "trusted_proxies", "198.51.100.0/30")
    request = _request("198.51.100.1", xff)
    assert auth_module._client_ip(request) == ""
    assert auth_module.is_trusted_lan_request(request) is False


def test_declared_proxy_without_client_address_is_not_lan(monkeypatch):
    """A declared proxy that forwards no client (no X-Forwarded-For, or a
    chain of proxies only) leaves the client unknown. Even when the proxy
    range overlaps trusted_cidrs, that must not grant trusted-LAN."""
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "trusted_proxies", "192.0.2.0/30")
    for request in (
        _request("192.0.2.1"),
        _request("192.0.2.1", "192.0.2.2"),
        _request("192.0.2.1", ["192.0.2.3", "192.0.2.2"]),
    ):
        assert auth_module._client_ip(request) == ""
        assert auth_module.is_trusted_lan_request(request) is False

    # A real LAN client forwarded by the same proxy is still trusted.
    forwarded = _request("192.0.2.1", "192.0.2.50, 192.0.2.2")
    assert auth_module._client_ip(forwarded) == "192.0.2.50"
    assert auth_module.is_trusted_lan_request(forwarded) is True


def test_undeclared_proxy_in_trusted_cidrs_is_not_lan_when_other_proxies_declared(monkeypatch):
    """trusted_proxies lists one proxy; a second, undeclared proxy sits on a
    trusted address. Its forwarded requests carry X-Forwarded-For, so the
    peer must itself be a declared proxy or the request is not trusted-LAN."""
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "trusted_proxies", "198.51.100.0/30")
    monkeypatch.setattr(settings, "machine_bearer_token", MACHINE_TOKEN)
    for xff in ("192.0.2.5", "203.0.113.10", ""):
        request = _request("192.0.2.9", xff)
        assert auth_module.lan_request_proxy_safe(request) is False, repr(xff)
        assert auth_module.is_trusted_lan_request(request) is False, repr(xff)

    undeclared = TestClient(app, client=("192.0.2.9", 50000))
    resp = undeclared.post(
        "/api/prompts/active",
        json={"version": "v1"},
        headers={"x-forwarded-for": "192.0.2.5"},
    )
    assert resp.status_code == 401

    # The same trusted peer without X-Forwarded-For is a direct LAN client.
    direct = undeclared.post("/api/prompts/active", json={"version": "not-a-version"})
    assert direct.status_code == 422


def test_ipv6_chain_uses_rightmost_non_proxy(monkeypatch):
    monkeypatch.setattr(settings, "trusted_cidrs", "2001:db8:1::/48")
    monkeypatch.setattr(settings, "trusted_proxies", "2001:db8:ff::/48")
    spoofed = _request("2001:db8:ff::1", "2001:db8:1::5, 2001:db8:2::7")
    assert auth_module._client_ip(spoofed) == "2001:db8:2::7"
    assert auth_module.is_trusted_lan_request(spoofed) is False

    honest = _request("2001:db8:ff::1", "2001:db8:1::5, 2001:db8:ff::2")
    assert auth_module._client_ip(honest) == "2001:db8:1::5"
    assert auth_module.is_trusted_lan_request(honest) is True


def test_testclient_host_is_trusted_only_under_pytest(monkeypatch):
    """The literal TestClient peer is a test convenience; outside a pytest
    run it is an unparseable host and never trusted."""
    assert auth_module._is_trusted_host("testclient") is True
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert auth_module._is_trusted_host("testclient") is False
