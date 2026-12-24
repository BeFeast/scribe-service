"""Shared pytest fixtures.

Most tests are pure-function and need nothing here. The `db_session` fixture
opens a SQLAlchemy session against `SCRIBE_TEST_DATABASE_URL` and is skipped
unless that env is set — local devs run pure tests by default; CI sets the
URL to a postgres service container.
"""
from __future__ import annotations

import os
import shutil
import urllib.error

import pytest


def pytest_configure(config):
    """Fail instead of skipping the real-media tests where FFmpeg is mandatory (CI)."""
    if os.environ.get("SCRIBE_TEST_REQUIRE_FFMPEG") != "1":
        return
    missing = [name for name in ("ffmpeg", "ffprobe") if shutil.which(name) is None]
    if missing:
        raise pytest.UsageError(
            f"SCRIBE_TEST_REQUIRE_FFMPEG=1 but not on PATH: {', '.join(missing)}"
        )


@pytest.fixture(autouse=True)
def auth_policy_defaults(monkeypatch):
    from scribe.config import settings

    monkeypatch.setattr(settings, "trusted_cidrs", "127.0.0.0/8,::1/128")
    monkeypatch.setattr(settings, "trusted_proxies", "")
    monkeypatch.setattr(settings, "machine_bearer_token", "")
    monkeypatch.setattr(settings, "app_start_workers", False)
    # Gated-video LAN opt-in is off by default (#405) so the strict #308 owner
    # gate is the baseline; tests that exercise the LAN path enable it locally.
    monkeypatch.setattr(settings, "lan_youtube_cookies_enabled", False)

    # The machine-bearer rotation state is cached in-process; bust it before
    # every test so a prior test's rotation cannot leak into the next one.
    try:
        from scribe.api.tokens import bust_machine_bearer_cache

        bust_machine_bearer_cache()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def close_http_errors(monkeypatch):
    """Close every `urllib.error.HTTPError` a test creates.

    An HTTPError wraps a file object (an empty BytesIO when `fp` is None), and
    since Python 3.12 dropping it unclosed emits `ResourceWarning: Implicitly
    cleaning up <HTTPError ...>` under `-W default`. Tests build these errors
    and raise them into code that only reads `code`/body, so the test side owns
    closing them. Holding a reference until teardown also keeps the warning from
    firing mid-test and being attributed to an unrelated test.
    """
    created: list[urllib.error.HTTPError] = []
    original_init = urllib.error.HTTPError.__init__

    def tracking_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(urllib.error.HTTPError, "__init__", tracking_init)
    yield
    for err in created:
        err.close()


@pytest.fixture(scope="session")
def test_database_url() -> str:
    url = os.environ.get("SCRIBE_TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.skip("SCRIBE_TEST_DATABASE_URL not set — DB tests skipped")
    return url


@pytest.fixture(scope="session")
def engine(test_database_url):
    from sqlalchemy import create_engine

    from scribe.db.models import Base

    eng = create_engine(test_database_url, future=True)
    Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
    yield eng
    Base.metadata.drop_all(eng)
    eng.dispose()


@pytest.fixture()
def db_session(engine):
    from sqlalchemy.orm import sessionmaker

    SessionLocal = sessionmaker(engine, autoflush=False, autocommit=False, future=True)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        session.close()
