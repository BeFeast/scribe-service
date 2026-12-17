"""Nightly yt-dlp download canary.

Exercises the real download path (metadata + audio stream) against a known
stable public video on a fixed cadence. Updates Prometheus gauges and fires
an admin Telegram alert when the canary goes red so we get an early signal
when a yt-dlp release or a YouTube-side change breaks the pinned downloader.

Runbook (linked from the alert text):
docs/runbooks/download-canary.md
"""
from __future__ import annotations

import asyncio
import logging
import tempfile
import time
from datetime import UTC, date, datetime
from pathlib import Path

from scribe.alerts import send_admin_alert
from scribe.config import settings
from scribe.obs import metrics
from scribe.pipeline.downloader import DownloadError, download_audio

log = logging.getLogger("scribe.worker.download_canary")


# Installed yt-dlp older than this gets a one-line admin alert per canary run.
YTDLP_STALE_DAYS = 45


def ytdlp_version_age_days(version: str | None = None, *, today: date | None = None) -> int | None:
    """Days since the installed yt-dlp release (versions are ``YYYY.MM.DD[.N]``)."""
    if version is None:
        try:
            from yt_dlp.version import __version__ as version
        except Exception:  # noqa: BLE001 — yt-dlp missing is reported elsewhere
            return None
    try:
        year, month, day = (int(part) for part in version.split(".")[:3])
        released = date(year, month, day)
    except (TypeError, ValueError):
        return None
    return ((today or datetime.now(UTC).date()) - released).days


def check_ytdlp_freshness() -> int | None:
    """Publish the yt-dlp age gauge; warn and alert when the pin is stale."""
    age = ytdlp_version_age_days()
    if age is None:
        return None
    metrics.ytdlp_version_age_days.set(age)
    if age > YTDLP_STALE_DAYS:
        log.warning("yt-dlp is stale", extra={"ytdlp_age_days": age})
        send_admin_alert(
            f"scribe: installed yt-dlp is {age} days old (>{YTDLP_STALE_DAYS}); "
            "merge the weekly yt-dlp bump PR and redeploy before YouTube breaks downloads\n"
        )
    return age


def run_download_canary(url: str | None = None) -> bool:
    """Run one canary download. Returns True on success, False on failure.

    Never raises — a broken canary path must not crash the process. All
    Prometheus + alert side effects happen here so callers (the loop, an
    on-demand ops endpoint, a test) get identical behaviour.
    """
    target = (url or settings.download_canary_url).strip()
    if not target:
        log.warning("download canary skipped: empty url")
        return False

    with tempfile.TemporaryDirectory(prefix="scribe-canary-") as tmp:
        try:
            result = download_audio(
                target,
                Path(tmp),
                pot_base_url=settings.bgutil_pot_base_url or None,
            )
        except DownloadError as exc:
            _record_failure(target, f"[{exc.reason}] {exc}")
            return False
        except Exception as exc:  # defensive — unexpected subprocess/IO failures
            _record_failure(target, f"unexpected error: {exc}")
            return False

        if not result.audio_path.is_file() or result.audio_path.stat().st_size <= 0:
            _record_failure(target, "yt-dlp returned an empty/missing audio file")
            return False

    metrics.download_canary_runs_total.labels(outcome="ok").inc()
    metrics.download_canary_status.set(1)
    metrics.download_canary_last_success_timestamp.set(time.time())
    log.info("download canary green", extra={"canary_url": target, "title": result.title})
    return True


def _record_failure(url: str, detail: str) -> None:
    metrics.download_canary_runs_total.labels(outcome="fail").inc()
    metrics.download_canary_status.set(0)
    log.error("download canary RED", extra={"canary_url": url, "detail": detail[:500]})
    runbook = settings.download_canary_runbook_url.strip()
    alert = (
        "scribe yt-dlp download canary RED\n"
        f"url: {url}\n"
        f"error: {detail[:500]}\n"
    )
    if runbook:
        alert += f"runbook: {runbook}\n"
    send_admin_alert(alert)


def next_canary_delay(ok: bool, *, was_recheck: bool) -> tuple[int, bool]:
    """Seconds until the next canary run and whether that run is a recheck.

    A red run that was not itself a recheck schedules one early recheck
    (``download_canary_recheck_after_red_seconds``), so a transient bot wall
    clears within the hour instead of holding the gauge red for a whole
    interval. Everything else waits the normal interval.
    """
    interval = max(60, settings.download_canary_interval_seconds)
    recheck = settings.download_canary_recheck_after_red_seconds
    if not ok and not was_recheck and recheck > 0:
        return min(interval, max(60, recheck)), True
    return interval, False


async def run_download_canary_loop() -> None:
    """Periodic canary loop. Started from the FastAPI lifespan."""
    if not settings.download_canary_enabled:
        log.info("download canary disabled (SCRIBE_DOWNLOAD_CANARY_ENABLED=false)")
        return
    initial_delay = max(0, settings.download_canary_initial_delay_seconds)
    if initial_delay:
        await asyncio.sleep(initial_delay)
    is_recheck = False
    while True:
        ok = False
        try:
            if not is_recheck:
                await asyncio.to_thread(check_ytdlp_freshness)
            ok = await asyncio.to_thread(run_download_canary)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("download canary iteration crashed")
        delay, is_recheck = next_canary_delay(ok, was_recheck=is_recheck)
        if is_recheck:
            log.info("download canary recheck scheduled", extra={"delay_seconds": delay})
        await asyncio.sleep(delay)
