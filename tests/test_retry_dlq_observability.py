"""Retry/DLQ observability for commercial analysis packages (#1430).

Failed packages enter observable retry or dead-letter states instead of
disappearing; telemetry carries queue, stage, duration, run id, snapshot id,
and mode/question dimensions; state survives worker restarts.
"""
from __future__ import annotations

import time

from trustforge.analysis_flow import STAGES, AnalysisFlow
from trustforge.ingestion.base import Document


def _docs() -> list[Document]:
    now = time.time()
    return [
        Document(id="a", kind="price", source="source-a", text="BTC 價格盤整。", url="https://a.test", ts=now, meta={}),
        Document(id="b", kind="news", source="source-b", text="BTC 市場成交量保持穩定。", url="https://b.test", ts=now, meta={}),
    ]


def test_dead_letter_is_observable_with_full_dimensions(tmp_path, monkeypatch):
    monkeypatch.setattr("trustforge.analysis_flow.collect", lambda *args, **kwargs: _docs())
    flow = AnalysisFlow(tmp_path / "flow.sqlite3")
    snapshot = flow.create_snapshot("BTC")
    [job_id, *_] = flow.enqueue_matrix(snapshot)
    flow._stage_claim_extraction = lambda package: (_ for _ in ()).throw(ValueError("bad claims"))
    flow.start(); flow.join(); flow.stop()

    telemetry = flow.retry_dlq_telemetry()
    dead = next(row for row in telemetry["dead_letters"] if row["job_id"] == job_id)
    # AC: telemetry includes queue/stage/run id/snapshot id/mode/question.
    assert dead["stage"] == "claim_extraction"
    assert dead["snapshot_id"] == snapshot
    assert dead["coin"] == "BTC"
    assert dead["mode"] and dead["question"]
    assert dead["attempts"] >= 1
    assert dead["error"] == "bad claims"
    assert dead["failed_at"] > 0

    # Stage duration aggregates expose failures and retries per stage.
    claim_stage = next(
        row for row in telemetry["stage_durations"] if row["stage"] == "claim_extraction"
    )
    assert claim_stage["failures"] >= 1
    assert claim_stage["runs"] >= 1

    # status() carries the same telemetry for the public flow endpoint.
    status = flow.status()
    assert status["dead_letter_count"] >= 1
    assert any(
        row["job_id"] == job_id for row in status["retry_dlq"]["dead_letters"]
    )


def test_retry_queue_is_observable_while_awaiting_retry(tmp_path, monkeypatch):
    monkeypatch.setattr("trustforge.analysis_flow.collect", lambda *args, **kwargs: _docs())
    flow = AnalysisFlow(tmp_path / "flow.sqlite3")
    snapshot = flow.create_snapshot("BTC")
    [job_id, *_] = flow.enqueue_matrix(snapshot)
    flow._stage_claim_extraction = lambda package: (_ for _ in ()).throw(
        RuntimeError("transient")
    )
    flow.start()
    # Wait until the job lands in the durable retry queue (first failure).
    deadline = time.time() + 8
    rows: list[dict] = []
    while time.time() < deadline:
        rows = flow.retry_dlq_telemetry()["retry_queue"]
        if rows:
            break
        time.sleep(0.05)
    flow.stop()

    assert rows, "failed package never became observable in the retry queue"
    row = next(r for r in rows if r["job_id"] == job_id)
    assert row["stage"] == "claim_extraction"
    assert row["snapshot_id"] == snapshot
    assert row["mode"] and row["question"] and row["coin"] == "BTC"
    assert row["attempt"] >= 1
    assert row["next_retry_at"] > 0
    assert row["job_state"] in {"queued", "running", "failed"}


def test_retry_and_dlq_state_survive_worker_restart(tmp_path, monkeypatch):
    """AC: daemon/worker restart must not lose retry/DLQ state."""
    monkeypatch.setattr("trustforge.analysis_flow.collect", lambda *args, **kwargs: _docs())
    db_path = tmp_path / "flow.sqlite3"

    with AnalysisFlow(db_path) as flow:
        snapshot = flow.create_snapshot("BTC")
        [job_id, *_] = flow.enqueue_matrix(snapshot)
        flow._stage_claim_extraction = lambda package: (_ for _ in ()).throw(
            ValueError("bad claims")
        )
        flow.start(); flow.join(); flow.stop()
        before = flow.retry_dlq_telemetry()
        assert any(r["job_id"] == job_id for r in before["dead_letters"])

    # A new worker process over the same store sees the same durable state.
    with AnalysisFlow(db_path) as restarted:
        after = restarted.retry_dlq_telemetry()
        dead = next(r for r in after["dead_letters"] if r["job_id"] == job_id)
        assert dead["snapshot_id"] == snapshot
        assert dead["attempts"] == before["dead_letters"][0]["attempts"]
        # Requeue still works after restart — the DLQ entry is actionable,
        # not just a log line.
        assert restarted.requeue_dead_letter(job_id) is True


def test_public_diagnostics_redacts_telemetry_error_text(tmp_path, monkeypatch):
    """Raw errors stay in the store; the public API path must redact them."""
    from trustforge.web import _public_analysis_diagnostics

    monkeypatch.setattr("trustforge.analysis_flow.collect", lambda *args, **kwargs: _docs())
    flow = AnalysisFlow(tmp_path / "flow.sqlite3")
    snapshot = flow.create_snapshot("BTC")
    flow.enqueue_matrix(snapshot)
    flow._stage_claim_extraction = lambda package: (_ for _ in ()).throw(
        ValueError("secret-ish internal detail")
    )
    flow.start(); flow.join(); flow.stop()

    public = _public_analysis_diagnostics(flow.status())
    import json

    serialized = json.dumps(public)
    assert "secret-ish internal detail" not in serialized
    assert "analysis_job_failed" in serialized or "analysis_job_retrying" in serialized
