"""Wake idle in-process workers when a job is queued.

Workers poll the queue every few seconds. A request that commits a queued job
sets `work_ready`, so an idle worker claims it at once instead of sleeping out
the rest of its poll tick (#527: ~2.5 s mean wait per job). The poll stays as
the fallback for deferred jobs and for jobs queued by another process.

Leaf module: the API routes import it, and the worker loop imports the routes.
"""

from __future__ import annotations

import threading

work_ready = threading.Event()


def notify_job_queued() -> None:
    """Wake idle workers; call after the queued job is committed."""
    work_ready.set()


class StopEvent(threading.Event):
    """Worker stop flag that also wakes workers idling on `work_ready`."""

    def set(self) -> None:
        super().set()
        work_ready.set()
