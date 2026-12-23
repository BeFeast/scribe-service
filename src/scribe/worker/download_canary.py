"""Nightly yt-dlp download canary.

Exercises the real download path (metadata + audio stream) against a known
stable public video on a fixed cadence. Updates Prometheus gauges and fires
an admin Telegram alert when the canary goes red so we get an early signal
when a yt-dlp release or a YouTube-side change breaks the pinned downloader.
The first green run after an alerted red sends one recovery alert (#576).

Runbook (linked from the alert text):
docs/runbooks/download-canary.md
"""
from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import time
from datetime import UTC, date, datetime
from pathlib import Path

from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError

from scribe.alerts import send_admin_alert
from scribe.config import settings
from scribe.db.models import AppConfig
from scribe.db.session import SessionLocal
from scribe.obs import metrics
from scribe.pipeline.downloader import DownloadError, download_audio

log = logging.getLogger("scribe.worker.download_canary")


# Installed yt-dlp older than this gets a one-line admin alert per canary run.
YTDLP_STALE_DAYS = 45

# `app_config` row holding the open RED episode, so a restart between RED and
# green keeps the recovery alert. Not a runtime setting: the settings overlay
# ignores keys outside RUNTIME_CONFIG. Value: {"since": ISO-8601, "alerted": bool}.
RED_EPISODE_KEY = "download_canary_red_episode"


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
    _close_red_episode(target)
    return True


def _record_failure(url: str, detail: str) -> None:
    red_at = datetime.now(UTC)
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
    # Alert first: a database outage must not hold back the RED alert.
    alerted = send_admin_alert(alert)
    _record_red_episode(red_at, alerted=alerted)


def _parse_red_episode(raw: str) -> tuple[datetime, bool] | None:
    """(first RED time, whether any RED alert was delivered), None if unreadable."""
    try:
        value = json.loads(raw)
        since = datetime.fromisoformat(value["since"])
        return (since if since.tzinfo else since.replace(tzinfo=UTC)), value["alerted"] is True
    except (KeyError, TypeError, ValueError):
        log.warning("download canary: unreadable red episode state")
        return None


def _record_red_episode(red_at: datetime, *, alerted: bool) -> None:
    """Open the RED episode, or extend it keeping its first RED time. Never raises."""
    try:
        # Two first REDs can race to insert the row (scheduled loop vs a manual
        # run). The loser gets a primary-key IntegrityError; on the retry the
        # row exists, so it takes the row lock and merges into the episode.
        for attempt in range(2):
            try:
                _store_red_episode(red_at, alerted=alerted)
                return
            except IntegrityError:
                if attempt:
                    raise
    except Exception:  # noqa: BLE001 — the canary must never raise
        log.exception("download canary: could not store the red episode")


def _store_red_episode(red_at: datetime, *, alerted: bool) -> None:
    with SessionLocal() as session:
        row = session.get(AppConfig, RED_EPISODE_KEY, with_for_update=True)
        previous = _parse_red_episode(row.value) if row is not None else None
        if previous is not None:
            red_at, alerted = previous[0], previous[1] or alerted
        value = json.dumps({"since": red_at.isoformat(), "alerted": alerted})
        if row is None:
            session.add(AppConfig(key=RED_EPISODE_KEY, value=value))
        else:
            row.value = value
        session.commit()


def _close_red_episode(url: str) -> None:
    """End the RED episode, if any, and send its one recovery alert. Never raises.

    The row is deleted and committed before sending, so neither a repeated
    green, a crash nor a concurrent manual run can send a second message.
    """
    try:
        with SessionLocal() as session:
            raw = session.execute(
                delete(AppConfig)
                .where(AppConfig.key == RED_EPISODE_KEY)
                .returning(AppConfig.value)
            ).scalar_one_or_none()
            session.commit()
        episode = _parse_red_episode(raw) if raw is not None else None
        if episode is None or not episode[1]:
            return
        since = episode[0]
        send_admin_alert(
            "scribe yt-dlp download canary recovered (green)\n"
            f"url: {url}\n"
            f"red for: {_format_duration((datetime.now(UTC) - since).total_seconds())} "
            f"(since {since.astimezone(UTC):%Y-%m-%d %H:%M} UTC)\n"
        )
    except Exception:  # noqa: BLE001 — the canary must never raise
        log.exception("download canary: recovery alert failed")


def _format_duration(seconds: float) -> str:
    minutes = max(0, int(seconds)) // 60
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m" if minutes else "<1m"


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
