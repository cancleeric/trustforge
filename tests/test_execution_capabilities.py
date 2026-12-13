"""Capability response projection: no model calls, storage, or current settings."""
from __future__ import annotations

import copy
import dataclasses
import json
import sys
from email.message import Message
from io import BytesIO
from types import SimpleNamespace

import pytest

from trustforge import web
from trustforge.execution_capabilities import project_execution_capabilities
from trustforge.execlog import ExecutionLog
from trustforge.schema import Report


def _report(coin: str = "BTC") -> Report:
    return Report(
        coin=coin, question_type="multi_source", question="capability fixture",
        market_judgment="insufficient data", facts=[], inferences=[],
        key_basis=[], confidence=0.0, limits=[], could_flip=[], contrarian=[],
        generated_at="2026-12-14T00:00:00Z", run_id="job-fixture",
        snapshot_id="snapshot-fixture",
    )


def _assert_actual_unknown(cap: dict) -> None:
    assert cap["data"]["status"] == "unknown"
    for step in ("extraction", "stance", "narration"):
        assert cap[step]["status"] == "unknown"


@pytest.fixture(autouse=True)
def _no_asset_repositories(monkeypatch):
    monkeypatch.setattr(web, "_asset_context_repository", lambda: None)


def test_old_report_without_execution_is_unknown_and_does_not_invent_ids():
    cap = project_execution_capabilities({}, None)
    assert cap["schema_version"] == 1
    assert cap["references"] == {
        "execution_run_id": None, "report_run_id": None, "snapshot_id": None,
    }
    assert cap["requested"] == {"data_mode": "unknown", "llm_mode": "unknown"}
    _assert_actual_unknown(cap)
    assert all(cap[step]["model_invoked"] is None for step in (
        "extraction", "stance", "narration",
    ))


def test_projection_has_no_global_config_or_free_text_authority(monkeypatch):
    monkeypatch.setenv("BEDROCK_MODEL_ID", "model-configured-now")
    monkeypatch.setenv("TRUSTFORGE_ONLINE_STANCE", "1")
    report = {"run_id": "job-fixture", "snapshot_id": "snapshot-fixture",
              "limits": ["model succeeded"], "api_key": "DO_NOT_PROJECT"}
    execution = {"run_id": "hermes-fixture", "prompt": "DO_NOT_PROJECT"}
    original = copy.deepcopy((report, execution))
    cap = project_execution_capabilities(report, execution)
    _assert_actual_unknown(cap)
    assert cap["references"] == {
        "execution_run_id": "hermes-fixture", "report_run_id": "job-fixture",
        "snapshot_id": "snapshot-fixture",
    }
    assert "DO_NOT_PROJECT" not in json.dumps(cap)
    assert (report, execution) == original


def _event(tool="ingestion.collect", *, run_id="hermes-fixture", **params):
    return {"tool": tool, "params": {**params, "hermes": {"run_id": run_id}}}


def test_requested_modes_are_run_bound_requests_not_actual_capabilities():
    events = [_event(coin="BTC", data_mode="live", llm_mode="bedrock")]
    cap = project_execution_capabilities(
        {"coin": "BTC"}, {"run_id": "hermes-fixture"}, events,
    )
    assert cap["requested"] == {"data_mode": "live", "llm_mode": "bedrock"}
    _assert_actual_unknown(cap)
    assert all(cap[step]["model_invoked"] is None for step in (
        "extraction", "stance", "narration",
    ))


@pytest.mark.parametrize("events", [
    [_event(run_id="hermes-other", coin="BTC", data_mode="live", llm_mode="off")],
    [_event(coin="ETH", data_mode="live", llm_mode="off")],
    [_event(coin="BTC", data_mode="live", llm_mode="off"),
     _event(coin="ETH", data_mode="live", llm_mode="off")],
    [_event(coin="BTC", data_mode="live", llm_mode="off"),
     _event(coin="BTC", data_mode="sample", llm_mode="off")],
    [_event(coin="BTC", data_mode="live", llm_mode="off"),
     _event("report.done", run_id="hermes-other")],
    [_event(coin="BTC", data_mode="live", llm_mode="off"), {}],
    [_event(coin="BTC", data_mode={"token": "DO_NOT_PROJECT"}, llm_mode="off")],
    [_event(coin="BTC", data_mode="live", llm_mode="future-model")],
    [_event(coin="BTC", data_mode="live")],
    [{"tool": "ingestion.collect", "params": {"coin": "BTC", "data_mode": "live", "llm_mode": "off"}}],
    None,
])
def test_missing_mixed_or_malformed_provenance_cannot_claim_requested_modes(events):
    cap = project_execution_capabilities(
        {"coin": "BTC"}, {"run_id": "hermes-fixture"}, events,
    )
    assert cap["requested"] == {"data_mode": "unknown", "llm_mode": "unknown"}
    _assert_actual_unknown(cap)
    assert "DO_NOT_PROJECT" not in json.dumps(cap)


def test_invocation_cost_and_cache_hints_never_prove_result_adoption():
    events = [
        _event(coin="BTC", data_mode="live", llm_mode="off"),
        _event("bedrock.complete", step=1, llm_active=True, usage_failed=False,
               task="claim_extraction", claim_ids=["fixture#llm1"]),
        _event("bedrock.complete", step=3, llm_active=True, outcome="completed",
               task="narrative_with_citations"),
        _event("bedrock.claim_extraction_context", model_invoked=True),
        _event("llm.cost", model="fixture-model", tokens_in=12, cost_usd=0.1),
        _event("stance.cache", status="hit", model_invoked=True),
    ]
    cap = project_execution_capabilities(
        {"coin": "BTC", "decision_state": "abstain"},
        {"run_id": "hermes-fixture"}, events,
    )
    _assert_actual_unknown(cap)
    assert all(cap[step]["model_invoked"] is None for step in (
        "extraction", "stance", "narration",
    ))
    assert cap["reason_codes"] == ["result_adoption_unverified"]


@pytest.mark.parametrize("value", [None, 123, {}, "", "job\nsecret", "https://host/?token=x", "x" * 201])
def test_invalid_references_are_unknown_not_coerced_or_truncated(value):
    cap = project_execution_capabilities({"run_id": value}, {"run_id": value})
    assert cap["references"]["execution_run_id"] is None
    assert cap["references"]["report_run_id"] is None


def test_single_public_builder_adds_response_metadata_without_changing_report():
    report = _report()
    original = dataclasses.asdict(report)
    log = ExecutionLog(now_fn=lambda: 1_800_000_000.0, run_id="hermes-fixture")
    payload = web._build_analyze_json_payload(report, [], log)
    assert payload["report"] is not None
    assert "execution_capabilities" not in payload["report"]
    cap = payload["execution_capabilities"]
    assert cap["references"]["execution_run_id"] == "hermes-fixture"
    assert cap["references"]["report_run_id"] == "job-fixture"
    _assert_actual_unknown(cap)
    assert dataclasses.asdict(report) == original


def _http_get(path):
    handler = web.Handler.__new__(web.Handler)
    handler.client_address = ("127.0.0.1", 12345)
    handler.path, handler.headers, handler.wfile = path, Message(), BytesIO()
    statuses = []
    handler.send_response = lambda code, *_: statuses.append(code)
    handler.send_header = lambda *_: None
    handler.end_headers = lambda: None
    handler.do_GET()
    return statuses[0], json.loads(handler.wfile.getvalue())


def test_rest_http_route_uses_the_same_run_bound_projection(monkeypatch):
    report = _report()
    log = ExecutionLog(now_fn=lambda: 1_800_000_000.0, run_id="hermes-http")
    log.record("ingestion.collect", params={
        "coin": "BTC", "data_mode": "live", "llm_mode": "off",
    })
    monkeypatch.setattr(web, "_dedup_analyze_call", lambda *_: (report, [], log))
    monkeypatch.setattr(web, "_analyze_enforce_caller_rate_limit", lambda *_: None)
    monkeypatch.setattr(web, "_analyze_online_stance_force_offline_for_caller", lambda *_: False)
    status, response = _http_get("/api/analyze?coin=BTC&q=fixture&sample=1")
    assert status == 200
    cap = response["data"]["execution_capabilities"]
    assert cap["requested"] == {"data_mode": "live", "llm_mode": "off"}
    assert cap["references"]["execution_run_id"] == "hermes-http"
    _assert_actual_unknown(cap)


def test_comparison_shared_log_cannot_claim_either_report_used_model():
    log = ExecutionLog(now_fn=lambda: 1_800_000_000.0, run_id="hermes-shared")
    log.record("bedrock.complete", params={
        "step": 3, "task": "narrative_with_citations",
        "llm_active": True, "outcome": "completed",
    })
    result = SimpleNamespace(report_a=_report(), report_b=_report("ETH"),
                             evidence_a=[], evidence_b=[], log=log, comparison=None)
    payload = web._build_comparison_json_payload(result)
    for suffix in ("a", "b"):
        cap = payload["execution_capabilities_" + suffix]
        _assert_actual_unknown(cap)
        assert cap["narration"]["model_invoked"] is None
        assert "ambiguous_execution_scope" in cap["reason_codes"]


def test_snapshot_reprojects_after_public_event_filter_and_ignores_prefilled_capability(monkeypatch):
    log = ExecutionLog(now_fn=lambda: 1_800_000_000.0, run_id="hermes-history")
    log.record("bedrock.complete", params={
        "step": 1, "llm_active": True, "api_key": "DO_NOT_PROJECT",
    })
    stored = {"report": dataclasses.asdict(_report()), "execution": log.manifest(),
              "execution_log": log.events,
              "execution_capabilities": {"extraction": {"status": "model"},
                                         "api_key": "DO_NOT_PROJECT"}}

    class Flow:
        def __init__(self, *, readonly):
            assert readonly

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def latest(self, *_):
            return copy.deepcopy(stored)

    monkeypatch.setitem(sys.modules, "trustforge.analysis_flow",
                        SimpleNamespace(AnalysisFlow=Flow, MODES={"risk"}))
    status, body = web._handle_api_analysis_snapshot({"coin": ["BTC"], "mode": ["risk"]})
    assert status == 200
    data = json.loads(body)["data"]
    cap = data["execution_capabilities"]
    _assert_actual_unknown(cap)
    assert cap["extraction"]["model_invoked"] is None
    assert cap["requested"] == {"data_mode": "unknown", "llm_mode": "unknown"}
    assert "DO_NOT_PROJECT" not in json.dumps(cap)
    assert stored["execution_capabilities"]["extraction"]["status"] == "model"


def test_comparison_snapshot_projects_each_report_reference_separately(monkeypatch):
    snapshots = {}
    for coin in ("BTC", "ETH"):
        report = dataclasses.asdict(_report(coin))
        report.update(run_id="job-" + coin, snapshot_id="snapshot-" + coin)
        log = ExecutionLog(now_fn=lambda: 1_800_000_000.0, run_id="hermes-" + coin)
        log.record("ingestion.collect", params={
            "coin": coin, "data_mode": "live", "llm_mode": "bedrock",
        })
        snapshots[coin] = {
            "version": "fixture", "report": report, "evidence": [],
            "trust_radar": {}, "trust_components_aggregate": {}, "price_provenance": {},
            "execution": log.manifest(), "execution_log": log.events,
            "execution_capabilities": {"narration": {"status": "model"}},
        }

    class Flow:
        def __init__(self, *, readonly):
            assert readonly

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def latest(self, coin, *_):
            return copy.deepcopy(snapshots[coin])

    monkeypatch.setitem(sys.modules, "trustforge.analysis_flow", SimpleNamespace(AnalysisFlow=Flow))
    status, response = _http_get("/api/comparison-snapshot?coin=BTC&coin2=ETH&q=fixture")
    assert status == 200
    for suffix, coin in (("a", "BTC"), ("b", "ETH")):
        cap = response["data"]["execution_capabilities_" + suffix]
        assert cap["references"] == {
            "execution_run_id": "hermes-" + coin, "report_run_id": "job-" + coin,
            "snapshot_id": "snapshot-" + coin,
        }
        # History's public event filter removed private requested-mode params.
        assert cap["requested"] == {"data_mode": "unknown", "llm_mode": "unknown"}
        _assert_actual_unknown(cap)
