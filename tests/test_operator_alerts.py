"""#477: operator alerting is visible when off, and fires on job-failure
streaks and circuit-breaker trips."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from scribe import alerts
from scribe.obs import metrics
from scribe.pipeline import summary_providers, transcribe_providers
from scribe.pipeline.transcribe_providers import (
    TranscribeChainError,
    TranscribeProviderUnavailableError,
    TranscribeRequest,
    TranscribeResult,
)


@pytest.fixture()
def sent(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Capture alerts instead of sending them (sync, no thread)."""
    messages: list[str] = []
    monkeypatch.setattr(alerts, "send_admin_alert_background", messages.append)
    return messages


@pytest.fixture(autouse=True)
def _reset_state():
    alerts.job_failure_streak.reset()
    transcribe_providers._reset_breakers_for_test()
    summary_providers._reset_breakers_for_test()
    yield
    alerts.job_failure_streak.reset()
    transcribe_providers._reset_breakers_for_test()
    summary_providers._reset_breakers_for_test()


def _unconfigure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(alerts.settings, "admin_telegram_bot_token", "")
    monkeypatch.setattr(alerts.settings, "admin_telegram_chat_id", "")


def _counter(outcome: str) -> float:
    return metrics.admin_alerts_total.labels(outcome=outcome)._value.get()


# ---------------------------------------------------------------- (b) visibility
def test_startup_without_channel_warns_once_and_exposes_state(monkeypatch):
    _unconfigure(monkeypatch)
    from scribe.main import app

    # Spy on the module logger: other tests reconfigure logging propagation.
    warnings: list[str] = []
    real = alerts.log

    class _Spy:
        def warning(self, msg, *args, **kwargs):
            warnings.append(msg % args if args else msg)

        def __getattr__(self, name):
            return getattr(real, name)

    monkeypatch.setattr(alerts, "log", _Spy())
    with TestClient(app) as client:
        body = client.get("/healthz").json()
    assert warnings == ["operator alerts disabled: admin telegram channel not configured"]
    assert body["alerts_configured"] is False
    assert body["status"] == "ok"
    assert metrics.gauge_value(metrics.alerts_configured) == 0


def test_configured_channel_is_reported(monkeypatch):
    monkeypatch.setattr(alerts.settings, "admin_telegram_bot_token", "abc")
    monkeypatch.setattr(alerts.settings, "admin_telegram_chat_id", "123")
    from scribe.main import app

    with TestClient(app) as client:
        assert client.get("/healthz").json()["alerts_configured"] is True
    assert metrics.gauge_value(metrics.alerts_configured) == 1


def test_suppressed_and_failed_alerts_are_counted(monkeypatch):
    _unconfigure(monkeypatch)
    before = _counter("suppressed")
    assert alerts.send_admin_alert("x") is False
    assert _counter("suppressed") == before + 1

    monkeypatch.setattr(alerts.settings, "admin_telegram_bot_token", "abc")
    monkeypatch.setattr(alerts.settings, "admin_telegram_chat_id", "123")

    def boom(*a, **k):
        raise RuntimeError("unexpected transport error")

    monkeypatch.setattr(alerts.urllib.request, "urlopen", boom)
    failed = _counter("failed")
    assert alerts.send_admin_alert("x") is False
    assert _counter("failed") == failed + 1


def test_rollcall_flags_disabled_channel(monkeypatch):
    from scribe.obs import ops

    _unconfigure(monkeypatch)
    assert ops._probe_alerts() == ("not configured · alerts go to the log only", "warn")


# ---------------------------------------------------------------- (c) failure streak
def test_three_failures_alert_once_fourth_is_silent_and_success_recovers(monkeypatch, sent):
    monkeypatch.setattr(alerts.settings, "alert_job_failure_streak", 3)
    alerts.observe_job_terminal(10, failed=True, error="E1")
    alerts.observe_job_terminal(11, failed=True, error="E2")
    assert sent == []
    alerts.observe_job_terminal(12, failed=True, error="TranscribeChainError: chain_exhausted")
    assert len(sent) == 1
    assert "3 consecutive jobs failed (10, 11, 12)" in sent[0]
    assert "TranscribeChainError: chain_exhausted" in sent[0]

    alerts.observe_job_terminal(13, failed=True, error="E4")
    assert len(sent) == 1

    alerts.observe_job_terminal(14, failed=False)
    assert len(sent) == 2
    assert "recovered: job 14 done after 4 consecutive failed jobs" in sent[1]

    alerts.observe_job_terminal(15, failed=False)
    assert len(sent) == 2


def test_long_streak_keeps_bounded_history(monkeypatch, sent):
    monkeypatch.setattr(alerts.settings, "alert_job_failure_streak", 3)
    for job_id in range(100, 150):
        alerts.observe_job_terminal(job_id, failed=True)
    assert len(sent) == 1
    assert len(alerts.job_failure_streak._job_ids) == 10
    alerts.observe_job_terminal(150, failed=False)
    assert "after 50 consecutive failed jobs (40 earlier, 140, 141," in sent[1]
    assert sent[1].endswith("149).")


def test_success_before_threshold_resets_without_message(monkeypatch, sent):
    monkeypatch.setattr(alerts.settings, "alert_job_failure_streak", 3)
    alerts.observe_job_terminal(1, failed=True)
    alerts.observe_job_terminal(2, failed=True)
    alerts.observe_job_terminal(3, failed=False)
    alerts.observe_job_terminal(4, failed=True)
    alerts.observe_job_terminal(5, failed=True)
    assert sent == []


def test_same_job_counted_once_and_zero_disables(monkeypatch, sent):
    monkeypatch.setattr(alerts.settings, "alert_job_failure_streak", 2)
    alerts.observe_job_terminal(1, failed=True)
    alerts.observe_job_terminal(1, failed=True)
    assert sent == []
    monkeypatch.setattr(alerts.settings, "alert_job_failure_streak", 0)
    alerts.observe_job_terminal(2, failed=True)
    alerts.observe_job_terminal(3, failed=True)
    assert sent == []
    # Re-enabled: failures seen while disabled do not count.
    monkeypatch.setattr(alerts.settings, "alert_job_failure_streak", 2)
    alerts.observe_job_terminal(4, failed=True)
    assert sent == []


def test_worker_terminal_transition_feeds_the_streak(monkeypatch):
    from scribe.db.models import JobStatus
    from scribe.worker import loop

    seen: list[tuple[int, bool, str | None]] = []
    monkeypatch.setattr(
        loop.alerts,
        "observe_job_terminal",
        lambda job_id, *, failed, error=None: seen.append((job_id, failed, error)),
    )

    class _Job:
        id = 7
        error = "DownloadError: boom"

    loop._observe_terminal(_Job(), JobStatus.failed)
    loop._observe_terminal(_Job(), JobStatus.done)
    loop._observe_terminal(_Job(), JobStatus.summarizing)
    assert seen == [(7, True, "DownloadError: boom"), (7, False, "DownloadError: boom")]


# ---------------------------------------------------------------- (c) breaker trips
class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Failing:
    name = "vast"

    def __init__(self) -> None:
        self.fail = True

    def transcribe(self, request: TranscribeRequest) -> TranscribeResult:
        if self.fail:
            raise TranscribeProviderUnavailableError(reason="vast_unavailable", details="no offers")
        return TranscribeResult(
            transcript_md="# t\n", detected_language="en", duration_seconds=1.0,
            backend="fake", vast_instance_id=0, vast_cost=0.0, provider="vast",
        )


def _run(provider, tmp_path: Path) -> None:
    req = TranscribeRequest(wav=tmp_path / "a.wav", title="t", source_url="https://example/x")
    try:
        transcribe_providers.transcribe_with_chain([provider], req)
    except TranscribeChainError:
        pass


def test_vast_breaker_trip_alerts_once_repeat_trip_and_recovery(monkeypatch, sent, tmp_path):
    clock = _Clock()
    monkeypatch.setattr(summary_providers, "_now", clock)
    monkeypatch.setattr(transcribe_providers.default_settings, "transcribe_breaker_threshold", 3)
    monkeypatch.setattr(transcribe_providers.default_settings, "transcribe_breaker_cooldown_secs", 600)
    provider = _Failing()

    for _ in range(3):
        _run(provider, tmp_path)
    assert len(sent) == 1
    assert "transcribe provider 'vast' breaker tripped: last outcome unavailable, skipped for 600s" in sent[0]

    # Skipped while tripped: no new alert.
    _run(provider, tmp_path)
    assert len(sent) == 1

    # After the cooldown the half-open trial fails: a repeat trip alerts again.
    clock.now += 601
    _run(provider, tmp_path)
    assert len(sent) == 2
    assert "tripped again" in sent[1]

    # The next trial succeeds: one recovery message.
    clock.now += 601
    provider.fail = False
    _run(provider, tmp_path)
    assert len(sent) == 3
    assert "breaker closed" in sent[2]


def test_tripped_to_half_open_is_not_alert_worthy():
    assert alerts.breaker_transition_alert(
        "summary", "cliproxy", "tripped", "half_open", outcome="timeout", cooldown_secs=60
    ) is None
    assert alerts.breaker_transition_alert(
        "summary", "cliproxy", "closed", "tripped", outcome="timeout", cooldown_secs=60
    ) == "Scribe summary provider 'cliproxy' breaker tripped: last outcome timeout, skipped for 60s."


def test_summary_breakers_carry_the_alert_listener():
    breaker = summary_providers.get_breaker("cliproxy")
    assert breaker.on_transition is not None
