from __future__ import annotations

import json

import pytest
from jsonschema import Draft202012Validator

from trustforge.analysis_flow import AnalysisFlow, MODES
from trustforge.data_contracts import REPORT_SCHEMA_VERSION, contract_schemas
from trustforge.ingestion.base import Document
from trustforge.report_lineage import (
    LINEAGE_FIELDS,
    ReportLineageError,
    attach_report_lineage,
    current_scoring_version,
    extract_evidence_ids,
    require_report_lineage,
)
from trustforge.schema import Report
from trustforge_core import FIXED_HEURISTIC_VERSION, ISOTONIC_VERSION


def _report_validator() -> Draft202012Validator:
    schema = contract_schemas()["Report"]
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def _base_report_payload() -> dict:
    """A pre-#1426 style report payload: valid, no lineage fields."""
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "coin": "BTC",
        "question_type": "risk",
        "question": "BTC 風險？",
        "market_judgment": "中性觀察。",
        "facts": ["價格盤整"],
        "inferences": ["波動收斂"],
        "key_basis": [
            {"claim": "盤整", "explanation": "量縮", "evidence_idx": [0]}
        ],
        "confidence": 0.5,
        "limits": ["樣本有限"],
        "could_flip": ["放量突破"],
        "contrarian": [],
        "generated_at": "2026-12-09T00:00:00Z",
        "calibrated_confidence": 0.5,
        "decision_state": "normal",
    }


def _docs() -> list[Document]:
    import time

    now = time.time()
    return [
        Document(id="a", kind="price", source="source-a", text="BTC 價格盤整。", url="https://a.test", ts=now, meta={}),
        Document(id="b", kind="news", source="source-b", text="BTC 市場成交量保持穩定。", url="https://b.test", ts=now, meta={}),
    ]


# ── AC#3：既有報告相容——舊 payload（無血緣欄位）仍通過 base contract ──


def test_pre_lineage_report_payload_still_validates() -> None:
    payload = _base_report_payload()
    assert not set(LINEAGE_FIELDS) & set(payload)
    _report_validator().validate(payload)


def test_report_constructor_without_lineage_kwargs_still_works() -> None:
    report = Report(
        coin="BTC",
        question_type="risk",
        question="q",
        market_judgment="j",
        facts=[],
        inferences=[],
        key_basis=[],
        confidence=0.5,
        limits=[],
        could_flip=[],
        contrarian=[],
        generated_at="2026-12-09T00:00:00Z",
    )
    assert report.run_id == ""
    assert report.snapshot_id == ""
    assert report.scoring_version == ""
    assert report.evidence_ids == []


# ── AC#4：不得靜默改寫舊評分語意——版本與 required 集合凍結 ──


def test_scoring_semantics_and_base_contract_are_not_silently_rewritten() -> None:
    assert REPORT_SCHEMA_VERSION == "1.1.0"
    assert FIXED_HEURISTIC_VERSION == "fixed-heuristic-v1"
    assert ISOTONIC_VERSION == "isotonic-v1"
    schema = contract_schemas()["Report"]
    assert set(schema["required"]) == {
        "schema_version", "coin", "question_type", "question", "market_judgment",
        "facts", "inferences", "key_basis", "confidence", "limits", "could_flip",
        "contrarian", "generated_at", "calibrated_confidence", "decision_state",
    }
    # scoring_version 只是現行管線的標籤，不重寫任何分數語意。
    assert current_scoring_version() == "fixed-heuristic-v1+isotonic-v1"


# ── AC#1：報告 payload 可攜帶 run/snapshot/scoring/evidence 血緣 ──


def test_report_payload_with_lineage_validates_against_contract() -> None:
    payload = _base_report_payload()
    attach_report_lineage(
        payload,
        run_id="job-123",
        snapshot_id="snap-456",
        evidence_ids=["clm1:run:abc", "ref-2"],
    )
    _report_validator().validate(payload)
    assert payload["scoring_version"] == current_scoring_version()


def test_extract_evidence_ids_prefers_claim_id_then_reference() -> None:
    class _Item:
        def __init__(self, claim_id: str, content_reference: str) -> None:
            self.claim_id = claim_id
            self.content_reference = content_reference

    items = [
        _Item("clm1:r:1", "ref-a"),
        _Item("", "ref-b"),
        {"claim_id": "", "content_reference": "ref-c"},
    ]
    assert extract_evidence_ids(items) == ["clm1:r:1", "ref-b", "ref-c"]


# ── AC#2：商用 profile——結論無法回溯血緣即 fail ──


@pytest.mark.parametrize("field", LINEAGE_FIELDS)
def test_commercial_profile_fails_without_each_lineage_field(field: str) -> None:
    payload = _base_report_payload()
    attach_report_lineage(
        payload,
        run_id="job-123",
        snapshot_id="snap-456",
        evidence_ids=["clm1:run:abc"],
    )
    payload.pop(field)
    with pytest.raises(ReportLineageError, match=field):
        require_report_lineage(payload)


@pytest.mark.parametrize(
    "field,value",
    (
        ("run_id", ""),
        ("snapshot_id", ""),
        ("scoring_version", ""),
        ("evidence_ids", []),
        ("evidence_ids", ["ok", ""]),
        ("evidence_ids", "not-a-list"),
    ),
)
def test_commercial_profile_fails_on_malformed_lineage(field: str, value) -> None:
    payload = _base_report_payload()
    attach_report_lineage(
        payload,
        run_id="job-123",
        snapshot_id="snap-456",
        evidence_ids=["clm1:run:abc"],
    )
    payload[field] = value
    with pytest.raises(ReportLineageError):
        require_report_lineage(payload)


def test_commercial_profile_passes_on_fully_stamped_payload() -> None:
    payload = _base_report_payload()
    attach_report_lineage(
        payload,
        run_id="job-123",
        snapshot_id="snap-456",
        evidence_ids=["clm1:run:abc"],
    )
    require_report_lineage(payload)


# ── 流程級：持久化的分析結果必須帶血緣章 ──


def test_published_analysis_result_retains_full_lineage(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("trustforge.analysis_flow.collect", lambda *args, **kwargs: _docs())
    flow = AnalysisFlow(tmp_path / "flow.sqlite3")
    snapshot = flow.create_snapshot("BTC")
    jobs = flow.enqueue_matrix(snapshot)
    flow.start(); flow.join(); flow.stop()

    rows = flow._conn().execute(
        "SELECT result_id, job_id, snapshot_id, payload_json FROM analysis_results"
    ).fetchall()
    assert len(rows) >= len(MODES)
    for row in rows:
        payload = json.loads(row["payload_json"])
        report = payload["report"]
        require_report_lineage(report)
        assert report["run_id"] == row["job_id"]
        assert report["snapshot_id"] == snapshot
        assert report["scoring_version"] == current_scoring_version()
        assert len(report["evidence_ids"]) == len(payload["evidence"])
        _report_validator().validate(report)
