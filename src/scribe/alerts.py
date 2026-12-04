"""Operational alerts — optional Telegram channel for operator-visible events.

If SCRIBE_ADMIN_TELEGRAM_BOT_TOKEN + SCRIBE_ADMIN_TELEGRAM_CHAT_ID are both
set, `send_admin_alert(text)` POSTs a short message to that chat. Otherwise it
is a no-op that logs at WARNING. Fire-and-forget from anywhere in the codebase:
it never raises.

A silent channel is visible (#477): one WARNING at startup
(`log_alert_channel_state`), `alerts_configured` in `/healthz`, the
`scribe_alerts_configured` gauge and `scribe_admin_alerts_total{outcome}`.

Alert triggers owned here (#477):
- `observe_job_terminal`: one alert after `alert_job_failure_streak`
  consecutive failed jobs, nothing while the streak continues, one recovery
  message on the next done job.
- `breaker_transition_alert`: a circuit breaker tripping (closed or half_open
  → tripped) and recovering (half_open → closed).

This is intentionally a separate Telegram channel from the consumer-facing
bot: scribe is consumer-agnostic, and ops noise shouldn't leak to end users.
"""
from __future__ import annotations

import logging
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections import deque

from scribe.config import settings
from scribe.obs import metrics

log = logging.getLogger("scribe.alerts")

_ERROR_PREVIEW_CHARS = 300


def alerts_configured() -> bool:
    """True when both admin Telegram settings are non-empty."""
    configured = bool(
        settings.admin_telegram_bot_token.strip() and settings.admin_telegram_chat_id.strip()
    )
    metrics.alerts_configured.set(1 if configured else 0)
    return configured


def log_alert_channel_state() -> bool:
    """Called once at startup: publish the gauge and warn when alerts are off."""
    configured = alerts_configured()
    if not configured:
        log.warning("operator alerts disabled: admin telegram channel not configured")
    return configured


def send_admin_alert(text: str) -> bool:
    """Send `text` to the admin Telegram channel. Returns True on success.
    Never raises — alerts are best-effort. Logs the failure at WARNING."""
    token = settings.admin_telegram_bot_token.strip()
    chat_id = settings.admin_telegram_chat_id.strip()
    if not alerts_configured():
        metrics.admin_alerts_total.labels(outcome="suppressed").inc()
        log.warning("admin alert suppressed (no telegram creds): %s", text[:200])
        return False
    body = urllib.parse.urlencode(
        {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
    ).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=body, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
    except Exception as exc:  # best-effort: never raise to the caller
        metrics.admin_alerts_total.labels(outcome="failed").inc()
        # The exception text of a urllib error never carries the request URL
        # (and so never the bot token); keep it to the type + reason anyway.
        log.warning(
            "admin alert delivery failed: %s — %s",
            type(exc).__name__,
            text[:200],
        )
        return False
    metrics.admin_alerts_total.labels(outcome="sent").inc()
    # /metrics is in-process and resets on deploy; this line is the durable
    # record of what reached the operator (acceptance counts alerts from logs).
    log.info("admin alert sent: %s", text[:200])
    return True


def send_admin_alert_background(text: str) -> None:
    """`send_admin_alert` on a daemon thread, for callers holding a worker
    thread or a DB transaction that must not wait on Telegram."""
    threading.Thread(
        target=send_admin_alert, args=(text,), name="scribe-admin-alert", daemon=True
    ).start()


# ---------------------------------------------------------------- job failure streak
class JobFailureStreak:
    """Consecutive failed-job tracker (in-process; a restart starts a new
    streak). `observe` returns the alert text to send, or None. Memory stays
    bounded however long the streak: a count plus the last few job ids."""

    _KEEP_IDS = 10

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._count = 0
        self._job_ids: deque[int] = deque(maxlen=self._KEEP_IDS)
        self._alerted = False

    def _clear(self) -> None:
        self._count = 0
        self._job_ids.clear()
        self._alerted = False

    def reset(self) -> None:
        with self._lock:
            self._clear()

    def observe(self, job_id: int, *, failed: bool, error: str | None, threshold: int) -> str | None:
        with self._lock:
            if not failed:
                count, ids, alerted = self._count, list(self._job_ids), self._alerted
                self._clear()
                if alerted:
                    return (
                        f"Scribe recovered: job {job_id} done after "
                        f"{count} consecutive failed jobs ({_format_ids(ids, count)})."
                    )
                return None
            if threshold <= 0:
                # Disabled: keep no history that could fire once re-enabled.
                self._clear()
                return None
            if job_id in self._job_ids:
                return None
            self._count += 1
            self._job_ids.append(job_id)
            if self._alerted or self._count < threshold:
                return None
            self._alerted = True
            last_error = (error or "no error recorded").strip()[:_ERROR_PREVIEW_CHARS]
            return (
                f"Scribe: {self._count} consecutive jobs failed "
                f"({_format_ids(list(self._job_ids), self._count)}).\n"
                f"Last error: {last_error}"
            )


def _format_ids(ids: list[int], count: int) -> str:
    """The most recent ids, with a leading count of the older ones."""
    shown = ", ".join(str(i) for i in ids)
    older = count - len(ids)
    return (f"{older} earlier, " if older > 0 else "") + shown


job_failure_streak = JobFailureStreak()


def observe_job_terminal(job_id: int, *, failed: bool, error: str | None = None) -> None:
    """Feed a job that just reached `failed` or `done` into the streak alert.
    Never raises."""
    try:
        message = job_failure_streak.observe(
            job_id,
            failed=failed,
            error=error,
            threshold=int(settings.alert_job_failure_streak),
        )
        if message:
            send_admin_alert_background(message)
    except Exception:  # pragma: no cover - alerting must never break a job
        log.exception("job failure streak alert failed")


# ---------------------------------------------------------------- breaker transitions
def breaker_transition_alert(
    kind: str, name: str, old: str, new: str, *, outcome: str, cooldown_secs: float
) -> str | None:
    """Alert text for a breaker state change, or None when it is not alert-worthy.

    `kind` is "transcribe" or "summary". Trips (closed/half_open → tripped)
    and recoveries (half_open → closed) alert; tripped → half_open does not."""
    if new == "tripped" and old != "tripped":
        again = " again (half-open trial failed)" if old == "half_open" else ""
        return (
            f"Scribe {kind} provider '{name}' breaker tripped{again}: "
            f"last outcome {outcome}, skipped for {int(cooldown_secs)}s."
        )
    if old == "half_open" and new == "closed":
        return f"Scribe {kind} provider '{name}' breaker closed: trial call succeeded."
    return None


def breaker_listener(kind: str):
    """Return an `on_transition` callback for a CircuitBreaker of `kind`."""

    def _on_transition(breaker, old: str, new: str, outcome: str) -> None:
        try:
            message = breaker_transition_alert(
                kind, breaker.name, old, new, outcome=outcome, cooldown_secs=breaker.cooldown_secs
            )
            if message:
                log.warning(
                    "scribe.breaker.transition",
                    extra={"kind": kind, "provider": breaker.name, "from": old, "to": new,
                           "outcome": outcome},
                )
                send_admin_alert_background(message)
        except Exception:  # pragma: no cover - alerting must never break a chain
            log.exception("breaker transition alert failed")

    return _on_transition
