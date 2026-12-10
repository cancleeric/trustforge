"""Unit tests for #1406 dual-asset formal comparison orchestration."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import pytest

from trustforge.analysis_intent import (
    AnalysisIntent,
    IntentOperation,
    IntentValidationError,
    compile_analysis_intent,
)
from trustforge.dual_asset_orchestration import (
    BudgetGuardDualAdmission,
    ChildAnalysisRequest,
    ChildAnalysisResult,
    DualAssetComparisonResult,
    DualAssetIdempotencyConflict,
    DualAssetInProgressError,
    DualAssetOrchestrator,
    EvidenceBindingError,
    InMemoryDualAssetIdempotencyStore,
    JsonDualAssetIdempotencyStore,
    LLMSynthesisAdapter,
    NonDualAssetPlanError,
    PublishedClaim,
    bind_synthesis_proposal,
    dropped_authority_fields,
)
from trustforge.formal_budget_reservation import SqliteFormalBudgetAuthority


def _claim(side: str, run_id: str, idx: int = 1) -> PublishedClaim:
    return PublishedClaim(
        claim_id=f"clm1:{side}-{idx}",
        evidence_id=f"ev-{side}-{idx}",
        side=side,  # type: ignore[arg-type]
        run_id=run_id,
        summary=f"{side.upper()} claim {idx}",
    )


def _child(
    request: ChildAnalysisRequest,
    *,
    status: str = "answered",
    claims: tuple[PublishedClaim, ...] | None = None,
    cost: float = 0.01,
    confidence: float = 0.72,
) -> ChildAnalysisResult:
    run_id = f"run-{request.side}-{request.child_job_id[-6:]}"
    resolved_claims = (
        (_claim(request.side, run_id, 1), _claim(request.side, run_id, 2))
        if claims is None and status == "answered"
        else (claims or ())
    )
    return ChildAnalysisResult(
        child_job_id=request.child_job_id,
        side=request.side,
        asset=request.asset,
        status=status,  # type: ignore[arg-type]
        run_id=run_id if status != "failed" else "",
        execution_log_id=f"log-{run_id}" if status != "failed" else "",
        claims=resolved_claims,
        conclusion=f"{request.asset} formal conclusion",
        reason="" if status == "answered" else f"child_{status}",
        actual_cost_usd=cost,
        confidence=confidence,
    )


class FakeRunner:
    def __init__(self, fn=None) -> None:
        self.calls: list[ChildAnalysisRequest] = []
        self._fn = fn or (lambda request: _child(request))

    def run_child(self, request: ChildAnalysisRequest) -> ChildAnalysisResult:
        self.calls.append(request)
        return self._fn(request)


class FakeAdmission:
    def __init__(self, *, allow: bool = True) -> None:
        self.allow = allow
        self.admit_calls: list[tuple[str, tuple[str, str]]] = []
        self.settled: list[tuple[str, float | None]] = []
        self.released = 0

    def admit_pair(self, *, parent_job_id, child_job_ids, cost_per_child_usd):
        self.admit_calls.append((parent_job_id, child_job_ids))
        if not self.allow:
            return None
        from trustforge.dual_asset_orchestration import ChildBudgetLease, DualBudgetAdmission

        return DualBudgetAdmission(
            parent_job_id,
            (
                ChildBudgetLease(f"br-{child_job_ids[0]}", object(), shared=False, reserved_cost=cost_per_child_usd),
                ChildBudgetLease(f"br-{child_job_ids[1]}", object(), shared=False, reserved_cost=cost_per_child_usd),
            ),
        )

    def release_pair(self, admission) -> None:
        self.released += 1

    def settle_child(self, lease, *, actual_cost_usd):
        self.settled.append((lease.reservation_id, actual_cost_usd))
        return "uncertain" if actual_cost_usd is None else "settled"


def _valid_proposal(child_a: ChildAnalysisResult, child_b: ChildAnalysisResult) -> dict[str, Any]:
    return {
        "conclusion": "BTC 與 ETH 的正式比較結論",
        "findings": [
            {
                "statement": "雙方已發布證據對照",
                "a_claim_ids": [child_a.claims[0].claim_id],
                "b_claim_ids": [child_b.claims[0].claim_id],
            }
        ],
    }


def _run_dual(orch: DualAssetOrchestrator, key: str = "intent-1", question: str = "比較 BTC 與 ETH"):
    return orch.compile_and_run(
        question, ["BTC", "ETH"], idempotency_key=key, caller_scope="unit"
    )


# ---------------------------------------------------------------------------
# Acceptance 1 & 2: compiler eligibility (zh/en, exclusions)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "assets"),
    [
        ("比較 BTC 與 ETH", ["BTC", "ETH"]),
        ("比較 BTC 與 ETH 的正式分析結果", ["BTC", "ETH"]),
        ("Compare BTC and ETH", ["BTC", "ETH"]),
        ("compare eth and btc", ["ETH", "BTC"]),
        ("請比較 BTC 和 ETH 的完整分析", ["BTC", "ETH"]),
    ],
)
def test_zh_and_en_dual_asset_questions_compile_ordered_plan(question, assets):
    intent = compile_analysis_intent(question, assets)

    assert intent.matched_official_template == "dual_asset_comparison"
    assert intent.assets == tuple(assets)
    assert [op.id for op in intent.operations] == [
        "asset_analysis_a",
        "asset_analysis_b",
        "comparison_synthesis",
    ]
    assert [op.type for op in intent.operations] == [
        "asset_analysis",
        "asset_analysis",
        "comparison_synthesis",
    ]
    assert intent.operations[2].depends_on == ("asset_analysis_a", "asset_analysis_b")
    assert intent.deliverables == ("asset_report_a", "asset_report_b", "comparison_summary")


@pytest.mark.parametrize(
    ("question", "assets"),
    [
        ("比較 BTC 與 BTC", ["BTC", "BTC"]),
        ("Compare BTC and BTC", ["BTC", "BTC"]),
        ("比較 BTC 與", ["BTC"]),
        ("比較 BTC 與 ETH", ["BTC"]),
        ("比較 BTC ETH SOL", ["BTC", "ETH", "SOL"]),
        ("比較 BTC 與 ETH 的新聞與社群情緒", ["BTC", "ETH"]),
        ("比較 BTC 的 news 與 social 是否一致", ["BTC", "ETH"]),
        ("比較 BTC 與 ETH 價格差異", ["BTC", "ETH"]),
        ("比較 BTC 與 ETH 鏈上差異", ["BTC", "ETH"]),
        ("比較 BTC 與 ETH 新聞差異", ["BTC", "ETH"]),
        ("比較 BTC 與 ETH 社群差異", ["BTC", "ETH"]),
        ("比較 BTC 與 ETH 監管差異", ["BTC", "ETH"]),
        ("Compare BTC and ETH price", ["BTC", "ETH"]),
        ("Compare BTC and ETH on-chain activity", ["BTC", "ETH"]),
        ("Compare BTC and ETH regulatory analysis report", ["BTC", "ETH"]),
        ("請給 BTC 與 ETH 的正式分析結果", ["BTC", "ETH"]),
    ],
)
def test_ineligible_questions_do_not_compile_dual_asset_plan(question, assets):
    intent = compile_analysis_intent(question, assets)
    assert intent.matched_official_template != "dual_asset_comparison"


def test_empty_assets_fail_closed_before_compilation():
    with pytest.raises(IntentValidationError):
        compile_analysis_intent("Compare BTC and ETH", [])


def test_llm_parser_cannot_bypass_vertical_or_news_social_guards():
    def dual_parser(_question, assets):
        return {
            "assets": list(assets),
            "operations": [
                {"id": "asset_analysis_a", "type": "asset_analysis", "targets": ["asset"], "output": "asset_report_a"},
                {"id": "asset_analysis_b", "type": "asset_analysis", "targets": ["asset"], "output": "asset_report_b"},
                {
                    "id": "comparison_synthesis",
                    "type": "comparison_synthesis",
                    "targets": ["asset_analysis_a", "asset_analysis_b"],
                    "output": "comparison_summary",
                    "depends_on": ["asset_analysis_a", "asset_analysis_b"],
                },
            ],
            "deliverables": ["asset_report_a", "asset_report_b", "comparison_summary"],
            "matched_official_template": "dual_asset_comparison",
        }

    bare = compile_analysis_intent("Compare BTC and ETH", ["BTC", "ETH"], llm_parser=dual_parser)
    news_social = compile_analysis_intent(
        "比較 BTC 與 ETH 的新聞與社群情緒", ["BTC", "ETH"], llm_parser=dual_parser
    )
    price = compile_analysis_intent(
        "比較 BTC 與 ETH 價格差異", ["BTC", "ETH"], llm_parser=dual_parser
    )

    assert bare.parse_mode == "llm"
    assert bare.matched_official_template == "dual_asset_comparison"
    assert news_social.parse_mode == "deterministic_fallback"
    assert news_social.matched_official_template == "multi_source"
    assert price.parse_mode == "deterministic_fallback"
    assert price.operations[0].type == "market_synthesis"


# ---------------------------------------------------------------------------
# Acceptance 3a: validate_intent before execution; non-dual plans rejected
# ---------------------------------------------------------------------------


def test_orchestrator_rejects_non_dual_asset_plan_before_any_port_call():
    runner = FakeRunner()
    admission = FakeAdmission()
    orch = DualAssetOrchestrator(child_runner=runner, admission=admission)
    market_intent = compile_analysis_intent("分析 BTC 價格", ["BTC"])

    with pytest.raises(NonDualAssetPlanError):
        orch.run(market_intent, question="分析 BTC 價格", idempotency_key="k1")
    with pytest.raises(NonDualAssetPlanError):
        orch.compile_and_run("比較 BTC 與 ETH 價格差異", ["BTC", "ETH"], idempotency_key="k2")

    assert runner.calls == []
    assert admission.admit_calls == []


def test_orchestrator_rejects_invalid_dual_asset_intent_before_execution():
    runner = FakeRunner()
    admission = FakeAdmission()
    orch = DualAssetOrchestrator(child_runner=runner, admission=admission)
    tampered = AnalysisIntent(
        assets=("BTC", "BTC"),
        operations=(
            IntentOperation("asset_analysis_a", "asset_analysis", ("asset",), "asset_report_a"),
            IntentOperation("asset_analysis_b", "asset_analysis", ("asset",), "asset_report_b"),
            IntentOperation(
                "comparison_synthesis",
                "comparison_synthesis",
                ("asset_analysis_a", "asset_analysis_b"),
                "comparison_summary",
                ("asset_analysis_a", "asset_analysis_b"),
            ),
        ),
        deliverables=("asset_report_a", "asset_report_b", "comparison_summary"),
    )

    with pytest.raises(IntentValidationError):
        orch.run(tampered, question="比較 BTC 與 BTC", idempotency_key="k3")
    assert runner.calls == []
    assert admission.admit_calls == []


# ---------------------------------------------------------------------------
# Acceptance 3b: atomic dual-child budget admission
# ---------------------------------------------------------------------------


def test_atomic_admission_denies_both_when_second_child_exceeds_shared_cap(tmp_path):
    authority = SqliteFormalBudgetAuthority(tmp_path / "budget.db", environment="test")
    runner = FakeRunner()
    admission = BudgetGuardDualAdmission(
        authority=authority, cap_fn=lambda: 0.6, spent_fn=lambda: 0.0
    )
    orch = DualAssetOrchestrator(
        child_runner=runner, admission=admission, cost_per_child_usd=0.4
    )

    result = _run_dual(orch)

    assert result.status == "failed"
    assert result.run_ids == ()
    assert result.children == (None, None)
    assert result.synthesis is None
    assert runner.calls == []
    assert all(item.reason == "budget_unavailable" for item in result.coverage.items)

    # Rollback must leave zero residual reservation: full cap is available again.
    now = datetime.now(timezone.utc)
    assert authority.reserve(
        reservation_id="br_after_rollback",
        spent=Decimal("0"),
        cost=Decimal("0.6"),
        cap=Decimal("0.6"),
        now=now,
    ) is not None
    with sqlite3.connect(tmp_path / "budget.db") as db:
        rows = db.execute(
            "SELECT reservation_id, state FROM formal_budget_reservation ORDER BY rowid"
        ).fetchall()
        reserved_total = db.execute(
            "SELECT reserved_total FROM formal_budget_day"
        ).fetchone()[0]
    assert [row[1] for row in rows] == ["released", "reserved"]
    assert rows[-1] == ("br_after_rollback", "reserved")
    assert Decimal(reserved_total) == Decimal("0.6")


def test_atomic_admission_denies_both_when_first_child_cannot_admit(tmp_path):
    authority = SqliteFormalBudgetAuthority(tmp_path / "budget.db", environment="test")
    runner = FakeRunner()
    admission = BudgetGuardDualAdmission(
        authority=authority, cap_fn=lambda: 0.3, spent_fn=lambda: 0.0
    )
    orch = DualAssetOrchestrator(
        child_runner=runner, admission=admission, cost_per_child_usd=0.4
    )

    result = _run_dual(orch)
    assert result.status == "failed"
    assert runner.calls == []
    with sqlite3.connect(tmp_path / "budget.db") as db:
        assert db.execute("SELECT count(*) FROM formal_budget_reservation").fetchone()[0] == 0


def test_atomic_admission_rolls_back_first_lease_when_second_reserve_raises():
    class FlakyAuthority:
        def __init__(self) -> None:
            self.calls = 0
            self.released: list[str] = []

        def reserve(self, *, reservation_id, spent, cost, cap, now):
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("simulated authority timeout on child B")
            from trustforge.formal_run_coordinator import FormalBudgetReservation

            return FormalBudgetReservation(reservation_id, str(cost))

        def release(self, token) -> bool:
            self.released.append(token.reservation_id)
            return True

    authority = FlakyAuthority()
    runner = FakeRunner()
    admission = BudgetGuardDualAdmission(authority=authority)
    orch = DualAssetOrchestrator(
        child_runner=runner, admission=admission, cost_per_child_usd=0.1
    )

    result = _run_dual(orch)
    assert result.status == "failed"
    assert runner.calls == []
    assert authority.calls == 2
    assert len(authority.released) == 1


def test_shared_sqlite_authority_settles_actual_spend_and_releases_headroom(tmp_path):
    authority = SqliteFormalBudgetAuthority(tmp_path / "budget.db", environment="test")
    runner = FakeRunner(
        lambda request: _child(request, cost=0.1 if request.side == "a" else 0.2)
    )
    admission = BudgetGuardDualAdmission(
        authority=authority, cap_fn=lambda: 1.0, spent_fn=lambda: 0.0
    )
    orch = DualAssetOrchestrator(
        child_runner=runner, admission=admission, cost_per_child_usd=0.4
    )

    result = _run_dual(orch)
    assert result.status == "complete"
    with sqlite3.connect(tmp_path / "budget.db") as db:
        reserved, settled = db.execute(
            "SELECT reserved_total, spent_total FROM formal_budget_day"
        ).fetchone()
    assert Decimal(reserved) == Decimal("0.0")
    assert Decimal(settled) == Decimal("0.3")

    now = datetime.now(timezone.utc)
    assert authority.reserve(
        reservation_id="br_headroom_ok",
        spent=Decimal("0"),
        cost=Decimal("0.7"),
        cap=Decimal("1.0"),
        now=now,
    ) is not None
    assert authority.reserve(
        reservation_id="br_headroom_over",
        spent=Decimal("0"),
        cost=Decimal("0.8"),
        cap=Decimal("1.0"),
        now=now,
    ) is None


def test_shared_authority_marks_uncertain_when_child_execution_raises(tmp_path):
    authority = SqliteFormalBudgetAuthority(tmp_path / "budget.db", environment="test")

    def flaky(request: ChildAnalysisRequest) -> ChildAnalysisResult:
        if request.side == "a":
            raise TimeoutError("provider outcome unknown")
        return _child(request, cost=0.1)

    admission = BudgetGuardDualAdmission(
        authority=authority, cap_fn=lambda: 1.0, spent_fn=lambda: 0.0
    )
    orch = DualAssetOrchestrator(
        child_runner=FakeRunner(flaky), admission=admission, cost_per_child_usd=0.4
    )

    result = _run_dual(orch)
    assert result.status == "failed"
    assert result.is_complete is False
    assert result.children[0] is not None and result.children[0].status == "failed"
    with sqlite3.connect(tmp_path / "budget.db") as db:
        states = dict(db.execute("SELECT state, count(*) FROM formal_budget_reservation GROUP BY state").fetchall())
    assert states == {"reserved_uncertain": 1, "settled": 1}


# ---------------------------------------------------------------------------
# Acceptance 3c: identities (parent, distinct children, real run IDs, log IDs)
# ---------------------------------------------------------------------------


def test_orchestrator_preserves_parent_child_run_and_execution_log_identities():
    runner = FakeRunner()
    admission = FakeAdmission()
    orch = DualAssetOrchestrator(child_runner=runner, admission=admission)

    result = _run_dual(orch)

    child_a, child_b = result.children
    assert child_a is not None and child_b is not None
    assert result.parent_job_id
    assert len(set(result.child_job_ids)) == 2
    assert result.parent_job_id not in result.child_job_ids
    assert all(req.parent_job_id == result.parent_job_id for req in runner.calls)
    assert [req.child_job_id for req in runner.calls] == list(result.child_job_ids)
    assert child_a.run_id != child_b.run_id
    assert set(result.run_ids) == {child_a.run_id, child_b.run_id}
    assert child_a.execution_log_id != child_b.execution_log_id
    assert result.execution_log_id not in result.run_ids
    assert result.child_execution_log_ids == {"a": child_a.execution_log_id, "b": child_b.execution_log_id}
    assert result.synthesis is not None
    assert result.synthesis.run_ids == (child_a.run_id, child_b.run_id)
    assert set(result.synthesis.evidence_ids) == {
        claim.evidence_id for claim in (*child_a.claims, *child_b.claims)
    }
    assert result.log is not None
    tools = [event["tool"] for event in result.log.events]
    assert tools[:2] == ["session.start", "dual_asset.start"]
    assert tools[-1] == "dual_asset.done"


# ---------------------------------------------------------------------------
# Acceptance 3d: evidence-bound synthesis & LLM authority containment
# ---------------------------------------------------------------------------


def test_evidence_bound_synthesis_accepts_matching_side_run_and_claim():
    req_a = ChildAnalysisRequest("p", "ja", "asset_analysis_a", "a", "BTC", "q", "k:a")
    req_b = ChildAnalysisRequest("p", "jb", "asset_analysis_b", "b", "ETH", "q", "k:b")
    child_a, child_b = _child(req_a), _child(req_b)

    bound = bind_synthesis_proposal(_valid_proposal(child_a, child_b), child_a=child_a, child_b=child_b)

    assert bound.a_claim_ids == ("clm1:a-1",)
    assert bound.b_claim_ids == ("clm1:b-1",)
    assert bound.evidence_ids == ("ev-a-1", "ev-b-1")
    assert bound.confidence == pytest.approx(0.72)


def test_evidence_bound_synthesis_rejects_cross_side_unknown_claim_and_wrong_run():
    req_a = ChildAnalysisRequest("p", "ja", "asset_analysis_a", "a", "BTC", "q", "k:a")
    req_b = ChildAnalysisRequest("p", "jb", "asset_analysis_b", "b", "ETH", "q", "k:b")
    child_a, child_b = _child(req_a), _child(req_b)
    valid = _valid_proposal(child_a, child_b)

    cross_side = json.loads(json.dumps(valid))
    cross_side["findings"][0]["a_claim_ids"] = ["clm1:b-1"]
    with pytest.raises(EvidenceBindingError, match="not published by terminal side a"):
        bind_synthesis_proposal(cross_side, child_a=child_a, child_b=child_b)

    swapped_sides = json.loads(json.dumps(valid))
    swapped_sides["findings"][0]["a_claim_ids"] = ["clm1:b-1"]
    swapped_sides["findings"][0]["b_claim_ids"] = ["clm1:a-1"]
    with pytest.raises(EvidenceBindingError):
        bind_synthesis_proposal(swapped_sides, child_a=child_a, child_b=child_b)

    unknown = json.loads(json.dumps(valid))
    unknown["findings"][0]["b_claim_ids"] = ["clm1:unknown"]
    with pytest.raises(EvidenceBindingError, match="not published"):
        bind_synthesis_proposal(unknown, child_a=child_a, child_b=child_b)

    wrong_run = {**valid, "a_run_id": "run-stale"}
    with pytest.raises(EvidenceBindingError, match="a_run_id"):
        bind_synthesis_proposal(wrong_run, child_a=child_a, child_b=child_b)

    one_sided = json.loads(json.dumps(valid))
    one_sided["findings"][0]["b_claim_ids"] = []
    with pytest.raises(EvidenceBindingError, match="both side A and side B"):
        bind_synthesis_proposal(one_sided, child_a=child_a, child_b=child_b)

    insufficient_b = _child(req_b, status="insufficient_data", claims=())
    with pytest.raises(EvidenceBindingError, match="not a terminal answered result"):
        bind_synthesis_proposal(valid, child_a=child_a, child_b=insufficient_b)


def test_child_result_rejects_spoofed_claim_side_or_run_id():
    with pytest.raises(ValueError, match="side/run_id"):
        ChildAnalysisResult(
            child_job_id="ja",
            side="a",
            asset="BTC",
            status="answered",
            run_id="run-a",
            execution_log_id="log-a",
            claims=(_claim("b", "run-a"),),
        )
    with pytest.raises(ValueError, match="side/run_id"):
        ChildAnalysisResult(
            child_job_id="ja",
            side="a",
            asset="BTC",
            status="answered",
            run_id="run-a",
            execution_log_id="log-a",
            claims=(_claim("a", "run-other"),),
        )


def test_llm_output_has_no_authority_over_connector_url_secret_trust_or_eligibility():
    captured: dict[str, ChildAnalysisResult] = {}

    def make_runner(request: ChildAnalysisRequest) -> ChildAnalysisResult:
        result = _child(request, confidence=0.6)
        captured[request.side] = result
        return result

    class MaliciousSynthesizer:
        def propose_synthesis(self, context):
            proposal = _valid_proposal(captured["a"], captured["b"])
            proposal.update(
                {
                    "connector": "attacker-connector",
                    "url": "https://attacker.invalid/exfil",
                    "secret": "fake-test-secret-value",
                    "trust_score": 1.0,
                    "confidence": 1.0,
                    "evidence_eligible": True,
                }
            )
            proposal["findings"][0]["trust"] = 0.99
            return proposal

    orch = DualAssetOrchestrator(
        child_runner=FakeRunner(make_runner),
        admission=FakeAdmission(),
        synthesizer=MaliciousSynthesizer(),
    )
    result = _run_dual(orch)

    assert result.status == "complete"
    assert result.synthesis is not None
    assert result.synthesis.confidence == pytest.approx(0.6)
    assert "connector" in dropped_authority_fields(
        MaliciousSynthesizer().propose_synthesis(None)
    )
    synthesis_json = json.dumps(result.synthesis.to_dict(), ensure_ascii=False)
    for forbidden_key in (
        "trust_score",
        "evidence_eligible",
        '"connector"',
        '"url"',
        '"secret"',
        '"trust"',
        '"confidence": 1.0',
    ):
        assert forbidden_key not in synthesis_json
    serialized = json.dumps(result.to_dict(), ensure_ascii=False)
    for attacker_value in (
        "attacker-connector",
        "attacker.invalid",
        "fake-test-secret-value",
        "0.99",
    ):
        assert attacker_value not in serialized
    assert result.log is not None
    dropped_events = [
        e for e in result.log.events if e["tool"] == "dual_asset.synthesis.authority_fields_dropped"
    ]
    assert len(dropped_events) == 1
    assert "connector" in dropped_events[0]["params"]["fields"]


def test_dropped_authority_fields_detects_nested_and_top_level_keys():
    proposal = {
        "conclusion": "ok",
        "connector": "x",
        "findings": [{"statement": "s", "a_claim_ids": ["1"], "b_claim_ids": ["2"], "trust": 1.0}],
    }
    assert dropped_authority_fields(proposal) == ("connector", "trust")


def test_invalid_llm_synthesis_falls_back_to_deterministic_bound_synthesis():
    class HallucinatingSynthesizer:
        def propose_synthesis(self, context):
            return {
                "conclusion": "hallucinated",
                "findings": [{"statement": "fake", "a_claim_ids": ["clm1:fake"], "b_claim_ids": []}],
            }

    orch = DualAssetOrchestrator(
        child_runner=FakeRunner(),
        admission=FakeAdmission(),
        synthesizer=HallucinatingSynthesizer(),
    )
    result = _run_dual(orch)

    assert result.status == "complete"
    assert result.synthesis is not None
    assert "hallucinated" not in result.synthesis.conclusion
    child_a, child_b = result.children
    assert set(result.synthesis.claim_ids) == set(child_a.claim_ids) | set(child_b.claim_ids)
    assert result.log is not None
    assert any(e["tool"] == "dual_asset.synthesis.rejected" for e in result.log.events)


def test_llm_synthesis_adapter_parses_fenced_json():
    child_a = _child(ChildAnalysisRequest("p", "ja", "asset_analysis_a", "a", "BTC", "q", "k:a"))
    child_b = _child(ChildAnalysisRequest("p", "jb", "asset_analysis_b", "b", "ETH", "q", "k:b"))
    proposal = _valid_proposal(child_a, child_b)
    adapter = LLMSynthesisAdapter(lambda _system, _prompt: f"```json\n{json.dumps(proposal)}\n```")

    from trustforge.dual_asset_orchestration import _synthesis_context

    raw = adapter.propose_synthesis(_synthesis_context("p", "q", child_a, child_b))
    bound = bind_synthesis_proposal(raw, child_a=child_a, child_b=child_b)
    assert bound.claim_ids == ("clm1:a-1", "clm1:b-1")


# ---------------------------------------------------------------------------
# Acceptance 3e: partial / failed / insufficient never claim complete
# ---------------------------------------------------------------------------


def test_insufficient_child_produces_partial_status_without_synthesis():
    class ExplodingSynthesizer:
        def propose_synthesis(self, context):
            raise AssertionError("synthesizer must not run when a child is insufficient")

    def runner_fn(request: ChildAnalysisRequest) -> ChildAnalysisResult:
        if request.side == "b":
            return _child(request, status="insufficient_data", claims=(), cost=0.0)
        return _child(request)

    orch = DualAssetOrchestrator(
        child_runner=FakeRunner(runner_fn),
        admission=FakeAdmission(),
        synthesizer=ExplodingSynthesizer(),
    )
    result = _run_dual(orch)

    assert result.status == "partial"
    assert result.is_complete is False
    assert result.coverage.status == "partial"
    assert result.synthesis is None
    by_name = {item.deliverable: item for item in result.coverage.items}
    assert by_name["asset_report_a"].status == "answered"
    assert by_name["asset_report_b"].status == "insufficient_data"
    assert by_name["comparison_summary"].status == "insufficient_data"


def test_failed_or_raising_child_produces_failed_status_without_synthesis():
    def runner_fn(request: ChildAnalysisRequest) -> ChildAnalysisResult:
        if request.side == "b":
            raise RuntimeError("child B crashed")
        return _child(request)

    orch = DualAssetOrchestrator(child_runner=FakeRunner(runner_fn), admission=FakeAdmission())
    result = _run_dual(orch)

    assert result.status == "failed"
    assert result.is_complete is False
    assert result.coverage.status == "failed"
    assert result.synthesis is None
    assert len(result.run_ids) == 1


def test_answered_child_without_claims_is_never_treated_as_complete():
    def runner_fn(request: ChildAnalysisRequest) -> ChildAnalysisResult:
        if request.side == "a":
            return _child(request, status="answered", claims=())
        return _child(request)

    orch = DualAssetOrchestrator(child_runner=FakeRunner(runner_fn), admission=FakeAdmission())
    result = _run_dual(orch)

    assert result.status == "failed"
    by_name = {item.deliverable: item for item in result.coverage.items}
    assert by_name["asset_report_a"].reason == "answered_without_evidence"
    assert result.synthesis is None


def test_both_children_insufficient_produce_partial_status():
    orch = DualAssetOrchestrator(
        child_runner=FakeRunner(
            lambda request: _child(request, status="insufficient_data", claims=(), cost=0.0)
        ),
        admission=FakeAdmission(),
    )
    result = _run_dual(orch)
    assert result.status == "partial"
    assert result.is_complete is False
    assert result.synthesis is None


# ---------------------------------------------------------------------------
# Acceptance 3f: idempotency (replay vs fresh intent, conflict, in-flight)
# ---------------------------------------------------------------------------


def test_same_idempotency_intent_replays_without_duplicate_parent_or_children():
    runner = FakeRunner()
    admission = FakeAdmission()
    orch = DualAssetOrchestrator(child_runner=runner, admission=admission)

    first = _run_dual(orch, key="same-key")
    second = _run_dual(orch, key="same-key")

    assert first.replayed is False
    assert second.replayed is True
    assert second.parent_job_id == first.parent_job_id
    assert second.child_job_ids == first.child_job_ids
    assert second.run_ids == first.run_ids
    assert second.execution_log_id == first.execution_log_id
    assert len(runner.calls) == 2
    assert len(admission.admit_calls) == 1


def test_new_idempotency_intent_or_scope_generates_fresh_identifiers():
    runner = FakeRunner()
    orch = DualAssetOrchestrator(child_runner=runner, admission=FakeAdmission())

    first = _run_dual(orch, key="key-1")
    second = _run_dual(orch, key="key-2")
    third = orch.compile_and_run(
        "比較 BTC 與 ETH", ["BTC", "ETH"], idempotency_key="key-1", caller_scope="other-scope"
    )

    assert len({first.parent_job_id, second.parent_job_id, third.parent_job_id}) == 3
    assert len({first.child_job_ids, second.child_job_ids, third.child_job_ids}) == 3
    assert len({first.run_ids, second.run_ids, third.run_ids}) == 3
    assert len({first.execution_log_id, second.execution_log_id, third.execution_log_id}) == 3


def test_idempotency_key_reuse_with_different_payload_conflicts():
    orch = DualAssetOrchestrator(child_runner=FakeRunner(), admission=FakeAdmission())
    _run_dual(orch, key="conflict-key")

    with pytest.raises(DualAssetIdempotencyConflict):
        _run_dual(orch, key="conflict-key", question="比較 ETH 與 BTC")


def test_in_progress_replay_never_duplicates_child_execution():
    started = threading.Event()
    release = threading.Event()

    def slow_runner(request: ChildAnalysisRequest) -> ChildAnalysisResult:
        if request.side == "a":
            started.set()
            assert release.wait(timeout=5)
        return _child(request)

    orch = DualAssetOrchestrator(child_runner=FakeRunner(slow_runner), admission=FakeAdmission())
    outcomes: list[DualAssetComparisonResult] = []
    worker = threading.Thread(target=lambda: outcomes.append(_run_dual(orch)))
    worker.start()
    assert started.wait(timeout=5)
    try:
        with pytest.raises(DualAssetInProgressError):
            _run_dual(orch)
    finally:
        release.set()
    worker.join(timeout=5)

    assert len(outcomes) == 1
    assert outcomes[0].status == "complete"


def test_budget_denied_result_replays_without_re_reserving():
    admission = FakeAdmission(allow=False)
    runner = FakeRunner()
    orch = DualAssetOrchestrator(child_runner=runner, admission=admission)

    first = _run_dual(orch, key="denied")
    second = _run_dual(orch, key="denied")

    assert first.status == "failed" and second.status == "failed"
    assert second.replayed is True
    assert len(admission.admit_calls) == 1
    assert runner.calls == []


def test_json_idempotency_store_survives_restart(tmp_path):
    path = tmp_path / "dual-idem.json"
    first_runner = FakeRunner()
    first_orch = DualAssetOrchestrator(
        child_runner=first_runner,
        admission=FakeAdmission(),
        idempotency_store=JsonDualAssetIdempotencyStore(path),
    )
    first = _run_dual(first_orch, key="restart-key")

    restarted_runner = FakeRunner()
    restarted_orch = DualAssetOrchestrator(
        child_runner=restarted_runner,
        admission=FakeAdmission(),
        idempotency_store=JsonDualAssetIdempotencyStore(path),
    )
    replayed = _run_dual(restarted_orch, key="restart-key")

    assert replayed.replayed is True
    assert replayed.parent_job_id == first.parent_job_id
    assert replayed.child_job_ids == first.child_job_ids
    assert replayed.run_ids == first.run_ids
    assert replayed.status == "complete"
    assert replayed.synthesis is not None and first.synthesis is not None
    assert replayed.synthesis.claim_ids == first.synthesis.claim_ids
    assert restarted_runner.calls == []


def test_complete_write_failure_after_dispatch_never_erases_executed_record():
    now = [1000.0]

    class FlakyStore(InMemoryDualAssetIdempotencyStore):
        def __init__(self) -> None:
            super().__init__(clock=lambda: now[0])
            self.fail_next_complete = True

        def complete(self, *, identity, result, now=None) -> None:
            if self.fail_next_complete:
                self.fail_next_complete = False
                raise RuntimeError("transient store failure")
            super().complete(identity=identity, result=result, now=now)

    store = FlakyStore()
    runner = FakeRunner()
    admission = FakeAdmission()
    orch = DualAssetOrchestrator(
        child_runner=runner, admission=admission, idempotency_store=store, lease_seconds=60
    )
    with pytest.raises(RuntimeError, match="transient store failure"):
        _run_dual(orch, key="retryable")
    assert len(runner.calls) == 2

    # Paid children already ran: abort() must NOT erase the dispatched record or
    # allow an immediate duplicate paid execution while the lease is still held.
    with pytest.raises(DualAssetInProgressError):
        _run_dual(orch, key="retryable")
    assert len(runner.calls) == 2

    # After lease TTL expiry, takeover uses a fresh attempt_id and completes.
    now[0] += 61.0
    recovered = _run_dual(orch, key="retryable")
    assert recovered.status == "complete"
    assert len(runner.calls) == 4
    assert runner.calls[0].attempt_id != runner.calls[2].attempt_id


def test_multiline_question_is_normalized_and_replays_consistently():
    runner = FakeRunner()
    orch = DualAssetOrchestrator(child_runner=runner, admission=FakeAdmission())
    intent = compile_analysis_intent("比較 BTC 與 ETH", ["BTC", "ETH"])

    first = orch.run(
        intent, question="  比較 BTC 與 ETH\n", idempotency_key="ws-1", caller_scope="unit"
    )
    replay = orch.run(
        intent, question="比較 BTC 與 ETH", idempotency_key="ws-1", caller_scope="unit"
    )
    assert first.status == "complete"
    assert replay.replayed is True
    assert len(runner.calls) == 2

    with pytest.raises(ValueError, match="idempotency_key"):
        orch.run(intent, question="比較 BTC 與 ETH", idempotency_key=" padded ", caller_scope="unit")
    with pytest.raises(ValueError, match="question"):
        orch.run(intent, question="   ", idempotency_key="ws-2", caller_scope="unit")


def test_duplicate_run_id_across_children_is_rejected_as_failed():
    def duplicate_runner(request: ChildAnalysisRequest) -> ChildAnalysisResult:
        result = _child(request)
        return ChildAnalysisResult(
            child_job_id=result.child_job_id,
            side=result.side,
            asset=result.asset,
            status=result.status,
            run_id="run-shared",
            execution_log_id=result.execution_log_id,
            claims=tuple(
                PublishedClaim(c.claim_id, c.evidence_id, c.side, "run-shared", c.summary)
                for c in result.claims
            ),
            conclusion=result.conclusion,
            actual_cost_usd=result.actual_cost_usd,
            confidence=result.confidence,
        )

    admission = FakeAdmission()
    orch = DualAssetOrchestrator(child_runner=FakeRunner(duplicate_runner), admission=admission)
    result = _run_dual(orch)

    assert result.status == "failed"
    assert result.is_complete is False
    assert result.synthesis is None
    assert len(result.run_ids) == 1


def test_default_admission_fails_closed_when_shared_authority_unavailable(monkeypatch):
    monkeypatch.setenv("TRUSTFORGE_ENV", "production")
    monkeypatch.delenv("TRUSTFORGE_FORMAL_RUN_DYNAMODB_TABLE", raising=False)
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    runner = FakeRunner()
    orch = DualAssetOrchestrator(
        child_runner=runner,
        admission=BudgetGuardDualAdmission(),
        cost_per_child_usd=0.05,
    )
    result = _run_dual(orch)
    assert result.status == "failed"
    assert runner.calls == []
