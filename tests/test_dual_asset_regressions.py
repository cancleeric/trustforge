"""Regression tests for R1/R2 review findings (PENDING-1..7) on #1406."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import stat
import time
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from trustforge import budget_guard, pipeline
from trustforge.analysis_intent import compile_analysis_intent
from trustforge.bedrock import BedrockClient, BedrockConfig, LLMResult
from trustforge.dual_asset_budget import BudgetGuardDualAdmission, ChildBudgetLease
from trustforge.dual_asset_idempotency import (
    DualAssetIdempotencyUnavailable,
    DualAssetStaleFencingError,
    JsonDualAssetIdempotencyStore,
)
from trustforge.dual_asset_orchestration import (
    ChildAnalysisRequest,
    ChildAnalysisResult,
    DualAssetComparisonResult,
    DualAssetOrchestrator,
    EvidenceBindingError,
    LLMSynthesisAdapter,
    NonDualAssetPlanError,
    PipelineChildRunner,
    PublishedClaim,
    bind_synthesis_proposal,
    default_dual_asset_idempotency_path,
    dropped_authority_fields,
)
from trustforge.formal_budget_reservation import SqliteFormalBudgetAuthority
from trustforge.formal_run_coordinator import FormalBudgetReservation
from trustforge.ledger import get_ledger
from trustforge.ports import ModelUsage, ProviderResolution, ProviderSet


def _request(side: str = "a", asset: str = "BTC", **kw) -> ChildAnalysisRequest:
    return ChildAnalysisRequest(
        "daj_parent", f"daj_child_{side}", f"asset_analysis_{side}", side, asset,
        "比較 BTC 與 ETH", f"key:{side}", **kw,
    )


def _child(req: ChildAnalysisRequest, *, claim_id: str | None = None, cost=0.01) -> ChildAnalysisResult:
    run_id = f"hermes-{req.side}-{req.child_job_id[-4:]}"
    cid = claim_id or f"clm1:{req.side}"
    return ChildAnalysisResult(
        req.child_job_id, req.side, req.asset, "answered", run_id=run_id, execution_log_id=run_id,
        claims=(PublishedClaim(cid, f"ev:{cid}", req.side, run_id, "summary"),),
        conclusion=f"{req.asset} view", actual_cost_usd=cost, confidence=0.7,
        execution_log_events=({"tool": "child.event", "run_id": run_id},),
    )


class _Runner:
    def __init__(self, fn=None):
        self.calls = []
        self.fn = fn or (lambda r: _child(r))

    def run_child(self, req):
        self.calls.append(req)
        return self.fn(req)


class _Admission:
    def __init__(self):
        self.settled = []

    def admit_pair(self, *, parent_job_id, child_job_ids, cost_per_child_usd, attempt_id=""):
        from trustforge.dual_asset_orchestration import DualBudgetAdmission

        return DualBudgetAdmission(parent_job_id, tuple(
            ChildBudgetLease(f"br-{c}-{attempt_id[:6]}", object(), False, cost_per_child_usd) for c in child_job_ids
        ))

    def release_pair(self, admission):
        pass

    def settle_child(self, lease, *, actual_cost_usd, usage_uncertain: bool = False):
        self.settled.append((lease.reservation_id, actual_cost_usd))
        return "uncertain" if actual_cost_usd is None else ("settled_with_residual" if usage_uncertain else "settled")


def _run(orch, key="k1", q="比較 BTC 與 ETH"):
    return orch.compile_and_run(q, ["BTC", "ETH"], idempotency_key=key, caller_scope="reg")


def _digest(q="比較 BTC 與 ETH"):
    import hashlib
    return hashlib.sha256(json.dumps(
        {"assets": ["BTC", "ETH"], "question": q, "time_window": None, "locale": "zh-Hant"},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()


# PENDING-1 / PENDING-4: cross-instance fencing, TTL recovery, safe files, replay checks
def test_json_store_single_owner_fencing_and_ttl_takeover(tmp_path):
    now = [100.0]
    path = tmp_path / "state" / "idem.json"
    s1 = JsonDualAssetIdempotencyStore(path, owner_id="inst-1", clock=lambda: now[0])
    s2 = JsonDualAssetIdempotencyStore(path, owner_id="inst-2", clock=lambda: now[0])

    d1 = s1.acquire(scope="s", idempotency_key="k", request_digest="d", lease_seconds=30)
    d2 = s2.acquire(scope="s", idempotency_key="k", request_digest="d", lease_seconds=30)
    assert d1.kind == "owner" and d2.kind == "in_progress"
    assert stat.S_IMODE(os.stat(path.with_name("idem.json.lock")).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    now[0] += 31.0
    d3 = s2.acquire(scope="s", idempotency_key="k", request_digest="d", lease_seconds=30)
    assert d3.kind == "owner" and d3.identity.fencing_token == 2 and d3.identity.attempt_id != d1.identity.attempt_id
    result = _run(DualAssetOrchestrator(child_runner=_Runner(), admission=_Admission(), idempotency_store=s1), key="k2")
    with pytest.raises(DualAssetStaleFencingError):
        s1.complete(identity=d1.identity, result=result)
    s2.complete(identity=d3.identity, result=result)
    replay = s1.acquire(scope="s", idempotency_key="k", request_digest="d")
    assert replay.kind == "replay" and replay.result.status == "complete"


def test_json_store_lock_realpath_no_symlink_lock_and_fail_closed_corruption(tmp_path):
    real = tmp_path / "real.json"
    link = tmp_path / "alias.json"
    s_real = JsonDualAssetIdempotencyStore(real)
    s_real.acquire(scope="s", idempotency_key="k", request_digest="d")
    link.symlink_to(real)
    s_link = JsonDualAssetIdempotencyStore(link)
    assert s_link._lock_path == s_real._lock_path
    assert s_link.acquire(scope="s", idempotency_key="k", request_digest="d").kind == "in_progress"

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not-json", encoding="utf-8")
    with pytest.raises(DualAssetIdempotencyUnavailable):
        JsonDualAssetIdempotencyStore(corrupt).acquire(scope="s", idempotency_key="k", request_digest="d")
    assert corrupt.read_text(encoding="utf-8") == "{not-json"

    evil_lock = tmp_path / "evil.json.lock"
    evil_lock.symlink_to(tmp_path / "target.lock")
    with pytest.raises(DualAssetIdempotencyUnavailable):
        JsonDualAssetIdempotencyStore(tmp_path / "evil.json").acquire(scope="s", idempotency_key="k", request_digest="d")


def test_takeover_run_scope_produces_fresh_claim_ids(tmp_path):
    now = [1000.0]
    store = JsonDualAssetIdempotencyStore(tmp_path / "idem.json", clock=lambda: now[0])
    real = PipelineChildRunner(offline=True)
    crashed_children = []

    class CrashOnB:
        def run_child(self, req):
            result = real.run_child(req)
            crashed_children.append(result)
            if req.side == "b":
                raise asyncio.CancelledError("simulated owner crash after child A")
            return result

    crashing_orch = DualAssetOrchestrator(child_runner=CrashOnB(), admission=_Admission(), idempotency_store=store, lease_seconds=60)
    with pytest.raises(asyncio.CancelledError):
        _run(crashing_orch, key="same-takeover")
    first_claims = set(crashed_children[0].claim_ids)
    now[0] += 61.0
    recovered_orch = DualAssetOrchestrator(child_runner=real, admission=_Admission(), idempotency_store=store, lease_seconds=60)
    second = _run(recovered_orch, key="same-takeover")
    assert second.status == "complete"
    assert crashed_children[0].run_id not in second.run_ids
    assert first_claims.isdisjoint(second.synthesis.claim_ids)


def test_replay_from_dict_revalidates_complete_invariants():
    result = _run(DualAssetOrchestrator(child_runner=_Runner(), admission=_Admission()))
    good = result.to_dict()
    assert DualAssetComparisonResult.from_dict(good).status == "complete"

    forged_conf = json.loads(json.dumps(good))
    forged_conf["synthesis"]["confidence"] = 0.95
    with pytest.raises(EvidenceBindingError):
        DualAssetComparisonResult.from_dict(forged_conf)

    missing_children = json.loads(json.dumps(good))
    missing_children["children"] = [None, None]
    with pytest.raises((ValueError, EvidenceBindingError)):
        DualAssetComparisonResult.from_dict(missing_children)

    swapped = json.loads(json.dumps(good))
    swapped["synthesis"]["a_claim_ids"] = list(swapped["synthesis"]["b_claim_ids"])
    with pytest.raises(EvidenceBindingError):
        DualAssetComparisonResult.from_dict(swapped)


# PENDING-2: single accounting authority, pre_reserved, uncertain usage
def _online_providers(monkeypatch, complete_fn):
    class _Client:
        model_id = "apac.anthropic.claude-haiku-4-5"
        supports_llm_claim_extraction = False
        offline = False
        stance_offline = True
        cost_events: list = []
        config = SimpleNamespace(model_id="apac.anthropic.claude-haiku-4-5")
        last_claim_extraction_model_invoked = False
        last_cost_usd = None
        last_usage = None
        last_model = "apac.anthropic.claude-haiku-4-5"

        def complete(self, system, prompt):
            from trustforge.ledger import estimate_cost
            res = complete_fn(system, prompt)
            self.last_usage = ModelUsage(
                input_tokens=res.input_tokens, output_tokens=res.output_tokens,
                total_tokens=res.input_tokens + res.output_tokens,
                cost_usd=estimate_cost(res.model_id, res.input_tokens, res.output_tokens) if res.model_id else None,
            )
            return res.text

        def classify_stance(self, a, b):
            return "neutral"

    client = _Client()
    providers = ProviderSet(
        llm=client, model=None,
        resolutions=[ProviderResolution(key="llm", configured="fake", resolved="fake", invoked=True)],
    )
    monkeypatch.setattr(pipeline, "resolve_providers", lambda **kw: providers)
    monkeypatch.setattr(pipeline, "daily_cap_exceeded", lambda: False)
    monkeypatch.setattr(pipeline, "narrative_model_priced", lambda: True)
    monkeypatch.setattr(pipeline, "online_stance_requested", lambda: False)
    return client


def test_pre_reserved_child_does_not_self_squeeze_or_double_bill(tmp_path, monkeypatch):
    calls = []
    _online_providers(monkeypatch, lambda s, p: calls.append(p) or LLMResult(
        text="正式分析敘述", input_tokens=120, output_tokens=40, model_id="apac.anthropic.claude-haiku-4-5"
    ))
    monkeypatch.setattr(
        pipeline, "try_reserve_request_budget",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("child must not re-reserve")),
    )
    report, evidence, log = pipeline.run(
        "BTC", "BTC 正式單資產分析", pipeline.QuestionType.MULTI_SOURCE,
        offline=False, data_mode="live", llm_mode="bedrock", run_scope_id="scope-a1",
        pre_reserved=True, accounting_authority="formal",
    )
    assert calls, "online narrative must run when parent pre-reserved budget"
    assert evidence and all(e.claim_id for e in evidence)
    records = [r for r in get_ledger().read_all() if r.get("coin") == "BTC"]
    assert records[-1]["accounting_authority"] == "formal"
    assert budget_guard.daily_nonformal_cost_usd() == 0.0


def test_online_timeout_without_usage_retains_shared_capacity_and_blocks_complete(tmp_path, monkeypatch):
    _online_providers(monkeypatch, lambda s, p: (_ for _ in ()).throw(TimeoutError("Bedrock timeout")))
    authority = SqliteFormalBudgetAuthority(tmp_path / "b.db", environment="test")
    orch = DualAssetOrchestrator(
        child_runner=PipelineChildRunner(offline=False, data_mode="live", llm_mode="bedrock"),
        admission=BudgetGuardDualAdmission(authority=authority, cap_fn=lambda: 1.0, spent_fn=lambda: 0.0),
        cost_per_child_usd=0.4,
    )
    result = _run(orch)
    assert result.status == "failed" and not result.is_complete
    with sqlite3.connect(tmp_path / "b.db") as db:
        states = [r[0] for r in db.execute("SELECT state FROM formal_budget_reservation")]
    assert states == ["reserved_uncertain", "reserved_uncertain"]


def test_settle_false_marks_uncertain_and_legacy_uncertain_never_releases(tmp_path, monkeypatch):
    class FalseSettleAuthority:
        def __init__(self):
            self.uncertain = []
        def reserve(self, *, reservation_id, spent, cost, cap, now):
            return FormalBudgetReservation(reservation_id, str(cost))
        def settle(self, token, amount):
            return False
        def mark_uncertain(self, token):
            self.uncertain.append(token.reservation_id)
            return True

    auth = FalseSettleAuthority()
    orch = DualAssetOrchestrator(
        child_runner=_Runner(), cost_per_child_usd=0.1,
        admission=BudgetGuardDualAdmission(authority=auth, cap_fn=lambda: 1.0, spent_fn=lambda: 0.0),
    )
    assert _run(orch).status == "failed"
    assert len(auth.uncertain) == 2

    released, unledgered = [], []
    monkeypatch.setattr(budget_guard, "budget_reservation_backend", lambda: "dynamodb")
    monkeypatch.setattr(budget_guard, "release_request_budget", lambda tok, **kw: released.append(tok))
    monkeypatch.setattr(budget_guard, "record_unledgered_spend", lambda amt: unledgered.append(amt))
    admission = BudgetGuardDualAdmission(authority=None)
    lease = ChildBudgetLease("br-x", 0.1, shared=False, reserved_cost=Decimal("0.1"))
    assert admission.settle_child(lease, actual_cost_usd=None) == "uncertain"
    assert unledgered == [0.1] and released == []


def test_legacy_rejects_unsupported_custom_cost(monkeypatch):
    monkeypatch.setattr(budget_guard, "try_reserve_request_budget", lambda **kw: 0.05)
    runner = _Runner()
    admission = BudgetGuardDualAdmission(authority=None, cost_fn=lambda: 0.05)
    orch = DualAssetOrchestrator(child_runner=runner, admission=admission, cost_per_child_usd=0.10)
    assert _run(orch).status == "failed" and runner.calls == []


# PENDING-3: synthesis LLM budget gate, accounting, and prompt bounds
def test_llm_synthesis_cap_zero_never_calls_llm_and_notes_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("TRUSTFORGE_BEDROCK_DAILY_USD_CAP", "0")
    called = []
    adapter = LLMSynthesisAdapter(lambda s, p: called.append(1) or "{}")
    orch = DualAssetOrchestrator(child_runner=_Runner(), admission=_Admission(), synthesizer=adapter)
    result = _run(orch)
    assert result.status == "complete" and called == []
    assert any("今日 Bedrock 預算已達上限" in note for note in result.limits)


def test_llm_synthesis_records_cost_ledger_and_enforces_prompt_bounds(tmp_path, monkeypatch):
    monkeypatch.setattr(budget_guard, "narrative_model_priced", lambda: True)
    captured = []
    req_a, req_b = _request("a", "BTC"), _request("b", "ETH")

    def fake_complete(system, prompt):
        captured.append(prompt)
        a_id = json.loads(prompt)["claims_a"][0]["claim_id"]
        b_id = json.loads(prompt)["claims_b"][0]["claim_id"]
        return LLMResult(
            text=json.dumps({"conclusion": "比較結論", "findings": [{"statement": "對照", "a_claim_ids": [a_id], "b_claim_ids": [b_id]}]}),
            input_tokens=100, output_tokens=50, model_id="apac.anthropic.claude-haiku-4-5",
        )

    def many_claims(req):
        base = _child(req)
        run_id = base.run_id
        return ChildAnalysisResult(
            req.child_job_id, req.side, req.asset, "answered", run_id=run_id, execution_log_id=run_id,
            claims=tuple(PublishedClaim(f"clm1:{req.side}-{i}", f"ev:{i}", req.side, run_id, "長" * 400) for i in range(30)),
            conclusion="view", actual_cost_usd=0.01, confidence=0.7,
        )

    adapter = LLMSynthesisAdapter(fake_complete, max_claims_per_side=10, max_prompt_chars=6000)
    orch = DualAssetOrchestrator(child_runner=_Runner(many_claims), admission=_Admission(), synthesizer=adapter)
    result = _run(orch)
    assert result.status == "complete"
    assert len(captured[0]) <= 6000
    payload = json.loads(captured[0])
    assert len(payload["claims_a"]) == 10 and len(payload["claims_b"]) == 10
    assert any(e["tool"] == "llm.cost" for e in result.events)
    synth_records = [r for r in get_ledger().read_all() if r.get("question_type") == "comparison_synthesis"]
    assert synth_records and synth_records[-1]["accounting_authority"] == "formal"
    assert synth_records[-1]["total_cost_usd"] > 0


def test_llm_synthesis_timeout_marks_uncertain_and_degrades(monkeypatch):
    unledgered = []
    monkeypatch.setattr(budget_guard, "daily_cap_exceeded", lambda: False)
    monkeypatch.setattr(budget_guard, "try_reserve_request_budget", lambda: 0.05)
    monkeypatch.setattr(budget_guard, "record_unledgered_spend", lambda amt: unledgered.append(amt))
    monkeypatch.setattr(budget_guard, "narrative_model_priced", lambda: True)
    adapter = LLMSynthesisAdapter(lambda s, p: (_ for _ in ()).throw(TimeoutError("timeout")))
    orch = DualAssetOrchestrator(child_runner=_Runner(), admission=_Admission(), synthesizer=adapter)
    result = _run(orch)
    assert result.status == "complete" and unledgered == [0.05]
    assert any("用量或記帳不確定" in note for note in result.limits)


# PENDING-5: cross-side duplicate claims, asset check, logs, confidence, query, time_window
def test_cross_side_duplicate_claim_id_and_asset_mismatch_rejected():
    a = _child(_request("a", "BTC"), claim_id="clm1:dup")
    b = _child(_request("b", "ETH"), claim_id="clm1:dup")
    proposal = {"conclusion": "c", "findings": [{"statement": "s", "a_claim_ids": ["clm1:dup"], "b_claim_ids": ["clm1:dup"]}]}
    with pytest.raises(EvidenceBindingError, match="duplicate claim_id across sides"):
        bind_synthesis_proposal(proposal, child_a=a, child_b=b)

    orch = DualAssetOrchestrator(
        child_runner=_Runner(lambda r: _child(r, claim_id="clm1:dup")), admission=_Admission()
    )
    dup_result = _run(orch)
    assert dup_result.status == "failed" and dup_result.synthesis is None
    assert _run(orch).replayed is True

    wrong_asset = DualAssetOrchestrator(
        child_runner=_Runner(lambda r: _child(r, asset="SOL") if r.side == "a" else _child(r)),
        admission=_Admission(),
    )
    assert _run(wrong_asset, key="k-asset").status == "failed"


def test_parent_and_child_execution_logs_survive_restart_replay(tmp_path):
    store = JsonDualAssetIdempotencyStore(tmp_path / "idem.json")
    first = _run(DualAssetOrchestrator(child_runner=_Runner(), admission=_Admission(), idempotency_store=store))
    replay = _run(DualAssetOrchestrator(child_runner=_Runner(), admission=_Admission(), idempotency_store=store))
    assert replay.replayed is True
    assert [e["tool"] for e in replay.events][:2] == ["session.start", "dual_asset.start"]
    assert replay.children[0].execution_log_events == first.children[0].execution_log_events


def test_calibrated_zero_confidence_single_asset_query_and_time_window_fail_closed(monkeypatch):
    captured = []
    fake_log = SimpleNamespace(run_id="hermes-x", events=[{"tool": "pipeline.budget.pre_reserved", "params": {"online_admitted": False}}])
    fake_report = SimpleNamespace(
        decision_state="normal", calibrated_confidence=0.0, confidence=0.85,
        market_judgment="m", limits=[],
    )
    fake_ev = [SimpleNamespace(claim_id="clm1:x", content_reference="ref")]
    monkeypatch.setattr(pipeline, "run", lambda coin, query, qtype, **kw: captured.append(query) or (fake_report, fake_ev, fake_log))
    out = PipelineChildRunner(offline=True).run_child(_request("a", "BTC"))
    assert out.confidence == 0.0
    assert "比較" not in captured[0] and "BTC" in captured[0]

    with pytest.raises(ValueError, match="time_window"):
        PipelineChildRunner(offline=True).run_child(_request("a", "BTC", time_window="7d"))
    intent = compile_analysis_intent("比較 BTC 與 ETH", ["BTC", "ETH"])
    from dataclasses import replace
    admission = _Admission()
    with pytest.raises(ValueError, match="time_window"):
        DualAssetOrchestrator(admission=admission).run(
            replace(intent, time_window="7d"), question="比較 BTC 與 ETH", idempotency_key="tw"
        )


# PENDING-6: BaseException lease cleanup & uncertain B reserve commit
def test_cancelled_error_marks_unsettled_lease_uncertain_and_propagates():
    admission = _Admission()

    def cancel_b(req):
        if req.side == "b":
            raise asyncio.CancelledError()
        return _child(req)

    orch = DualAssetOrchestrator(child_runner=_Runner(cancel_b), admission=admission)
    with pytest.raises(asyncio.CancelledError):
        _run(orch)
    assert len(admission.settled) == 2
    assert admission.settled[0][1] == 0.01 and admission.settled[1][1] is None


def test_lease_b_timeout_marks_b_uncertain_and_releases_a():
    class TimeoutB:
        def __init__(self):
            self.reserve_calls = 0
            self.uncertain, self.released = [], []
        def reserve(self, *, reservation_id, spent, cost, cap, now):
            self.reserve_calls += 1
            if self.reserve_calls == 2:
                raise TimeoutError("commit outcome unknown")
            return FormalBudgetReservation(reservation_id, str(cost))
        def settle(self, token, amount):
            return True
        def mark_uncertain(self, token):
            self.uncertain.append(token.reservation_id)
            return True
        def release(self, token):
            self.released.append(token.reservation_id)
            return True

    auth = TimeoutB()
    runner = _Runner()
    orch = DualAssetOrchestrator(
        child_runner=runner, cost_per_child_usd=0.1,
        admission=BudgetGuardDualAdmission(authority=auth, cap_fn=lambda: 1.0, spent_fn=lambda: 0.0),
    )
    assert _run(orch).status == "failed"
    assert len(auth.uncertain) == 1 and len(auth.released) == 1 and runner.calls == []


# PENDING-7: compiler vocabulary, negation/meta, variants, OverflowError, recursive keys
def test_excluded_vertical_negation_and_meta_questions():
    excluded = [
        "比較 BTC 與 ETH 的情緒", "比較 BTC 與 ETH 舆情", "比較 BTC 與 ETH 社交", "Compare BTC and ETH sentiment",
        "比較 BTC 與 ETH 走勢", "比較 BTC 與 ETH 币价", "比較 BTC 與 ETH 漲跌", "比較 BTC 與 ETH 市值",
        "比較 BTC 與 ETH 技術面", "比較 BTC 與 ETH 基本面", "Compare BTC and ETH market cap",
        "Compare BTC and ETH valuation", "Compare BTC and ETH returns", "比較 BTC 與 ETH on chain",
        "比較 BTC 與 ETH 链上", "比較 BTC 與 ETH 监管", "比較 BTC 與 ETH 新闻", "比較 BTC 與 ETH 操弄風險",
        "比較 BTC 與 ETH 時效", "不要比較 BTC 與 ETH", "別比較 BTC 與 ETH", "do not compare BTC and ETH",
        "為什麼大家喜歡比較 BTC 與 ETH", "比較 BTC 與 ETH 這句話是什麼意思",
    ]
    for q in excluded:
        assert compile_analysis_intent(q, ["BTC", "ETH"]).matched_official_template != "dual_asset_comparison", q


def test_comparison_variants_and_nfkc():
    for q in ("對比 BTC 與 ETH", "對照 BTC 與 ETH", "BTC vs ETH", "BTC versus ETH", "比较 BTC 与 ETH", "比 較 BTC 與 ETH", "Ｃｏｍｐａｒｅ ＢＴＣ ｖｓ ＥＴＨ"):
        assert compile_analysis_intent(q, ["BTC", "ETH"]).matched_official_template == "dual_asset_comparison", q


def test_legacy_pipeline_run_preserves_strict_run_agent_pipeline_signature(monkeypatch):
    """Pre-#1406 strict fakes (no **kwargs) must not receive unset new kwargs."""
    seen = {}

    def strict_pipeline(query, coin, qtype, docs, client=None, log=None,
                        ledger_persistence_observer=None, run_scope_id="", model_provider=None):
        seen["ok"] = True
        return SimpleNamespace(limits=[]), []

    monkeypatch.setattr(pipeline, "collect", lambda *a, **kw: [SimpleNamespace(id="d")])
    monkeypatch.setattr(pipeline, "run_agent_pipeline", strict_pipeline)
    pipeline.run("BTC", "q", pipeline.QuestionType.MULTI_SOURCE, offline=True, run_scope_id="s")
    assert seen == {"ok": True}


def test_llm_overflow_fallback_and_recursive_authority_keys():
    def huge_parser(_q, assets):
        return {
            "assets": list(assets),
            "operations": [{"id": "market", "type": "market_synthesis", "targets": [], "output": "market_summary"}],
            "deliverables": ["market_summary"], "parse_confidence": 10**1000,
        }

    intent = compile_analysis_intent("比較 BTC 與 ETH", ["BTC", "ETH"], llm_parser=huge_parser)
    assert intent.parse_mode == "deterministic_fallback"
    assert dropped_authority_fields({"a": [{"b": {"api_key": "x", "trust_score": 1}}], "c": [{"url": "u"}]}) == (
        "api_key", "trust_score", "url",
    )


# R2-PENDING-1: real-authority attempt isolation, stale fencing, heartbeat, lease validation
def test_real_authority_crash_takeover_uses_fresh_attempt_reservations(tmp_path):
    now = [1000.0]
    store = JsonDualAssetIdempotencyStore(tmp_path / "idem.json", clock=lambda: now[0])
    auth = SqliteFormalBudgetAuthority(tmp_path / "b.db", environment="test")

    class CrashB:
        def __init__(self):
            self.a_result = None
        def run_child(self, req):
            if req.side == "b":
                raise asyncio.CancelledError("crash after A settled")
            self.a_result = _child(req)
            return self.a_result

    admission = lambda: BudgetGuardDualAdmission(authority=auth, cap_fn=lambda: 1.0, spent_fn=lambda: 0.0)
    orch1 = DualAssetOrchestrator(child_runner=CrashB(), cost_per_child_usd=0.2, lease_seconds=30, idempotency_store=store, admission=admission())
    with pytest.raises(asyncio.CancelledError):
        _run(orch1, key="real-takeover")
    now[0] += 31.0
    runner2 = _Runner()
    orch2 = DualAssetOrchestrator(child_runner=runner2, cost_per_child_usd=0.2, lease_seconds=30, idempotency_store=store, admission=admission())
    second = _run(orch2, key="real-takeover")
    assert second.status == "complete" and len(runner2.calls) == 2
    with sqlite3.connect(tmp_path / "b.db") as db:
        states = sorted(r[0] for r in db.execute("SELECT state FROM formal_budget_reservation"))
    assert states == ["reserved_uncertain", "settled", "settled", "settled"]
    stale = store.acquire(scope="reg", idempotency_key="real-takeover", request_digest=_digest())
    assert stale.kind == "replay" and stale.result.run_ids == second.run_ids


def test_background_heartbeat_prevents_slow_child_and_synthesis_takeover(tmp_path):
    path = tmp_path / "idem.json"
    auth = SqliteFormalBudgetAuthority(tmp_path / "b.db", environment="test")

    class SlowRunner:
        def run_child(self, req):
            if req.side == "a":
                time.sleep(0.35)
                other = JsonDualAssetIdempotencyStore(path)
                assert other.acquire(scope="reg", idempotency_key="slow", request_digest=_digest()).kind == "in_progress"
            return _child(req)

    class SlowSynth:
        def propose_synthesis(self, ctx):
            time.sleep(0.35)
            return {"conclusion": "慢合成", "findings": [{"statement": "s", "a_claim_ids": [ctx.claims_a[0].claim_id], "b_claim_ids": [ctx.claims_b[0].claim_id]}]}

    orch = DualAssetOrchestrator(
        child_runner=SlowRunner(), synthesizer=SlowSynth(), cost_per_child_usd=0.1, lease_seconds=0.15,
        idempotency_store=JsonDualAssetIdempotencyStore(path),
        admission=BudgetGuardDualAdmission(authority=auth, cap_fn=lambda: 1.0, spent_fn=lambda: 0.0),
    )
    assert _run(orch, key="slow").status == "complete"


@pytest.mark.parametrize("bad", [True, False, float("nan"), float("inf"), float("-inf"), 0, -1])
def test_lease_validation_rejects_bool_and_non_finite(bad, tmp_path):
    with pytest.raises(ValueError):
        DualAssetOrchestrator(lease_seconds=bad)
    with pytest.raises(ValueError):
        JsonDualAssetIdempotencyStore(tmp_path / "l.json").acquire(scope="s", idempotency_key="k", request_digest="d", lease_seconds=bad)


# R2-PENDING-2/3: stage usage signals, residual vs known spend, $0/unpriced fail-closed
def test_step4_timeout_keeps_paid_answered_report_and_retains_residual(tmp_path, monkeypatch):
    def complete(system, prompt):
        if "已知限制" in prompt:
            raise TimeoutError("optional Step 4 timeout")
        return LLMResult(text="正式付費敘述", input_tokens=1000, output_tokens=500, model_id="apac.anthropic.claude-haiku-4-5")

    _online_providers(monkeypatch, complete)
    monkeypatch.setattr(budget_guard, "narrative_model_priced", lambda: True)
    real_collect = pipeline.collect
    monkeypatch.setattr(pipeline, "collect", lambda q, *, coin, offline, data_dir=None, _failed=None: real_collect(q, coin=coin, offline=True, data_dir=data_dir, _failed=_failed))
    auth = SqliteFormalBudgetAuthority(tmp_path / "b.db", environment="test")
    orch = DualAssetOrchestrator(
        child_runner=PipelineChildRunner(offline=False, data_mode="live", llm_mode="bedrock"),
        cost_per_child_usd=0.02, admission=BudgetGuardDualAdmission(authority=auth, cap_fn=lambda: 1.0, spent_fn=lambda: 0.0),
    )
    result = _run(orch)
    assert result.status == "partial" and not result.is_complete, [(c.status, c.reason) for c in result.children]
    assert result.children[0].status == "answered" and result.children[0].claims
    assert result.children[0].actual_cost_usd == pytest.approx(0.0035)
    assert result.children[0].usage_uncertain is True
    with sqlite3.connect(tmp_path / "b.db") as db:
        assert db.execute("SELECT count(*) FROM formal_budget_reservation WHERE state='settled'").fetchone()[0] == 2
        assert float(db.execute("SELECT spent_total FROM formal_budget_day").fetchone()[0]) == pytest.approx(0.04)
    # Simulate process restart: a fresh authority instance still sees the retained residual.
    restarted_auth = SqliteFormalBudgetAuthority(tmp_path / "b.db", environment="test")
    assert restarted_auth.reserve(
        reservation_id="br_after_restart", spent=Decimal("0"), cost=Decimal("0.97"),
        cap=Decimal("1.0"), now=datetime.now(timezone.utc),
    ) is None


def test_step1_stance_zero_cost_online_fail_closed_and_bedrock_flags(monkeypatch):
    client = BedrockClient(BedrockConfig(model_id="apac.anthropic.claude-haiku-4-5", stance_model_id="apac.anthropic.claude-haiku-4-5"), offline=False)
    monkeypatch.setattr(client, "complete", lambda *a, **kw: (_ for _ in ()).throw(TimeoutError("step1")))
    monkeypatch.setattr(client, "_classify_stance_impl", lambda *a: (_ for _ in ()).throw(TimeoutError("stance")))
    client.extract_claims_with_llm([SimpleNamespace(id="d1", kind="news", source="s", text="t")])
    assert client.last_claim_extraction_failed is True and client.last_claim_extraction_model_invoked is False
    assert client.classify_stance("a", "b") == "neutral" and client.last_stance_failed is True

    _online_providers(monkeypatch, lambda s, p: LLMResult(text="zero", input_tokens=0, output_tokens=0, model_id=None))
    out = PipelineChildRunner(offline=False, data_mode="live", llm_mode="bedrock").run_child(_request("a"))
    assert out.actual_cost_usd is None and out.usage_uncertain is True and out.status == "failed"


def test_llm_synthesis_unpriced_zero_cost_and_str_authoritative(monkeypatch):
    called = []
    unpriced = LLMSynthesisAdapter(lambda s, p: called.append(1) or "{}", priced_check=lambda: False, cap_exceeded=lambda: False)
    orch = DualAssetOrchestrator(child_runner=_Runner(), admission=_Admission(), synthesizer=unpriced)
    res = _run(orch, key="unpriced")
    assert res.status == "complete" and called == [] and any("尚未登記計價" in n for n in res.limits)

    unledgered = []
    monkeypatch.setattr(budget_guard, "record_unledgered_spend", lambda amt: unledgered.append(amt))
    monkeypatch.setattr(budget_guard, "try_reserve_request_budget", lambda: 0.05)
    zero = LLMSynthesisAdapter(lambda s, p: "{}", priced_check=lambda: True, cap_exceeded=lambda: False)
    res2 = _run(DualAssetOrchestrator(child_runner=_Runner(), admission=_Admission(), synthesizer=zero), key="zero-synth")
    assert res2.status == "complete" and unledgered == [0.05]

    def metered_str(s, p):
        metered_str.last_cost_usd = 0.03
        return json.dumps({"conclusion": "c", "findings": [{"statement": "s", "a_claim_ids": ["clm1:a"], "b_claim_ids": ["clm1:b"]}]})
    metered_str.last_cost_usd = None
    settled = []
    adapter = LLMSynthesisAdapter(metered_str, priced_check=lambda: True, cap_exceeded=lambda: False,
                                  reserve_budget=lambda: 0.05, settle_budget=lambda t, c: settled.append(c) or True)
    from trustforge.dual_asset_orchestration import _synthesis_context
    child_a, child_b = _child(_request("a")), _child(_request("b"))
    adapter.propose_synthesis(_synthesis_context("p", "q", child_a, child_b))
    assert settled == [0.03]


def test_online_degraded_offline_after_admission_is_partial_with_limit(monkeypatch):
    _online_providers(monkeypatch, lambda s, p: LLMResult(text="x", input_tokens=1, output_tokens=1))
    monkeypatch.setattr(pipeline, "daily_cap_exceeded", lambda: True)
    orch = DualAssetOrchestrator(child_runner=PipelineChildRunner(offline=False, data_mode="live", llm_mode="bedrock"), admission=_Admission())
    res = _run(orch)
    assert res.status == "partial" and not res.is_complete
    assert any("降級為離線分析" in n for n in res.limits)


# R2-PENDING-4 + R1 NEW-5: store size cap, default path, replay shape, claim bounds, run() consistency
def test_json_store_size_cap_never_writes_poison_file(tmp_path):
    from dataclasses import replace as dc_replace
    path = tmp_path / "cap.json"
    store = JsonDualAssetIdempotencyStore(path, max_bytes=2048)
    decision = store.acquire(scope="s", idempotency_key="k1", request_digest="d")
    assert decision.kind == "owner"
    big = dc_replace(_run(DualAssetOrchestrator(child_runner=_Runner(), admission=_Admission())), limits=("x" * 5000,))
    with pytest.raises(DualAssetIdempotencyUnavailable, match="exceeds maximum byte size"):
        store.complete(identity=decision.identity, result=big)
    assert JsonDualAssetIdempotencyStore(path).acquire(scope="s", idempotency_key="k2", request_digest="d").kind == "owner"


def test_default_path_replay_shape_claim_bounds_and_run_consistency(tmp_path, monkeypatch):
    for var in ("TRUSTFORGE_DUAL_ASSET_IDEMPOTENCY_PATH", "TRUSTFORGE_CACHE_DIR", "XDG_STATE_HOME", "TRUSTFORGE_HOME"):
        monkeypatch.delenv(var, raising=False)
    default_path = default_dual_asset_idempotency_path()
    assert ".local/state/trustforge" in str(default_path) and "site-packages" not in str(default_path)
    monkeypatch.setenv("TRUSTFORGE_CACHE_DIR", str(tmp_path / "cache"))
    assert default_dual_asset_idempotency_path() == tmp_path / "dual_asset_idempotency.json"

    good = _run(DualAssetOrchestrator(child_runner=_Runner(), admission=_Admission())).to_dict()
    for mutate in (
        lambda d: d["coverage"]["items"].reverse(),
        lambda d: d["coverage"]["items"][0].update(evidence_claim_ids=["forged"]),
        lambda d: d.update(run_ids=["hermes-only-one"]),
        lambda d: d["children"][1].update(run_id=d["children"][0]["run_id"]),
    ):
        bad = json.loads(json.dumps(good))
        mutate(bad)
        with pytest.raises((ValueError, EvidenceBindingError)):
            DualAssetComparisonResult.from_dict(bad)
    for bad_claim in ("", "x" * 300, "a\nb"):
        with pytest.raises(ValueError):
            PublishedClaim(bad_claim, "ev", "a", "run")

    runner = _Runner()
    orch = DualAssetOrchestrator(child_runner=runner, admission=_Admission())
    intent = compile_analysis_intent("比較 BTC 與 ETH", ["BTC", "ETH"])
    with pytest.raises(NonDualAssetPlanError):
        orch.run(intent, question="比較 BTC 與 ETH 價格差異", idempotency_key="bypass")
    assert runner.calls == []


def test_compiler_unicode_normalization_and_r2_semantic_edges():
    for ok_q in ("比較 BTC 與 ETH", "比\u200b較 BTC 與 ETH", "為什麼 BTC 與 ETH 會背離，請比較兩者", "比　較 BTC 與 ETH", "比\u2060較\u00ad BTC 與 ETH", "不要錯過 BTC 與 ETH 的比較"):
        assert compile_analysis_intent(ok_q, ["BTC", "ETH"]).matched_official_template == "dual_asset_comparison"
    excluded = [
        "比較 BTC 與 ETH 技術分析", "比較 BTC 與 ETH 合規", "比較 BTC 與 ETH 資訊", "比較 BTC 與 ETH 討論熱度",
        "比較 BTC 與 ETH 報價", "Compare BTC and ETH charts", "比較 BTC 與 ETH 波動率", "Compare BTC and ETH volatility",
        "比較 BTC 與 ETH 輿論", "比較 BTC 與 ETH 供應量", "Compare BTC and ETH supply", "比較 BTC 與 ETH 風險",
        "Compare BTC and ETH risk", "請勿比較 BTC 與 ETH", "请勿比较 BTC 与 ETH", "禁止比較 BTC 與 ETH",
        "不可比較 BTC 與 ETH", "不准比較 BTC 與 ETH", "never compare BTC and ETH", "don’t compare BTC and ETH",
        "Compare BTC and ETH on\u2011chain", "我比較看好 BTC 與 ETH", "BTC 比較適合持有嗎", "比較偏好 ETH",
        "比較 BTC 與 ETH 鏈 上", "比較 BTC 與 ETH 法規", "比較 BTC 與 ETH 消息", "為什麼大家喜歡對照 BTC 與 ETH？",
        "請不要 compare BTC and ETH", "不要 compare BTC and ETH", "別 compare BTC and ETH", "can't compare BTC and ETH",
        "不比較 BTC 與 ETH", "勿比較 BTC 與 ETH", "勿比較BTC與ETH", "不比較BTC與ETH", "不能比較 BTC 與 ETH",
        "不想比較 BTC 與 ETH", "無法比較 BTC 與 ETH", "无法比较 BTC 与 ETH", "難以比較 BTC 與 ETH", "难以比较 BTC 与 ETH",
    ]
    for q in excluded:
        assert compile_analysis_intent(q, ["BTC", "ETH"]).matched_official_template != "dual_asset_comparison", q


# R3-PENDING-1: sticky stance failure flag across later successes
def test_sticky_stance_failure_survives_later_success_and_blocks_complete(tmp_path, monkeypatch):
    cfg = BedrockConfig(model_id="apac.anthropic.claude-haiku-4-5", stance_model_id="apac.anthropic.claude-haiku-4-5")
    client = BedrockClient(cfg, offline=False)
    outcomes = [TimeoutError("pair-1"), "entailment"]
    def stance_impl(a, b):
        item = outcomes.pop(0)
        if isinstance(item, Exception):
            raise item
        return item
    monkeypatch.setattr(client, "_classify_stance_impl", stance_impl)
    assert client.classify_stance("a", "b") == "neutral" and client.last_stance_failed is True
    assert client.classify_stance("c", "d") == "entailment" and client.last_stance_failed is True
    from trustforge.pipeline import _ProviderClient
    bridge = _ProviderClient(client, offline=False, stance_offline=False)
    outcomes[:] = [TimeoutError("p1"), "entailment"]
    assert bridge.classify_stance("a", "b") == "neutral" and bridge.last_stance_failed is True
    assert bridge.classify_stance("c", "d") == "entailment" and bridge.last_stance_failed is True
    client2 = _online_providers(monkeypatch, lambda s, p: LLMResult(text="敘述", input_tokens=100, output_tokens=50, model_id="apac.anthropic.claude-haiku-4-5"))
    calls = [0]
    def flaky_stance(a, b):
        calls[0] += 1
        if calls[0] == 1:
            client2.last_stance_failed = True
        return "neutral"
    monkeypatch.setattr(client2, "classify_stance", flaky_stance)
    real_collect = pipeline.collect
    monkeypatch.setattr(pipeline, "collect", lambda q, *, coin, offline, data_dir=None, _failed=None: real_collect(q, coin=coin, offline=True, data_dir=data_dir, _failed=_failed))
    res = _run(DualAssetOrchestrator(child_runner=PipelineChildRunner(offline=False, data_mode="live", llm_mode="bedrock"), admission=_Admission()))
    assert any(e["tool"] == "llm.usage_uncertain" for c in res.children for e in c.execution_log_events)
    assert res.status == "partial" and not res.is_complete


# R3/R4-PENDING-2: synthesis overrun durable cap accounting & legacy DynamoDB no-release
def test_synthesis_overrun_and_legacy_dynamo_settle_failure_never_release(monkeypatch):
    from trustforge import ledger as ledger_mod
    monkeypatch.setattr(budget_guard, "narrative_model_priced", lambda: True)
    unledgered, uncertain, released = [], [], []
    monkeypatch.setattr(budget_guard, "record_unledgered_spend", lambda amt: unledgered.append(round(amt, 6)))
    monkeypatch.setattr(budget_guard, "mark_reservation_accounting_uncertain", lambda tok: uncertain.append(tok))
    monkeypatch.setattr(budget_guard, "release_request_budget", lambda tok, **kw: released.append(tok))
    def pricey(s, p):
        pricey.last_cost_usd = 0.20
        return json.dumps({"conclusion": "c", "findings": [{"statement": "s", "a_claim_ids": ["clm1:a"], "b_claim_ids": ["clm1:b"]}]})
    pricey.last_cost_usd = None
    adapter = LLMSynthesisAdapter(pricey, cap_exceeded=lambda: False, reserve_budget=lambda: 0.05, settle_budget=lambda t, c: False)
    res = _run(DualAssetOrchestrator(child_runner=_Runner(), admission=_Admission(), synthesizer=adapter))
    assert res.status == "partial" and not res.is_complete
    assert released == [0.05] and unledgered == [] and uncertain == []
    assert any("超出預留上限" in n for n in res.limits)
    assert any(r.get("accounting_authority") == "legacy" and r["total_cost_usd"] == 0.20 for r in ledger_mod.get_ledger().read_all())

    monkeypatch.setattr(ledger_mod, "append_run", lambda record, ledger=None: False)
    released.clear()
    res_fail = _run(DualAssetOrchestrator(child_runner=_Runner(), admission=_Admission(), synthesizer=adapter), key="ovf")
    assert res_fail.status == "partial" and unledgered == [0.20] and uncertain == [0.05] and released == [0.05]

    released.clear()
    monkeypatch.setattr(budget_guard, "budget_reservation_backend", lambda: "dynamodb")
    monkeypatch.setattr(budget_guard, "settle_request_budget", lambda t, c: False)
    out = BudgetGuardDualAdmission(authority=None).settle_child(ChildBudgetLease("br-d", 0.1, False, Decimal("0.1")), actual_cost_usd=0.05, usage_uncertain=True)
    assert out == "uncertain" and released == []


def test_synthesis_overrun_shared_sqlite_counts_exact_spend_across_restart(tmp_path, monkeypatch):
    from trustforge import ledger as ledger_mod
    db_path = tmp_path / "shared-r4.db"
    monkeypatch.setenv("TRUSTFORGE_ENV", "test")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_BUDGET_SQLITE_PATH", str(db_path))
    monkeypatch.setenv("TRUSTFORGE_COST_LEDGER_PATH", str(tmp_path / "r4-ledger.jsonl"))
    monkeypatch.setenv("TRUSTFORGE_DISABLE_ADMIN_CONFIG", "1")
    monkeypatch.setattr(budget_guard, "daily_cap_usd", lambda: 0.22)
    monkeypatch.setattr(budget_guard, "request_max_cost_usd", lambda: 0.05)
    monkeypatch.setattr(budget_guard, "narrative_model_priced", lambda: True)
    def pricey(s, p):
        pricey.last_cost_usd = 0.15
        return json.dumps({"conclusion": "c", "findings": [{"statement": "s", "a_claim_ids": ["clm1:a"], "b_claim_ids": ["clm1:b"]}]})
    pricey.last_cost_usd = None
    auth = SqliteFormalBudgetAuthority(db_path, environment="test")
    orch = DualAssetOrchestrator(
        child_runner=_Runner(), cost_per_child_usd=0.04,
        admission=BudgetGuardDualAdmission(authority=auth, cap_fn=lambda: 0.22, spent_fn=budget_guard.daily_nonformal_cost_usd),
        synthesizer=LLMSynthesisAdapter(pricey, priced_check=lambda: True),
    )
    res = _run(orch, key="r4-overrun")
    assert res.status == "partial" and budget_guard.daily_nonformal_cost_usd() == pytest.approx(0.15)
    # Simulate restart: $0.02 formal child spend + $0.15 non-formal synthesis spend = $0.17 total.
    restarted = SqliteFormalBudgetAuthority(db_path, environment="test")
    spent = Decimal(str(budget_guard.daily_nonformal_cost_usd()))
    assert spent == Decimal("0.15")
    now = datetime.now(timezone.utc)
    assert restarted.reserve(reservation_id="br_r4_ok", spent=spent, cost=Decimal("0.05"), cap=Decimal("0.22"), now=now) is not None
    assert restarted.reserve(reservation_id="br_r4_over", spent=spent, cost=Decimal("0.06"), cap=Decimal("0.22"), now=now) is None


# R3-PENDING-4: sample+Bedrock degrade & legitimate $0 stance-only cache hits
def test_sample_bedrock_degrade_and_legitimate_stance_only_zero(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "daily_cap_exceeded", lambda: True)
    sample_orch = DualAssetOrchestrator(child_runner=PipelineChildRunner(offline=False, data_mode="sample", llm_mode="bedrock"), admission=_Admission())
    res = _run(sample_orch, key="sample-cap")
    assert res.status == "partial" and any("降級為離線分析" in n for n in res.limits)

    _online_providers(monkeypatch, lambda s, p: (_ for _ in ()).throw(AssertionError("no paid call expected")))
    monkeypatch.setattr(pipeline, "online_stance_requested", lambda: True)
    monkeypatch.setattr(pipeline, "daily_cap_exceeded", lambda: False)
    real_collect = pipeline.collect
    monkeypatch.setattr(pipeline, "collect", lambda q, *, coin, offline, data_dir=None, _failed=None: real_collect(q, coin=coin, offline=True, data_dir=data_dir, _failed=_failed))
    zero_orch = DualAssetOrchestrator(child_runner=PipelineChildRunner(offline=False, data_mode="live", llm_mode="off"), admission=_Admission())
    zero = _run(zero_orch, key="stance-zero")
    assert zero.status == "complete" and zero.children[0].actual_cost_usd == 0.0 and zero.children[0].usage_uncertain is False


# R3-PENDING-3 + R3-LOW-3: heartbeat transient retry & strict max_bytes type
def test_heartbeat_retries_transient_renew_error(tmp_path):
    from trustforge.dual_asset_idempotency import InMemoryDualAssetIdempotencyStore
    class FlakyRenewStore(InMemoryDualAssetIdempotencyStore):
        def __init__(self):
            super().__init__()
            self.renew_calls = 0
        def renew(self, *, identity, lease_seconds=300.0, now=None):
            self.renew_calls += 1
            if self.renew_calls == 2:  # first background heartbeat tick fails; next tick retries
                raise RuntimeError("transient renew failure")
            return super().renew(identity=identity, lease_seconds=lease_seconds, now=now)
    store = FlakyRenewStore()
    class SlowRunner:
        def run_child(self, req):
            if req.side == "a":
                time.sleep(0.15)
            return _child(req)
    res = _run(DualAssetOrchestrator(child_runner=SlowRunner(), admission=_Admission(), idempotency_store=store, lease_seconds=0.12))
    assert res.status == "complete" and store.renew_calls >= 2
    for bad in (1024.0, float("nan"), float("inf"), True):
        with pytest.raises(ValueError):
            JsonDualAssetIdempotencyStore(tmp_path / "mb.json", max_bytes=bad)


# ---------------------------------------------------------------------------
# PR #1563 PENDING-2: known $0 + uncertain residual keeps answered child reports
# ---------------------------------------------------------------------------


def _stance_timeout_providers(monkeypatch):
    class _Client:
        model_id = "apac.anthropic.claude-haiku-4-5"
        supports_llm_claim_extraction = False
        offline = False
        stance_offline = False
        cost_events: list = []
        config = SimpleNamespace(model_id="apac.anthropic.claude-haiku-4-5")
        last_claim_extraction_model_invoked = False
        last_stance_failed = False

        def classify_stance(self, a, b):
            self.last_stance_failed = True
            return "neutral"

    client = _Client()
    providers = ProviderSet(
        llm=client, model=None,
        resolutions=[ProviderResolution(key="llm", configured="fake", resolved="fake", invoked=True)],
    )
    monkeypatch.setattr(pipeline, "resolve_providers", lambda **kw: providers)
    monkeypatch.setattr(pipeline, "daily_cap_exceeded", lambda: False)
    monkeypatch.setattr(pipeline, "online_stance_requested", lambda: True)
    monkeypatch.setattr(pipeline, "stance_model_priced", lambda: True)
    real_collect = pipeline.collect
    monkeypatch.setattr(
        pipeline, "collect",
        lambda q, *, coin, offline, data_dir=None, _failed=None: real_collect(
            q, coin=coin, offline=True, data_dir=data_dir, _failed=_failed
        ),
    )
    return client


def test_stance_timeout_known_zero_keeps_answered_children_and_durable_residual(tmp_path, monkeypatch):
    _stance_timeout_providers(monkeypatch)
    db_path = tmp_path / "stance-zero.db"
    auth = SqliteFormalBudgetAuthority(db_path, environment="test")
    orch = DualAssetOrchestrator(
        child_runner=PipelineChildRunner(offline=False, data_mode="live", llm_mode="off"),
        cost_per_child_usd=0.05,
        admission=BudgetGuardDualAdmission(authority=auth, cap_fn=lambda: 1.0, spent_fn=lambda: 0.0),
    )
    result = _run(orch, key="stance-timeout-direct")
    assert result.status == "partial" and not result.is_complete and result.synthesis is None
    for child in result.children:
        assert child.status == "answered" and child.claims and child.actual_cost_usd == 0.0
    uncertain_children = [c for c in result.children if c.usage_uncertain]
    assert uncertain_children and all(
        any(e["tool"] == "llm.usage_uncertain" for e in c.execution_log_events) for c in uncertain_children
    )
    with sqlite3.connect(db_path) as db:
        spent_total = float(db.execute("SELECT spent_total FROM formal_budget_day").fetchone()[0])
    assert spent_total == pytest.approx(0.05 * len(uncertain_children))
    restarted = SqliteFormalBudgetAuthority(db_path, environment="test")
    assert restarted.reserve(
        reservation_id="br_stance_restart", spent=Decimal("0"), cost=Decimal(str(1.0 - spent_total + 0.01)),
        cap=Decimal("1.0"), now=datetime.now(timezone.utc),
    ) is None


def test_unified_lease_zero_residual_settles_upper_bound_and_local_releases(tmp_path, monkeypatch):
    db_path = tmp_path / "unified-zero.db"
    monkeypatch.setenv("TRUSTFORGE_ENV", "test")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_BUDGET_SQLITE_PATH", str(db_path))
    monkeypatch.setattr(budget_guard, "daily_cap_usd", lambda: 1.0)
    monkeypatch.setattr(budget_guard, "request_max_cost_usd", lambda: 0.05)
    admission = BudgetGuardDualAdmission(authority=None)
    # Force the legacy entrypoint so admission goes through try_reserve_request_budget(),
    # which returns a _UnifiedBudgetLease (shared=False, durable shared token).
    monkeypatch.setattr(admission, "_shared_authority", lambda: None)
    pair = admission.admit_pair(
        parent_job_id="p", child_job_ids=("ja", "jb"), cost_per_child_usd=Decimal("0.05"), attempt_id="att1"
    )
    assert pair is not None and all(not lease.shared for lease in pair.leases)
    assert all(budget_guard.reservation_is_durable_shared(lease.token) for lease in pair.leases)
    assert admission.settle_child(pair.leases[0], actual_cost_usd=0.0, usage_uncertain=True) == "settled_with_residual"
    with sqlite3.connect(db_path) as db:
        assert db.execute(
            "SELECT state, actual_cost FROM formal_budget_reservation WHERE reservation_id=?",
            (pair.leases[0].token.reservation.reservation_id,),
        ).fetchone() == ("settled", "0.05")

    unledgered, released = [], []
    monkeypatch.setattr(budget_guard, "budget_reservation_backend", lambda: "local")
    monkeypatch.setattr(budget_guard, "record_unledgered_spend", lambda amt: unledgered.append(amt))
    monkeypatch.setattr(budget_guard, "release_request_budget", lambda tok, **kw: released.append(tok))
    local = ChildBudgetLease("br-local", 0.05, False, Decimal("0.05"))
    assert admission.settle_child(local, actual_cost_usd=0.0, usage_uncertain=True) == "settled_with_residual"
    assert unledgered == [0.05] and released == [0.05]


# ---------------------------------------------------------------------------
# PR #1563 PENDING-3: AgentCore stance failure flag & single-harvest guarantee
# ---------------------------------------------------------------------------


def test_agentcore_stance_failure_single_harvest_and_e2e_partial(tmp_path, monkeypatch):
    from trustforge.agent.orchestrator import _harvest_stance_cost_events
    from trustforge.execlog import ExecutionLog
    from trustforge.ports import AgentCoreLLMAdapter

    def failing_invoker(**_kw):
        raise TimeoutError("AgentCore stance timeout")

    adapter = AgentCoreLLMAdapter(
        runtime_arn="arn:aws:bedrock-agentcore:ap-southeast-2:123456789012:runtime/test",
        invoker=failing_invoker, offline=False, stance_offline=False,
        model_id="apac.anthropic.claude-haiku-4-5",
    )
    assert adapter.classify_stance("a", "b") == "neutral" and adapter.last_stance_failed is True
    bridge = pipeline._ProviderClient(adapter, offline=False, stance_offline=False)
    assert bridge.classify_stance("a", "b") == "neutral"
    assert bridge.last_stance_failed is True and adapter.last_stance_failed is False
    log = ExecutionLog()
    _harvest_stance_cost_events(bridge, log)
    _harvest_stance_cost_events(bridge, log)
    assert len([e for e in log.events if e["tool"] == "llm.usage_uncertain"]) == 1

    raw = BedrockClient(BedrockConfig(model_id="apac.anthropic.claude-haiku-4-5"), offline=True)
    raw.last_stance_failed = True
    _harvest_stance_cost_events(raw, log)
    _harvest_stance_cost_events(raw, log)
    assert len([e for e in log.events if e["tool"] == "llm.usage_uncertain"]) == 2

    def e2e_invoker(*, runtime_payload=None, **_kw):
        if (runtime_payload or {}).get("response_format") == "json":
            return {"status": "failed", "output": {"error": "stance unavailable"}}
        return {
            "status": "succeeded",
            "output": {"text": "正式敘述", "model": "apac.anthropic.claude-haiku-4-5",
                       "usage": {"input_tokens": 100, "output_tokens": 50}},
        }

    e2e_adapter = AgentCoreLLMAdapter(
        runtime_arn="arn:aws:bedrock-agentcore:ap-southeast-2:123456789012:runtime/test",
        invoker=e2e_invoker, offline=False, stance_offline=False,
        model_id="apac.anthropic.claude-haiku-4-5",
    )
    providers = ProviderSet(
        llm=e2e_adapter, model=None,
        resolutions=[ProviderResolution(key="llm", configured="agentcore", resolved="agentcore", invoked=True)],
    )
    monkeypatch.setattr(pipeline, "resolve_providers", lambda **kw: providers)
    monkeypatch.setattr(pipeline, "daily_cap_exceeded", lambda: False)
    monkeypatch.setattr(pipeline, "online_stance_requested", lambda: False)
    monkeypatch.setattr(pipeline, "narrative_model_priced", lambda: True)
    monkeypatch.setattr(budget_guard, "narrative_model_priced", lambda: True)
    real_collect = pipeline.collect
    monkeypatch.setattr(
        pipeline, "collect",
        lambda q, *, coin, offline, data_dir=None, _failed=None: real_collect(
            q, coin=coin, offline=True, data_dir=data_dir, _failed=_failed
        ),
    )
    db_path = tmp_path / "agentcore-stance.db"
    auth = SqliteFormalBudgetAuthority(db_path, environment="test")
    orch = DualAssetOrchestrator(
        child_runner=PipelineChildRunner(offline=False, data_mode="live", llm_mode="bedrock"),
        cost_per_child_usd=0.05,
        admission=BudgetGuardDualAdmission(authority=auth, cap_fn=lambda: 1.0, spent_fn=lambda: 0.0),
    )
    result = _run(orch, key="agentcore-stance")
    assert result.status == "partial" and not result.is_complete
    for child in result.children:
        assert child.status == "answered" and child.claims
    uncertain_children = [c for c in result.children if c.usage_uncertain]
    assert uncertain_children and all(
        len([e for e in c.execution_log_events if e["tool"] == "llm.usage_uncertain"]) == 1
        for c in uncertain_children
    )
    with sqlite3.connect(db_path) as db:
        states = [r[0] for r in db.execute("SELECT state FROM formal_budget_reservation ORDER BY rowid")]
        upper_bound_count = db.execute(
            "SELECT count(*) FROM formal_budget_reservation WHERE state='settled' AND actual_cost='0.05'"
        ).fetchone()[0]
    assert states == ["settled", "settled"] and upper_bound_count == len(uncertain_children)
