"""AIMS-TT-0001 tabletop reproduction script (#1243).

Replays the tabletop scenario against the repository's offline analysis
pipeline: a rich six-document, five-source-kind BTC snapshot runs through the
full five-stage flow, then the script prints the evidence fields the tabletop
record checks (lineage stamp, source-kind distribution, exclusions, evidence
ids, decision state, lineage event).

Determinism: the fixture documents below are byte-stable, and `snapshot_id`
is derived from the snapshot content hash, so an identical checkout yields
the identical `snapshot_id`. `job_id`/`run_id` are uuid4-derived and the
workspace directory is a fresh mkdtemp — those are single-execution values
by design; the script prints them for the run being observed.

Usage:
    PYTHONPATH=src python scripts/aims_tabletop_tt0001.py
"""
from __future__ import annotations

import json
import pathlib
import tempfile
import time

import trustforge.analysis_flow as analysis_flow_module
from trustforge.analysis_flow import AnalysisFlow
from trustforge.ingestion.base import Document

_BASE_TS = 1765267200.0  # 2026-12-08T16:00:00Z — fixed so snapshot content is byte-stable


def fixture_documents() -> list[Document]:
    return [
        Document(id="p1", kind="price", source="coingecko-price", text="BTC 現價 77001.9，24h -4.3%。", url="https://cg.test/btc", ts=_BASE_TS, meta={}),
        Document(id="n1", kind="news", source="coindesk", text="BTC ETF 流入創新高。", url="https://news.test/1", ts=_BASE_TS, meta={}),
        Document(id="n2", kind="news", source="theblock", text="SEC 對交易所新規定。", url="https://news.test/2", ts=_BASE_TS, meta={}),
        Document(id="o1", kind="whale_onchain", source="whale-alert", text="15,200 BTC 轉入冷錢包。", url="https://whale.test/1", ts=_BASE_TS, meta={}),
        Document(id="r1", kind="regulatory", source="sec-gov", text="SEC 發布數位資產指引。", url="https://sec.test/1", ts=_BASE_TS, meta={}),
        Document(id="s1", kind="social", source="alternative-me-fng", text="恐懼貪婪指數 74（貪婪）。", url="https://fng.test/1", ts=_BASE_TS, meta={}),
    ]


def main() -> None:
    docs = fixture_documents()
    analysis_flow_module.collect = lambda *args, **kwargs: docs

    workspace = pathlib.Path(tempfile.mkdtemp(prefix="aims-tt-0001-"))
    flow = AnalysisFlow(workspace / "tt.sqlite3")
    snapshot = flow.create_snapshot("BTC")
    job = flow.enqueue_job(snapshot, "risk", "BTC risk")
    flow.start()
    flow.join()
    flow.stop()

    row = flow._conn().execute(
        "SELECT payload_json FROM analysis_results WHERE job_id=?", (job,)
    ).fetchone()
    payload = json.loads(row["payload_json"])
    report = payload["report"]
    published = next(
        event
        for event in flow.lineage(job_id=job)
        if event["event_type"] == "result_published"
    )

    print("=== AIMS-TT-0001 evidence capture ===")
    print("snapshot_id:", snapshot)
    print("job_id:", job)
    print("report.run_id:", report.get("run_id"))
    print("report.snapshot_id:", report.get("snapshot_id"))
    print("report.scoring_version:", report.get("scoring_version"))
    print("evidence_ids count:", len(report.get("evidence_ids") or []))
    print("source_kind_distribution:", json.dumps(report.get("source_kind_distribution"), ensure_ascii=False))
    print("excluded_source_kind_counts:", json.dumps(report.get("excluded_source_kind_counts"), ensure_ascii=False))
    print("decision_state:", report.get("decision_state"))
    print("evidence rows:", len(payload["evidence"]))
    print("evidence sources:", sorted({item["source"] for item in payload["evidence"]}))
    print("lineage result_published snapshot:", published["snapshot_id"])
    print("workspace (single-execution):", workspace)


if __name__ == "__main__":
    main()
