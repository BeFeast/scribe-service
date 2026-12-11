"""Postgres-backed ElevenLabs credit ledger (`ElevenLabsBudget`).

`reserve` and `settle` run under one transaction-scoped advisory lock, and
the account reading (`read_limits`) is taken inside that lock, so two workers
can never both see the same headroom. Against the account headroom count the
in-flight reservations of every worker and charges settled in the last
`COUNTER_LAG` (the ElevenLabs counter may not reflect them yet); reserved plus
charged rows of the billing period count against the monthly Scribe cap. Reservations older than
`STALE_RESERVATION` (a crashed worker) stop counting as in flight, but their
estimate still counts toward the monthly cap.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, text, update

from scribe.db.models import ElevenLabsCreditEntry
from scribe.pipeline.transcribe_providers import ElevenLabsCreditLimits, TranscribeProviderSkippedError

# Arbitrary constant key for pg_advisory_xact_lock ("EL" credit ledger).
_LOCK_KEY = 0x454C_4352
STALE_RESERVATION = timedelta(hours=6)
COUNTER_LAG = timedelta(minutes=2)


class DbElevenLabsBudget:
    def __init__(self, session_factory, job_id: int | None = None) -> None:
        self._session_factory = session_factory
        self._job_id = job_id

    def reserve(
        self,
        *,
        estimate: int,
        read_limits: Callable[[], ElevenLabsCreditLimits],
    ) -> int:
        now = datetime.now(UTC)
        with self._session_factory() as session, session.begin():
            session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _LOCK_KEY})
            in_flight = int(session.scalar(
                select(func.coalesce(func.sum(ElevenLabsCreditEntry.credits), 0)).where(
                    ((ElevenLabsCreditEntry.status == "reserved")
                     & (ElevenLabsCreditEntry.created_at >= now - STALE_RESERVATION))
                    | ((ElevenLabsCreditEntry.status == "charged")
                       & (ElevenLabsCreditEntry.settled_at >= now - COUNTER_LAG))
                )
            ) or 0)
            limits = read_limits()
            spare = limits.available
            if estimate + in_flight > spare:
                raise TranscribeProviderSkippedError(
                    reason="elevenlabs_account_reserve",
                    details=(
                        f"job needs ~{estimate} credits; {max(0, spare)} spare above the "
                        f"dictation reserve, {in_flight} reserved or just charged by other jobs"
                    ),
                )
            if limits.monthly_cap > 0:
                used = int(session.scalar(
                    select(func.coalesce(func.sum(ElevenLabsCreditEntry.credits), 0)).where(
                        ElevenLabsCreditEntry.status.in_(("reserved", "charged")),
                        ElevenLabsCreditEntry.created_at >= limits.period_start,
                    )
                ) or 0)
                if used + estimate > limits.monthly_cap:
                    raise TranscribeProviderSkippedError(
                        reason="elevenlabs_monthly_cap",
                        details=(
                            f"Scribe used {used} credits this period; "
                            f"+{estimate} exceeds cap {limits.monthly_cap}"
                        ),
                    )
            entry = ElevenLabsCreditEntry(
                job_id=self._job_id, status="reserved", estimate=estimate, credits=estimate,
            )
            session.add(entry)
            session.flush()
            return int(entry.id)

    def settle(self, reservation_id: int, credits: int) -> None:
        with self._session_factory() as session, session.begin():
            session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _LOCK_KEY})
            session.execute(
                update(ElevenLabsCreditEntry)
                .where(ElevenLabsCreditEntry.id == reservation_id)
                .values(
                    status="charged" if credits > 0 else "released",
                    credits=max(0, int(credits)),
                    settled_at=datetime.now(UTC),
                )
            )


def credits_used_since(session_factory, since: datetime) -> int:
    """Credits charged or reserved since `since` (ops/diagnostics)."""
    with session_factory() as session:
        return int(session.scalar(
            select(func.coalesce(func.sum(ElevenLabsCreditEntry.credits), 0)).where(
                ElevenLabsCreditEntry.status.in_(("reserved", "charged")),
                ElevenLabsCreditEntry.created_at >= since,
            )
        ) or 0)
