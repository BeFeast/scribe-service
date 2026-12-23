"""Tests for scribe.worker.download_canary."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from scribe.db.models import AppConfig
from scribe.obs import metrics
from scribe.pipeline.downloader import DownloadError, DownloadResult
from scribe.worker import download_canary


@pytest.fixture(autouse=True)
def state_db(monkeypatch, tmp_path: Path):
    """File-backed SQLite with only `app_config`: the state outlives a session."""
    engine = create_engine(f"sqlite:///{tmp_path / 'state.db'}")
    AppConfig.__table__.create(engine)
    factory = sessionmaker(engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(download_canary, "SessionLocal", factory)
    yield factory
    engine.dispose()


@pytest.fixture()
def canary(monkeypatch):
    """Drive the canary red/green on a fake clock; returns the captured alerts."""

    class _Clock(datetime):
        current = datetime(2026, 1, 1, 6, 40, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    class _Canary:
        def __init__(self) -> None:
            self.alerts: list[str] = []
            self.delivered = True

        def send(self, text: str) -> bool:
            self.alerts.append(text)
            return self.delivered

        def advance(self, **delta) -> None:
            _Clock.current += timedelta(**delta)

        def red(self) -> None:
            def boom(url, dest_dir, **_kw):
                raise DownloadError("LOGIN_REQUIRED")

            monkeypatch.setattr(download_canary, "download_audio", boom)
            assert download_canary.run_download_canary("https://example/") is False

        def green(self) -> None:
            def ok(url, dest_dir, **_kw):
                audio = Path(dest_dir) / "audio.m4a"
                audio.write_bytes(b"xx")
                return DownloadResult(
                    audio_path=audio, title="t", video_id="v", duration_seconds=1
                )

            monkeypatch.setattr(download_canary, "download_audio", ok)
            assert download_canary.run_download_canary("https://example/") is True

    driver = _Canary()
    monkeypatch.setattr(download_canary, "datetime", _Clock)
    monkeypatch.setattr(download_canary, "send_admin_alert", driver.send)
    return driver


def _gauge(g) -> float:
    return metrics.gauge_value(g)


def _reset_metrics() -> None:
    metrics.download_canary_status.set(-1)
    metrics.download_canary_last_success_timestamp.set(-1)


def test_run_download_canary_marks_green_on_success(monkeypatch, tmp_path: Path):
    _reset_metrics()
    audio = tmp_path / "audio.m4a"
    audio.write_bytes(b"xx")

    def fake_download(url, dest_dir, **_kw):
        # The canary uses a fresh TemporaryDirectory; mimic that contract by
        # writing into whatever dest_dir the caller supplied.
        target = Path(dest_dir) / "audio.m4a"
        target.write_bytes(b"xx")
        return DownloadResult(
            audio_path=target,
            title="Me at the zoo",
            video_id="jNQXAC9IVRw",
            duration_seconds=19,
        )

    monkeypatch.setattr(download_canary, "download_audio", fake_download)
    with patch.object(download_canary, "send_admin_alert") as alert:
        assert download_canary.run_download_canary("https://example/") is True
        alert.assert_not_called()
    assert _gauge(metrics.download_canary_status) == 1
    assert _gauge(metrics.download_canary_last_success_timestamp) > 0


def test_run_download_canary_marks_red_and_alerts_on_download_error(monkeypatch):
    _reset_metrics()

    def boom(url, dest_dir, **_kw):
        raise DownloadError("LOGIN_REQUIRED: Sign in to confirm you're not a bot")

    monkeypatch.setattr(download_canary, "download_audio", boom)
    with patch.object(download_canary, "send_admin_alert", return_value=True) as alert:
        assert download_canary.run_download_canary("https://example/") is False
        alert.assert_called_once()
        sent = alert.call_args.args[0]
        assert "RED" in sent
        assert "LOGIN_REQUIRED" in sent
        # Runbook link is included so the on-call doesn't need to remember it.
        assert "runbook" in sent.lower()
    assert _gauge(metrics.download_canary_status) == 0


def test_run_download_canary_treats_empty_file_as_failure(monkeypatch, tmp_path: Path):
    _reset_metrics()

    def fake_download(url, dest_dir, **_kw):
        target = Path(dest_dir) / "audio.m4a"
        target.write_bytes(b"")  # zero-byte file
        return DownloadResult(
            audio_path=target,
            title="t",
            video_id="v",
            duration_seconds=1,
        )

    monkeypatch.setattr(download_canary, "download_audio", fake_download)
    with patch.object(download_canary, "send_admin_alert", return_value=True) as alert:
        assert download_canary.run_download_canary("https://example/") is False
        alert.assert_called_once()
    assert _gauge(metrics.download_canary_status) == 0


def test_run_download_canary_swallows_unexpected_errors(monkeypatch):
    _reset_metrics()

    def boom(url, dest_dir, **_kw):
        raise RuntimeError("subprocess vanished")

    monkeypatch.setattr(download_canary, "download_audio", boom)
    with patch.object(download_canary, "send_admin_alert", return_value=True) as alert:
        # Must not raise — a broken canary must never crash the worker process.
        assert download_canary.run_download_canary("https://example/") is False
        alert.assert_called_once()
    assert _gauge(metrics.download_canary_status) == 0


def test_run_download_canary_skips_empty_url(monkeypatch):
    _reset_metrics()
    monkeypatch.setattr(download_canary.settings, "download_canary_url", "")
    with patch.object(download_canary, "send_admin_alert") as alert:
        assert download_canary.run_download_canary() is False
        alert.assert_not_called()
    # Status stays at -1 (never-run) when there is no url to probe.
    assert _gauge(metrics.download_canary_status) == -1


def test_ytdlp_version_age_days_parses_date_versions():
    from datetime import date

    from scribe.worker.download_canary import ytdlp_version_age_days

    assert ytdlp_version_age_days("2026.08.19", today=date(2026, 12, 2)) == 105
    assert ytdlp_version_age_days("2026.11.23.1", today=date(2026, 12, 2)) == 9
    assert ytdlp_version_age_days("nightly", today=date(2026, 12, 2)) is None


def test_next_canary_delay_rechecks_once_after_red(monkeypatch):
    from scribe.config import settings

    monkeypatch.setattr(settings, "download_canary_interval_seconds", 86_400)
    monkeypatch.setattr(settings, "download_canary_recheck_after_red_seconds", 3_600)
    nxt = download_canary.next_canary_delay

    assert nxt(True, was_recheck=False) == (86_400, False)
    # First red: one early recheck instead of a full day of a red gauge.
    assert nxt(False, was_recheck=False) == (3_600, True)
    # Red recheck: back to the normal cadence (at most two alerts per cycle).
    assert nxt(False, was_recheck=True) == (86_400, False)
    assert nxt(True, was_recheck=True) == (86_400, False)


def test_next_canary_delay_recheck_disabled_and_clamped(monkeypatch):
    from scribe.config import settings

    monkeypatch.setattr(settings, "download_canary_interval_seconds", 86_400)
    monkeypatch.setattr(settings, "download_canary_recheck_after_red_seconds", 0)
    assert download_canary.next_canary_delay(False, was_recheck=False) == (86_400, False)

    monkeypatch.setattr(settings, "download_canary_recheck_after_red_seconds", 5)
    assert download_canary.next_canary_delay(False, was_recheck=False) == (60, True)

    # Never later than the normal cadence.
    monkeypatch.setattr(settings, "download_canary_interval_seconds", 600)
    monkeypatch.setattr(settings, "download_canary_recheck_after_red_seconds", 7_200)
    assert download_canary.next_canary_delay(False, was_recheck=False) == (600, True)


def test_canary_loop_rechecks_after_red(monkeypatch):
    import asyncio

    from scribe.config import settings

    monkeypatch.setattr(settings, "download_canary_enabled", True)
    monkeypatch.setattr(settings, "download_canary_initial_delay_seconds", 0)
    monkeypatch.setattr(settings, "download_canary_interval_seconds", 86_400)
    monkeypatch.setattr(settings, "download_canary_recheck_after_red_seconds", 3_600)
    results = iter([False, False, True])
    freshness_calls: list[int] = []
    sleeps: list[float] = []

    monkeypatch.setattr(download_canary, "run_download_canary", lambda: next(results))
    monkeypatch.setattr(
        download_canary, "check_ytdlp_freshness", lambda: freshness_calls.append(1)
    )

    async def fake_sleep(delay):
        sleeps.append(delay)
        if len(sleeps) >= 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(download_canary.asyncio, "sleep", fake_sleep)
    try:
        asyncio.run(download_canary.run_download_canary_loop())
    except asyncio.CancelledError:
        pass
    assert sleeps == [3_600, 86_400, 86_400]
    # The staleness alert is not repeated on the early recheck.
    assert len(freshness_calls) == 2


def test_green_after_alerted_red_sends_one_recovery_since_first_red(canary, state_db):
    canary.red()
    canary.advance(hours=1, minutes=1)
    canary.red()
    assert len(canary.alerts) == 2
    # Nothing about the episode lives in the process: it is all in the database.
    with state_db() as session:
        assert session.get(AppConfig, download_canary.RED_EPISODE_KEY) is not None

    canary.advance(hours=2, minutes=10)
    canary.green()
    assert len(canary.alerts) == 3
    assert "recovered" in canary.alerts[2]
    assert "red for: 3h 11m (since 2026-01-01 06:40 UTC)" in canary.alerts[2]

    canary.green()
    assert len(canary.alerts) == 3


def test_red_episode_survives_a_process_restart(canary, state_db):
    with state_db() as session:  # written by the previous process
        session.add(
            AppConfig(
                key=download_canary.RED_EPISODE_KEY,
                value='{"since": "2025-12-30T05:40:00+00:00", "alerted": true}',
            )
        )
        session.commit()
    canary.green()
    assert len(canary.alerts) == 1
    assert "red for: 2d 1h 0m" in canary.alerts[0]


def test_green_without_red_sends_nothing(canary):
    canary.green()
    canary.green()
    assert canary.alerts == []


def test_undelivered_red_alert_gets_no_recovery(canary):
    canary.delivered = False
    canary.red()
    canary.delivered = True
    canary.green()
    assert len(canary.alerts) == 1  # only the RED attempt


def test_recovery_counts_from_first_red_even_if_only_a_later_alert_was_delivered(canary):
    canary.delivered = False
    canary.red()
    canary.advance(hours=1)
    canary.delivered = True
    canary.red()
    canary.advance(hours=1)
    canary.delivered = False
    canary.red()  # a later undelivered alert does not undo the delivered one
    canary.delivered = True
    canary.green()
    assert "red for: 2h 0m" in canary.alerts[-1]


def test_new_episode_after_recovery_starts_its_own_clock(canary):
    canary.red()
    canary.advance(hours=5)
    canary.green()
    canary.advance(hours=5)
    canary.red()
    canary.advance(minutes=30)
    canary.green()
    assert len(canary.alerts) == 4
    assert "red for: 30m" in canary.alerts[3]


@pytest.mark.parametrize("raw", ["not json", "[]", "{}", '{"since": 5, "alerted": true}'])
def test_unreadable_episode_state_is_dropped(canary, state_db, raw):
    with state_db() as session:
        session.add(AppConfig(key=download_canary.RED_EPISODE_KEY, value=raw))
        session.commit()
    canary.green()
    assert canary.alerts == []
    with state_db() as session:
        assert session.get(AppConfig, download_canary.RED_EPISODE_KEY) is None


def test_database_outage_never_raises_and_still_alerts_red(canary, monkeypatch):
    def down():
        raise RuntimeError("database is down")

    monkeypatch.setattr(download_canary, "SessionLocal", down)
    canary.red()
    canary.green()
    assert len(canary.alerts) == 1
    assert "RED" in canary.alerts[0]


def test_red_episode_round_trip_on_postgres(canary, engine, monkeypatch):
    """Row lock and DELETE ... RETURNING on the production database engine."""
    factory = sessionmaker(engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(download_canary, "SessionLocal", factory)
    try:
        canary.red()
        canary.advance(hours=1)
        canary.red()
        canary.advance(hours=1)
        canary.green()
        canary.green()
        assert len(canary.alerts) == 3
        assert "red for: 2h 0m" in canary.alerts[2]
    finally:
        with factory() as session:
            row = session.get(AppConfig, download_canary.RED_EPISODE_KEY)
            if row is not None:
                session.delete(row)
                session.commit()


def test_concurrent_first_red_insert_merges_into_the_episode(state_db, monkeypatch):
    """A first RED that loses the insert race retries and merges, keeping the first RED time."""
    first = datetime(2026, 1, 1, 6, 40, tzinfo=UTC)
    real = download_canary._store_red_episode
    calls = {"n": 0}

    def racing(red_at, *, alerted):
        calls["n"] += 1
        if calls["n"] == 1:
            # The other runner commits its row between our lookup and our
            # insert, so our insert hits the primary key.
            real(first, alerted=False)
            raise IntegrityError("INSERT INTO app_config", {}, Exception("duplicate key"))
        return real(red_at, alerted=alerted)

    monkeypatch.setattr(download_canary, "_store_red_episode", racing)
    download_canary._record_red_episode(first + timedelta(seconds=5), alerted=True)

    assert calls["n"] == 2
    with state_db() as session:
        row = session.get(AppConfig, download_canary.RED_EPISODE_KEY)
        since, alerted = download_canary._parse_red_episode(row.value)[:2]
    assert since == first
    assert alerted is True
