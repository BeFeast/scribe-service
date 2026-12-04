"""Share-link origin behind a TLS-terminating proxy.

uvicorn runs with --no-proxy-headers, so the request scheme is the plain-http
hop to scribe. When `public_base_url` is still the localhost default, share
links fall back to the request base; X-Forwarded-Proto from a declared proxy
must restore https there, and from anyone else it must be ignored.
"""
from __future__ import annotations

import pytest
from starlette.requests import Request

from scribe.api import auth as auth_module
from scribe.api import routes as routes_module
from scribe.config import settings

PROXY = "198.51.100.1"
LAN_PEER = "192.0.2.9"


def _request(peer: str, headers: list[tuple[str, str]] | None = None) -> Request:
    raw = [(b"host", b"scribe.example")]
    raw += [(k.lower().encode(), v.encode()) for k, v in headers or []]
    return Request(
        {
            "type": "http",
            "scheme": "http",
            "server": ("scribe.example", 80),
            "path": "/api/transcripts/1/share-links",
            "root_path": "",
            "query_string": b"",
            "headers": raw,
            "client": (peer, 50000),
        }
    )


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", routes_module._LOCALHOST_PUBLIC_BASE_URL)
    monkeypatch.setattr(settings, "trusted_cidrs", "192.0.2.0/24")
    monkeypatch.setattr(settings, "trusted_proxies", "198.51.100.0/30")


def test_declared_proxy_https_proto_yields_https_links():
    request = _request(PROXY, [("x-forwarded-proto", "https")])
    assert routes_module._share_base(request) == "https://scribe.example"
    assert routes_module._share_url("tok", request) == "https://scribe.example/share/tok"


def test_declared_proxy_uses_rightmost_proto_value():
    request = _request(PROXY, [("x-forwarded-proto", "http"), ("x-forwarded-proto", "https")])
    assert routes_module._share_base(request) == "https://scribe.example"
    request = _request(PROXY, [("x-forwarded-proto", "http, HTTPS")])
    assert routes_module._share_base(request) == "https://scribe.example"


@pytest.mark.parametrize("proto", ["", "ftp", "https://evil", "javascript", "ws"])
def test_declared_proxy_unknown_proto_is_ignored(proto):
    request = _request(PROXY, [("x-forwarded-proto", proto)])
    assert auth_module.forwarded_proto(request) is None
    assert routes_module._share_base(request) == "http://scribe.example"


@pytest.mark.parametrize("peer", [LAN_PEER, "203.0.113.10"])
def test_undeclared_peer_proto_is_ignored(peer):
    request = _request(peer, [("x-forwarded-proto", "https")])
    assert auth_module.forwarded_proto(request) is None
    assert routes_module._share_base(request) == "http://scribe.example"


def test_proto_ignored_without_declared_proxies(monkeypatch):
    monkeypatch.setattr(settings, "trusted_proxies", "")
    request = _request(PROXY, [("x-forwarded-proto", "https")])
    assert routes_module._share_base(request) == "http://scribe.example"


@pytest.mark.parametrize(
    "peer, headers",
    [
        (PROXY, [("x-forwarded-proto", "http")]),
        (PROXY, [("x-forwarded-proto", "https")]),
        (LAN_PEER, [("x-forwarded-proto", "http")]),
        (LAN_PEER, []),
    ],
)
def test_explicit_public_base_url_always_wins(monkeypatch, peer, headers):
    monkeypatch.setattr(settings, "public_base_url", "https://share.example/")
    request = _request(peer, headers)
    assert routes_module._share_base(request) == "https://share.example"
