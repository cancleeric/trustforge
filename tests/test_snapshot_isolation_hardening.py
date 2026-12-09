"""Snapshot isolation hardening for commercial report generation (#1427).

Proves that source data arriving while a report run is active cannot pollute
that run's report: every stored report stays bound to the immutable snapshot
it was enqueued against, a later run consumes the newer snapshot without
mutating earlier reports, and #1426 lineage identifies which snapshot each
report used.
"""
from __future__ import annotations

import json
import time

from trustforge.analysis_flow import AnalysisFlow
from trustforge.ingestion.base import Document
from trustforge.report_lineage import require_report_lineage


def _docs(tag: str) -> list[Document]:
    now = time.time()
    return [
        Document(
            id=f"{tag}-a",
            kind="price",
            source=f"source-{tag}-a",
            text=f"BTC 價格盤整（{tag}）。",
            url=f"https://{tag}-a.test",
            ts=now,
            meta={},
        ),
        Document(
            id=f"{tag}-b",
            kind="news",
            source=f"source-{tag}-b",
            text=f"BTC 市場成交量保持穩定（{tag}）。",
            url=f"https://{tag}-b.test",
            ts=now,
            meta={},
        ),
    ]


def _evidence_urls(payload: dict) -> set[str]:
    return {item["source_url"] for item in payload["evidence"]}


def _stored_payload(flow: AnalysisFlow, job_id: str) -> str:
    row = flow._conn().execute(
        "SELECT payload_json FROM analysis_results WHERE job_id=?", (job_id,)
    ).fetchone()
    assert row is not None, f"no stored result for job {job_id}"
    return row["payload_json"]


def test_new_data_during_active_run_does_not_pollute_active_report(
    tmp_path, monkeypatch
) -> None:
    collect_calls: list[str] = []
    current = {"tag": "v1"}

    def fake_collect(*args, **kwargs):
        collect_calls.append(current["tag"])
        return _docs(current["tag"])

    monkeypatch.setattr("trustforge.analysis_flow.collect", fake_collect)
    flow = AnalysisFlow(tmp_path / "flow.sqlite3")

    # Run R1 is activated against snapshot S1 (v1 data baked in)…
    snapshot_v1 = flow.create_snapshot("BTC")
    job_v1 = flow.enqueue_job(snapshot_v1, "risk", "BTC risk")
    # …and while R1 is still active (queued, not yet delivered), newer source
    # data arrives and is committed as snapshot S2 with its own run R2.
    current["tag"] = "v2"
    snapshot_v2 = flow.create_snapshot("BTC")
    job_v2 = flow.enqueue_job(snapshot_v2, "risk", "BTC risk")
    assert snapshot_v1 != snapshot_v2

    flow.start(); flow.join(); flow.stop()

    # Collection happens exactly once per snapshot commit; no pipeline stage
    # re-collects mid-run, so late-arriving data has no path into R1.
    assert collect_calls == ["v1", "v2"]

    payload_v1 = json.loads(_stored_payload(flow, job_v1))
    payload_v2 = json.loads(_stored_payload(flow, job_v2))

    # The active report remains bound to its original immutable snapshot.
    assert payload_v1["snapshot_id"] == snapshot_v1
    assert payload_v1["report"]["snapshot_id"] == snapshot_v1
    assert _evidence_urls(payload_v1) == {"https://v1-a.test", "https://v1-b.test"}

    # The later run consumes the newer snapshot.
    assert payload_v2["snapshot_id"] == snapshot_v2
    assert payload_v2["report"]["snapshot_id"] == snapshot_v2
    assert _evidence_urls(payload_v2) == {"https://v2-a.test", "https://v2-b.test"}


def test_later_run_does_not_mutate_previous_report(tmp_path, monkeypatch) -> None:
    current = {"tag": "v1"}
    monkeypatch.setattr(
        "trustforge.analysis_flow.collect",
        lambda *args, **kwargs: _docs(current["tag"]),
    )
    db_path = tmp_path / "flow.sqlite3"

    with AnalysisFlow(db_path) as flow:
        snapshot_v1 = flow.create_snapshot("BTC")
        job_v1 = flow.enqueue_job(snapshot_v1, "risk", "BTC risk")
        flow.start(); flow.join(); flow.stop()
        before = _stored_payload(flow, job_v1)

    # A later run (new worker process over the same store) consumes the newer
    # snapshot.
    current["tag"] = "v2"
    with AnalysisFlow(db_path) as flow:
        snapshot_v2 = flow.create_snapshot("BTC")
        job_v2 = flow.enqueue_job(snapshot_v2, "risk", "BTC risk")
        flow.start(); flow.join(); flow.stop()

        # The previous report is byte-identical after the newer run published.
        assert _stored_payload(flow, job_v1) == before
        payload_v2 = json.loads(_stored_payload(flow, job_v2))
        assert payload_v2["report"]["snapshot_id"] == snapshot_v2


def test_lineage_identifies_which_snapshot_each_report_used(
    tmp_path, monkeypatch
) -> None:
    current = {"tag": "v1"}
    monkeypatch.setattr(
        "trustforge.analysis_flow.collect",
        lambda *args, **kwargs: _docs(current["tag"]),
    )
    flow = AnalysisFlow(tmp_path / "flow.sqlite3")

    snapshot_v1 = flow.create_snapshot("BTC")
    job_v1 = flow.enqueue_job(snapshot_v1, "risk", "BTC risk")
    current["tag"] = "v2"
    snapshot_v2 = flow.create_snapshot("BTC")
    job_v2 = flow.enqueue_job(snapshot_v2, "risk", "BTC risk")
    flow.start(); flow.join(); flow.stop()

    for job_id, snapshot in ((job_v1, snapshot_v1), (job_v2, snapshot_v2)):
        report = json.loads(_stored_payload(flow, job_id))["report"]
        # #1426 commercial lineage profile: the report itself carries the
        # snapshot it used, traceable without trusting the storage row.
        require_report_lineage(report)
        assert report["snapshot_id"] == snapshot
        assert report["run_id"] == job_id

        published = next(
            event
            for event in flow.lineage(job_id=job_id)
            if event["event_type"] == "result_published"
        )
        assert published["snapshot_id"] == snapshot
