"""Cross-job Vast host reputation and GPU-fault reruns (2026-12-02 failures)."""
from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from scribe.pipeline import transcribe_providers as providers
from scribe.pipeline import whisper_client as wc
from scribe.worker.vast_attempts import compute_host_reputation

# The market fixture (rent/destroy/subprocess mocks) is shared with the SSH
# rerun suite so both paths are exercised against the same boundary.
from tests.test_vast_ssh_rerun import market  # noqa: F401

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
OOM = (
    "Welcome to vast.ai.\nTraceback (most recent call last):\n"
    "  File \"/root/remote_transcribe.py\", line 37, in main\n"
    "RuntimeError: CUDA failed with error out of memory\n"
)


def _row(hours_ago: float, host: int, outcome: str, exclude: bool) -> tuple[datetime, dict]:
    return NOW - timedelta(hours=hours_ago), {"host_id": host, "outcome": outcome, "exclude_host": exclude}


def test_reputation_excludes_hosts_whose_last_two_rentals_failed():
    rows = [
        # 846711: three ready-timeouts in a row (jobs 919/924/926).
        _row(60, 846711, "startup_failed", True),
        _row(50, 846711, "startup_failed", True),
        _row(40, 846711, "startup_failed", True),
        # 434175: cheap, many successes, but the last two rentals failed.
        _row(70, 434175, "success", False),
        _row(20, 434175, "startup_failed", True),
        _row(5, 434175, "startup_failed", True),
        # 3483: a budget-capped attempt says nothing, then a success.
        _row(20, 3483, "startup_failed", False),
        _row(6, 3483, "success", False),
        # 560875: one failure -> only deprioritised.
        _row(20, 560875, "startup_failed", True),
        # 549582: two failures but older than the 72h exclude window.
        _row(100, 549582, "startup_failed", True),
        _row(90, 549582, "startup_failed", True),
        # 545257: generic failure without exclude_host is ignored.
        _row(10, 545257, "failed", False),
    ]
    rep = compute_host_reputation(rows, now=NOW)
    assert rep.excluded == {846711, 434175}
    assert rep.deprioritized == {560875, 549582}


def test_reputation_recovers_after_a_success():
    rows = [
        _row(30, 434175, "ssh_transport_error", True),
        _row(20, 434175, "startup_failed", True),
        _row(2, 434175, "success", False),
    ]
    rep = compute_host_reputation(rows, now=NOW)
    assert 434175 not in rep.excluded
    assert 434175 in rep.deprioritized


def test_offer_selection_skips_excluded_and_orders_deprioritised_last(monkeypatch):
    offers = [
        {"id": 1, "host_id": 434175, "dph_total": 0.07},
        {"id": 2, "host_id": 846711, "dph_total": 0.09},
        {"id": 3, "host_id": 560875, "dph_total": 0.095},
        {"id": 4, "host_id": 3483, "dph_total": 0.10},
    ]
    calls = []

    def select(_key, *, excluded_hosts=None, **_kwargs):
        calls.append(set(excluded_hosts or ()))
        return [o for o in offers if o["host_id"] not in (excluded_hosts or set())]

    monkeypatch.setattr(wc, "_select_offers", select)
    rep = wc.HostReputation(excluded=frozenset({434175, 846711}), deprioritized=frozenset({560875}))
    assert [o["id"] for o in wc._select_offers_with_reputation("k", rep)] == [4, 3]
    assert calls == [{434175, 846711}]


def test_offer_selection_falls_back_to_full_market_when_all_hosts_excluded(monkeypatch):
    offers = [{"id": 1, "host_id": 434175, "dph_total": 0.07}]

    def select(_key, *, excluded_hosts=None, **_kwargs):
        remaining = [o for o in offers if o["host_id"] not in (excluded_hosts or set())]
        if not remaining:
            raise wc.WhisperError("no Vast offer matched")
        return remaining

    monkeypatch.setattr(wc, "_select_offers", select)
    rep = wc.HostReputation(excluded=frozenset({434175}))
    assert [o["id"] for o in wc._select_offers_with_reputation("k", rep)] == [1]


def test_broken_reputation_loader_never_fails_the_job():
    class Store:
        def host_reputation(self):
            raise RuntimeError("db down")

    assert wc._load_host_reputation(Store()) == wc.HostReputation()
    assert wc._load_host_reputation(None) == wc.HostReputation()


def test_is_host_fault_only_for_cuda_errors_in_remote_stderr():
    oom = wc.WhisperError(f"command failed (1): ssh ... --title 'out of memory talk'\nstdout:\n\nstderr:\n{OOM}")
    assert wc._is_host_fault(oom)
    # The title in the command line must not trigger the classifier.
    media = wc.WhisperError("command failed (1): ssh ... --title 'CUDA error talk'\nstdout:\n\nstderr:\ninvalid audio")
    assert not wc._is_host_fault(media)
    assert not wc._is_host_fault(wc.SSHTransportError("stderr:\nout of memory"))


@pytest.mark.parametrize("second_fails", [False, True])
def test_cuda_oom_reruns_once_on_a_different_host(market, second_fails):  # noqa: F811
    def remote(cmd, _timeout):
        market.now[0] += 60
        if "root@gpu-1001" in cmd or second_fails:
            return subprocess.CompletedProcess(cmd, 1, "", OOM)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    market.set_remote(remote)
    provider = providers.VastProvider(attempt_store=market.attempt_store)
    if second_fails:
        with pytest.raises(providers.TranscribeProviderUnavailableError, match="GPU fault"):
            provider.transcribe(market.request)
    else:
        assert provider.transcribe(market.request).vast_instance_id == 1003

    assert [h for h in market.history if h[0] in {"rent", "reserve"}] == [("rent", 1), ("reserve", 2), ("rent", 3)]
    first, second = market.audit
    assert first.outcome == "host_fault" and first.exclude_host
    assert (first.host_id, second.host_id) == (100, 200)
    assert second.outcome == ("host_fault" if second_fails else "success")


def test_job_store_scores_hosts_across_jobs(db_session):
    from sqlalchemy.orm import sessionmaker

    from scribe.db.models import Job, JobStatus
    from scribe.worker.vast_attempts import JobVastAttempts

    factory = sessionmaker(bind=db_session.get_bind(), autoflush=False)
    now = datetime.now(UTC)
    host = 987654321
    stores = []
    for n in range(2):
        job = Job(url=f"https://example.com/rep-{n}", video_id=f"rep-{n}-{host}", status=JobStatus.failed,
                  summarize=False, notify=False)
        db_session.add(job)
        db_session.commit()
        store = JobVastAttempts(job.id, factory)
        store.record(wc.VastAttempt(
            number=1, instance_id=host + n, offer_id=n, host_id=host, hourly_usd=0.1,
            started_at=now - timedelta(hours=2 - n), finished_at=now, outcome="startup_failed",
            destroyed=True, exclude_host=True,
        ))
        stores.append(store)
    # A third job sees the host both earlier jobs failed on as excluded.
    assert host in stores[0].host_reputation().excluded
