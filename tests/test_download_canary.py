"""Tests for scribe.worker.download_canary."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from scribe.obs import metrics
from scribe.pipeline.downloader import DownloadError, DownloadResult
from scribe.worker import download_canary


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
