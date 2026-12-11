"""#527: a queued job wakes an idle worker instead of waiting out the poll."""

from __future__ import annotations

import threading
import time

import pytest

from scribe.worker import loop, wakeup


class _Session:
    def close(self) -> None:
        pass


@pytest.fixture
def idle_worker(monkeypatch):
    """Run `run_worker` against an empty queue; yields (claims, stop)."""
    claims: list[float] = []
    claimed = threading.Event()

    def fake_claim(session):
        claims.append(time.monotonic())
        claimed.set()
        return None

    monkeypatch.setattr(loop, "SessionLocal", _Session)
    monkeypatch.setattr(loop, "retry_failed_vast_destroys", lambda session: None)
    monkeypatch.setattr(loop, "retry_pending_archives", lambda session: None)
    monkeypatch.setattr(loop, "_claim_next_job", fake_claim)
    monkeypatch.setattr(loop, "_POLL_INTERVAL", 30.0)
    wakeup.work_ready.clear()

    stop = wakeup.StopEvent()
    thread = threading.Thread(target=loop.run_worker, args=(stop,), daemon=True)
    thread.start()
    assert claimed.wait(5)
    claimed.clear()
    yield claims, claimed, stop, thread
    stop.set()
    thread.join(5)
    wakeup.work_ready.clear()


def test_notify_wakes_idle_worker_before_poll(idle_worker) -> None:
    claims, claimed, _stop, _thread = idle_worker
    time.sleep(0.05)  # let the worker reach its idle wait
    start = time.monotonic()
    wakeup.notify_job_queued()
    assert claimed.wait(2)
    assert claims[-1] - start < 2  # poll interval is 30 s
    assert len(claims) == 2


def test_stop_wakes_idle_worker(idle_worker) -> None:
    _claims, _claimed, stop, thread = idle_worker
    time.sleep(0.05)
    start = time.monotonic()
    stop.set()
    thread.join(2)
    assert not thread.is_alive()
    assert time.monotonic() - start < 2


def test_notify_while_busy_is_not_lost(monkeypatch) -> None:
    """A job committed during the claim makes the next idle wait return at once."""
    monkeypatch.setattr(loop, "SessionLocal", _Session)
    monkeypatch.setattr(loop, "retry_failed_vast_destroys", lambda session: None)
    monkeypatch.setattr(loop, "retry_pending_archives", lambda session: None)
    monkeypatch.setattr(loop, "_POLL_INTERVAL", 30.0)
    wakeup.work_ready.clear()
    stop = wakeup.StopEvent()
    claims: list[float] = []
    second = threading.Event()

    def fake_claim(session):
        claims.append(time.monotonic())
        if len(claims) == 1:
            wakeup.notify_job_queued()  # commit lands after the clear, before the wait
        else:
            second.set()
        return None

    monkeypatch.setattr(loop, "_claim_next_job", fake_claim)
    thread = threading.Thread(target=loop.run_worker, args=(stop,), daemon=True)
    thread.start()
    try:
        assert second.wait(2)
    finally:
        stop.set()
        thread.join(5)
        wakeup.work_ready.clear()
    assert claims[1] - claims[0] < 2
