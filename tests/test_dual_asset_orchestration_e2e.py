"""E2E tests for #1406 dual-asset formal comparison orchestration.

Uses ``tmp_path`` for all data/ledger/SQLite/JSON state and an OS-assigned
ephemeral loopback port (never 5173/8799).  No external network or AWS calls.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from trustforge.analysis_intent import IntentValidationError
from trustforge.dual_asset_orchestration import (
    BudgetGuardDualAdmission,
    ChildAnalysisResult,
    DualAssetIdempotencyConflict,
    DualAssetOrchestrator,
    JsonDualAssetIdempotencyStore,
    NonDualAssetPlanError,
    PipelineChildRunner,
)
from trustforge.formal_budget_reservation import SqliteFormalBudgetAuthority


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("TRUSTFORGE_ENV", "test")
    monkeypatch.setenv("TRUSTFORGE_DISABLE_ADMIN_CONFIG", "1")
    monkeypatch.setenv("TRUSTFORGE_BEDROCK_DAILY_USD_CAP", "3.0")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_BUDGET_SQLITE_PATH", str(tmp_path / "budget.db"))
    monkeypatch.setenv("TRUSTFORGE_COST_LEDGER_PATH", str(tmp_path / "cost_ledger.jsonl"))
    monkeypatch.setenv("TRUSTFORGE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("TRUSTFORGE_SOURCE_ARCHIVE_PATH", str(tmp_path / "source_archive.db"))
    monkeypatch.setenv("TRUSTFORGE_LEASE_PATH", str(tmp_path / "leases.json"))
    monkeypatch.setenv("CACHE_BACKEND", "json")
    monkeypatch.delenv("TRUSTFORGE_BUDGET_GUARD_BACKEND", raising=False)
    return tmp_path


def test_e2e_offline_formal_dual_asset_comparison_and_restart_replay(
    isolated_env: Path,
) -> None:
    store_path = isolated_env / "idem.json"
    orchestrator = DualAssetOrchestrator(
        child_runner=PipelineChildRunner(offline=True),
        idempotency_store=JsonDualAssetIdempotencyStore(store_path),
    )

    result = orchestrator.compile_and_run(
        "比較 BTC 與 ETH",
        ["BTC", "ETH"],
        idempotency_key="e2e-offline-1",
        caller_scope="e2e",
    )

    assert result.status == "complete"
    assert result.coverage.status == "complete"
    assert result.is_complete is True
    assert result.replayed is False
    child_a, child_b = result.children
    assert child_a is not None and child_b is not None
    assert child_a.asset == "BTC" and child_b.asset == "ETH"
    assert child_a.child_job_id != child_b.child_job_id
    assert child_a.run_id.startswith("hermes-") and child_b.run_id.startswith("hermes-")
    assert child_a.run_id != child_b.run_id
    assert child_a.claims and child_b.claims
    assert all(claim.claim_id.startswith("clm1:") for claim in (*child_a.claims, *child_b.claims))
    assert result.synthesis is not None
    assert set(result.synthesis.claim_ids) <= set(child_a.claim_ids) | set(child_b.claim_ids)
    assert set(result.synthesis.a_claim_ids) <= set(child_a.claim_ids)
    assert set(result.synthesis.b_claim_ids) <= set(child_b.claim_ids)

    # Shared SQLite budget authority holds two settled child reservations.
    with sqlite3.connect(isolated_env / "budget.db") as db:
        rows = db.execute(
            "SELECT state, count(*) FROM formal_budget_reservation GROUP BY state"
        ).fetchall()
    assert rows == [("settled", 2)]

    # A brand-new orchestrator instance replays from JSON without re-running children.
    restarted = DualAssetOrchestrator(
        child_runner=PipelineChildRunner(offline=True),
        idempotency_store=JsonDualAssetIdempotencyStore(store_path),
    )
    replay = restarted.compile_and_run(
        "比較 BTC 與 ETH",
        ["BTC", "ETH"],
        idempotency_key="e2e-offline-1",
        caller_scope="e2e",
    )
    assert replay.replayed is True
    assert replay.parent_job_id == result.parent_job_id
    assert replay.child_job_ids == result.child_job_ids
    assert replay.run_ids == result.run_ids

    # New intent -> entirely fresh identifiers.
    fresh = restarted.compile_and_run(
        "Compare BTC and ETH",
        ["BTC", "ETH"],
        idempotency_key="e2e-offline-2",
        caller_scope="e2e",
    )
    assert fresh.parent_job_id != result.parent_job_id
    assert fresh.child_job_ids != result.child_job_ids
    assert set(fresh.run_ids).isdisjoint(result.run_ids)


def _post_json(url: str, payload: dict) -> tuple[int, dict]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_e2e_http_dual_asset_endpoint_on_ephemeral_port(isolated_env: Path) -> None:
    orchestrator = DualAssetOrchestrator(
        child_runner=PipelineChildRunner(offline=True),
        idempotency_store=JsonDualAssetIdempotencyStore(isolated_env / "http-idem.json"),
    )

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - stdlib handler name
            if self.path != "/v1/dual-asset/comparisons":
                self.send_response(404)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            try:
                result = orchestrator.compile_and_run(
                    body["question"],
                    body["assets"],
                    idempotency_key=body["idempotency_key"],
                    caller_scope=body.get("scope", "http-e2e"),
                )
            except (NonDualAssetPlanError, IntentValidationError):
                status, payload = 422, {"ok": False, "error": "non_dual_asset_plan"}
            except DualAssetIdempotencyConflict:
                status, payload = 409, {"ok": False, "error": "idempotency_conflict"}
            else:
                status, payload = 200, {"ok": True, "data": result.to_dict()}
            encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *_args) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    assert port > 0 and port not in {5173, 8799}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}/v1/dual-asset/comparisons"
    try:
        code, first = _post_json(
            url,
            {
                "question": "比較 BTC 與 ETH",
                "assets": ["BTC", "ETH"],
                "idempotency_key": "http-1",
            },
        )
        assert code == 200 and first["ok"] is True
        data = first["data"]
        assert data["status"] == "complete"
        assert data["complete"] is True
        assert len(data["run_ids"]) == 2
        assert len(set(data["child_job_ids"])) == 2
        assert data["synthesis"]["a_claim_ids"]
        assert data["synthesis"]["b_claim_ids"]

        code, replay = _post_json(
            url,
            {
                "question": "比較 BTC 與 ETH",
                "assets": ["BTC", "ETH"],
                "idempotency_key": "http-1",
            },
        )
        assert code == 200
        assert replay["data"]["replayed"] is True
        assert replay["data"]["parent_job_id"] == data["parent_job_id"]

        code, english = _post_json(
            url,
            {
                "question": "Compare BTC and ETH",
                "assets": ["BTC", "ETH"],
                "idempotency_key": "http-en-1",
            },
        )
        assert code == 200 and english["data"]["status"] == "complete"

        for bad_question, bad_assets in (
            ("比較 BTC 與 ETH 價格差異", ["BTC", "ETH"]),
            ("比較 BTC 與 BTC", ["BTC", "BTC"]),
            ("比較 BTC 與 ETH 的新聞與社群情緒", ["BTC", "ETH"]),
        ):
            code, rejected = _post_json(
                url,
                {
                    "question": bad_question,
                    "assets": bad_assets,
                    "idempotency_key": f"bad-{bad_question}",
                },
            )
            assert code == 422
            assert rejected == {"ok": False, "error": "non_dual_asset_plan"}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_e2e_atomic_budget_denial_runs_neither_child(isolated_env: Path) -> None:
    authority = SqliteFormalBudgetAuthority(isolated_env / "tight-budget.db", environment="test")
    admission = BudgetGuardDualAdmission(
        authority=authority, cap_fn=lambda: 0.05, spent_fn=lambda: 0.0
    )
    orchestrator = DualAssetOrchestrator(
        child_runner=PipelineChildRunner(offline=True),
        admission=admission,
        cost_per_child_usd=0.04,
        idempotency_store=JsonDualAssetIdempotencyStore(isolated_env / "denied-idem.json"),
    )

    result = orchestrator.compile_and_run(
        "比較 BTC 與 ETH",
        ["BTC", "ETH"],
        idempotency_key="e2e-denied",
        caller_scope="e2e",
    )

    assert result.status == "failed"
    assert result.run_ids == ()
    assert result.children == (None, None)
    assert result.synthesis is None
    with sqlite3.connect(isolated_env / "tight-budget.db") as db:
        states = [row[0] for row in db.execute("SELECT state FROM formal_budget_reservation")]
        reserved_total = db.execute("SELECT reserved_total FROM formal_budget_day").fetchone()[0]
    assert states == ["released"]
    assert float(reserved_total) == 0.0


def test_e2e_partial_when_one_child_has_insufficient_evidence(isolated_env: Path) -> None:
    real_runner = PipelineChildRunner(offline=True)

    class PartialRunner:
        def run_child(self, request) -> ChildAnalysisResult:
            result = real_runner.run_child(request)
            if request.side == "b":
                return ChildAnalysisResult(
                    child_job_id=result.child_job_id,
                    side=result.side,
                    asset=result.asset,
                    status="insufficient_data",
                    run_id=result.run_id,
                    execution_log_id=result.execution_log_id,
                    claims=(),
                    reason="social_sample_too_small",
                    actual_cost_usd=result.actual_cost_usd,
                    confidence=0.0,
                    report=result.report,
                )
            return result

    orchestrator = DualAssetOrchestrator(
        child_runner=PartialRunner(),
        idempotency_store=JsonDualAssetIdempotencyStore(isolated_env / "partial-idem.json"),
    )
    result = orchestrator.compile_and_run(
        "比較 BTC 與 ETH",
        ["BTC", "ETH"],
        idempotency_key="e2e-partial",
        caller_scope="e2e",
    )

    assert result.status == "partial"
    assert result.is_complete is False
    assert result.synthesis is None
    child_a, child_b = result.children
    assert child_a is not None and child_a.status == "answered" and child_a.claims
    assert child_b is not None and child_b.status == "insufficient_data"
    by_name = {item.deliverable: item.status for item in result.coverage.items}
    assert by_name == {
        "asset_report_a": "answered",
        "asset_report_b": "insufficient_data",
        "comparison_summary": "insufficient_data",
    }
