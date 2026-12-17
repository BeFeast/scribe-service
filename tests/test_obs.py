"""Tests for scribe.obs — metrics exposition + structured JSON logging."""
from __future__ import annotations

import io
import json
import logging

from scribe.obs import logging as obs_logging
from scribe.obs import metrics
from scribe.obs.live_logs import JobLogBuffer, JobLogBufferHandler, job_log_buffer


def test_metrics_export_contains_scribe_metrics():
    body, ctype = metrics.export()
    assert "text/plain" in ctype
    text = body.decode()
    # Every collector this module defines must show up in the exposition.
    assert "scribe_job_status_transitions_total" in text
    assert "scribe_transcripts_total" in text
    assert "scribe_stage_duration_seconds" in text
    assert "scribe_vast_spend_usd_total" in text
    assert "scribe_vast_orphans_destroyed_total" in text
    assert "scribe_worker_queue_depth" in text
    assert "scribe_last_success_timestamp_seconds" in text
    assert "scribe_codex_token_revoked_total" in text
    assert "scribe_codex_lock_wait_seconds" in text
    assert "scribe_daily_spend_usd" in text
    assert "scribe_daily_spend_cap_pct" in text
    assert "scribe_vast_burn_rate_usd_per_hour" in text
    assert "scribe_webhook_delivery_latency_seconds" in text
    assert "scribe_webhook_attempts_total" in text


def test_compute_daily_spend_cap_pct_math():
    """Sanity-check the percent math used by the alert metric."""
    # 80% threshold: exactly at the alert boundary.
    assert metrics.compute_daily_spend_cap_pct(4.0, 5.0) == 80.0
    # Under cap.
    assert metrics.compute_daily_spend_cap_pct(1.25, 5.0) == 25.0
    # Zero spend.
    assert metrics.compute_daily_spend_cap_pct(0.0, 5.0) == 0.0
    # Over cap clamps nothing — alert rule operates on >= 80.
    assert metrics.compute_daily_spend_cap_pct(7.5, 5.0) == 150.0


def test_compute_daily_spend_cap_pct_cap_disabled():
    """cap <= 0 means the cap is disabled — gauge must return 0, not divide by zero."""
    assert metrics.compute_daily_spend_cap_pct(3.0, 0.0) == 0.0
    assert metrics.compute_daily_spend_cap_pct(0.0, 0.0) == 0.0
    assert metrics.compute_daily_spend_cap_pct(3.0, -1.0) == 0.0


def test_daily_spend_gauges_reflect_set_values():
    """The gauges are sampled in routes.py; verify .set() round-trips through exposition."""
    metrics.daily_spend_usd.set(4.2)
    metrics.daily_spend_cap_pct.set(84.0)
    text = metrics.export()[0].decode()
    # gauges are emitted unlabelled, so the bare metric name + value is the match.
    assert "scribe_daily_spend_usd 4.2" in text
    assert "scribe_daily_spend_cap_pct 84.0" in text


def test_metrics_labelled_counter_increments():
    """job_status_transitions is a labelled counter — verify .inc() rolls
    through to the exposition for the labelled child."""
    before = _value_with_label("scribe_job_status_transitions_total", status="queued")
    metrics.job_status_transitions.labels(status="queued").inc()
    after = _value_with_label("scribe_job_status_transitions_total", status="queued")
    assert after == before + 1


def _value_with_label(name: str, **labels: str) -> float:
    """Pull the current value of a labelled metric from the exposition body."""
    body, _ = metrics.export()
    needle = f"{name}{{{','.join(f'{k}=\"{v}\"' for k, v in labels.items())}}}"
    for line in body.decode().splitlines():
        if line.startswith(needle):
            return float(line.split()[-1])
    return 0.0


def test_json_formatter_emits_one_json_per_record():
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(obs_logging.JsonFormatter())

    log = logging.Logger("scribe.test", level=logging.INFO)
    log.addHandler(handler)
    log.info("hello", extra={"job_id": 42, "stage": "summary"})

    line = buf.getvalue().strip()
    payload = json.loads(line)  # raises if not valid JSON
    assert payload["msg"] == "hello"
    assert payload["lvl"] == "INFO"
    assert payload["logger"] == "scribe.test"
    assert payload["job_id"] == 42
    assert payload["stage"] == "summary"
    assert "ts" in payload


def test_json_formatter_includes_exc_when_present():
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(obs_logging.JsonFormatter())

    log = logging.Logger("scribe.test", level=logging.ERROR)
    log.addHandler(handler)
    try:
        raise ValueError("boom")
    except ValueError:
        log.exception("failed")

    payload = json.loads(buf.getvalue().strip())
    assert "exc" in payload
    assert "ValueError: boom" in payload["exc"]


def test_json_formatter_ignores_underscore_record_attrs():
    """Internal attrs like `_msg_template` shouldn't leak into output."""
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(obs_logging.JsonFormatter())

    log = logging.Logger("scribe.test", level=logging.INFO)
    log.addHandler(handler)
    log.info("plain", extra={"_internal": "skip-me", "public": "keep"})

    payload = json.loads(buf.getvalue().strip())
    assert "_internal" not in payload
    assert payload["public"] == "keep"


def test_job_log_buffer_is_fifo_bounded():
    buffer = JobLogBuffer(max_lines=2)
    buffer.append({"job_id": 7, "msg": "one"})
    buffer.append({"job_id": 7, "msg": "two"})
    buffer.append({"job_id": 7, "msg": "three"})

    version, lines = buffer.snapshot(7)
    assert version == 3
    assert [line["msg"] for line in lines] == ["two", "three"]


def test_job_log_buffer_discards_finished_jobs():
    buffer = JobLogBuffer(max_lines=2)
    buffer.append({"job_id": 7, "msg": "one"})

    buffer.discard(7)

    assert buffer.snapshot(7) == (0, [])


def test_job_log_buffer_handler_captures_worker_job_lines():
    job_log_buffer.clear()
    handler = JobLogBufferHandler()
    record = logging.LogRecord(
        "scribe.worker",
        logging.INFO,
        __file__,
        1,
        "hello %s",
        ("job",),
        None,
    )
    record.job_id = 42
    record.stage = "whisper"
    handler.emit(record)

    _, lines = job_log_buffer.snapshot(42)
    assert lines[0]["msg"] == "hello job"
    assert lines[0]["stage"] == "whisper"
    job_log_buffer.clear()


def _hist_sample(name: str, suffix: str, **labels: str) -> float:
    from prometheus_client import REGISTRY

    return REGISTRY.get_sample_value(f"{name}{suffix}", labels) or 0.0


def test_stage_duration_buckets_resolve_10_to_120s():
    """#527: 85 s and 103 s jobs must land in different buckets, and every step
    between 10 and 120 s is at most 15 s wide."""
    buckets = metrics.STAGE_DURATION_BUCKETS
    assert list(buckets) == sorted(buckets)
    in_range = [b for b in buckets if 10 <= b <= 120]
    assert in_range[0] == 10 and in_range[-1] == 120
    assert max(b - a for a, b in zip(in_range, in_range[1:], strict=False)) <= 15
    assert any(85 < b <= 103 for b in buckets)
    # Upper tail kept for long Vast runs.
    for b in (300, 600, 1800, 3600):
        assert b in buckets

    metrics.stage_duration_seconds.labels(stage="summary").observe(37.0)
    text = metrics.export()[0].decode()
    assert 'scribe_stage_duration_seconds_bucket{le="40.0",stage="summary"}' in text
    assert 'scribe_stage_duration_seconds_bucket{le="105.0",stage="summary"}' in text


def test_time_transcribe_provider_phase_observes_on_success_and_error():
    name = "scribe_transcribe_provider_phase_seconds"
    labels = {"provider": "unit-test", "phase": "request"}
    before = _hist_sample(name, "_count", **labels)
    with metrics.time_transcribe_provider_phase("unit-test", "request"):
        pass
    try:
        with metrics.time_transcribe_provider_phase("unit-test", "request"):
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert _hist_sample(name, "_count", **labels) == before + 2


def test_time_transcribe_provider_phase_rejects_unknown_phase():
    import pytest

    with pytest.raises(ValueError):
        with metrics.time_transcribe_provider_phase("unit-test", "upload"):
            pass


def test_metrics_route_exposes_provider_phase_histogram(monkeypatch):
    from fastapi.testclient import TestClient

    from scribe.api import routes as routes_module
    from scribe.main import app

    with metrics.time_transcribe_provider_phase("elevenlabs", "prepare"):
        pass
    with metrics.time_transcribe_provider_phase("elevenlabs", "reserve"):
        pass

    class _StubSession:
        def scalar(self, *_a, **_k):
            return 0

    monkeypatch.setattr(routes_module, "_recent_vast_spend_usd", lambda session, hours=24: 0.0)
    app.dependency_overrides[routes_module.get_session] = lambda: _StubSession()
    try:
        resp = TestClient(app, client=("127.0.0.1", 50000)).get("/metrics")
    finally:
        app.dependency_overrides.pop(routes_module.get_session, None)

    assert resp.status_code == 200
    assert "# TYPE scribe_transcribe_provider_phase_seconds histogram" in resp.text
    assert (
        'scribe_transcribe_provider_phase_seconds_count{phase="prepare",provider="elevenlabs"}'
        in resp.text
    )
    assert (
        'scribe_transcribe_provider_phase_seconds_count{phase="reserve",provider="elevenlabs"}'
        in resp.text
    )
    assert "# TYPE scribe_stage_duration_seconds histogram" in resp.text
