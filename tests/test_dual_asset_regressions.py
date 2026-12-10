"""Regression tests for R1/R2 review findings (PENDING-1..7) on #1406."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import stat
from decimal import Decimal
from types import SimpleNamespace

import pytest

from trustforge import budget_guard, pipeline
from trustforge.analysis_intent import compile_analysis_intent
from trustforge.bedrock import LLMResult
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
    PipelineChildRunner,
    PublishedClaim,
    bind_synthesis_proposal,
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

    def admit_pair(self, *, parent_job_id, child_job_ids, cost_per_child_usd):
        from trustforge.dual_asset_orchestration import DualBudgetAdmission

        return DualBudgetAdmission(parent_job_id, tuple(
            ChildBudgetLease(f"br-{c}", object(), False, cost_per_child_usd) for c in child_job_ids
        ))

    def release_pair(self, admission):
        pass

    def settle_child(self, lease, *, actual_cost_usd):
        self.settled.append((lease.reservation_id, actual_cost_usd))
        return "uncertain" if actual_cost_usd is None else "settled"


def _run(orch, key="k1", q="比較 BTC 與 ETH"):
    return orch.compile_and_run(q, ["BTC", "ETH"], idempotency_key=key, caller_scope="reg")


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
    assert d3.kind == "owner" and d3.identity.fencing_token == 2
    assert d3.identity.attempt_id != d1.identity.attempt_id

    orch = DualAssetOrchestrator(child_runner=_Runner(), admission=_Admission(), idempotency_store=s1)
    result = orch.compile_and_run("比較 BTC 與 ETH", ["BTC", "ETH"], idempotency_key="k2", caller_scope="s")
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

    crashing_orch = DualAssetOrchestrator(
        child_runner=CrashOnB(), admission=_Admission(), idempotency_store=store, lease_seconds=60,
    )
    with pytest.raises(asyncio.CancelledError):
        _run(crashing_orch, key="same-takeover")
    first_claims = set(crashed_children[0].claim_ids)

    now[0] += 61.0
    recovered_orch = DualAssetOrchestrator(
        child_runner=real, admission=_Admission(), idempotency_store=store, lease_seconds=60,
    )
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
            res = complete_fn(system, prompt)
            self.last_usage = ModelUsage(
                input_tokens=res.input_tokens, output_tokens=res.output_tokens,
                total_tokens=res.input_tokens + res.output_tokens,
                cost_usd=0.001,
            )
            return res.text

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


def test_llm_synthesis_records_cost_ledger_and_enforces_prompt_bounds(tmp_path):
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
    with pytest.raises(EvidenceBindingError):
        _run(orch)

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
@pytest.mark.parametrize("q", [
    "比較 BTC 與 ETH 的情緒", "比較 BTC 與 ETH 舆情", "比較 BTC 與 ETH 社交",
    "Compare BTC and ETH sentiment", "比較 BTC 與 ETH 走勢", "比較 BTC 與 ETH 币价",
    "比較 BTC 與 ETH 漲跌", "比較 BTC 與 ETH 市值", "比較 BTC 與 ETH 技術面",
    "比較 BTC 與 ETH 基本面", "Compare BTC and ETH market cap", "Compare BTC and ETH valuation",
    "Compare BTC and ETH returns", "比較 BTC 與 ETH on chain", "比較 BTC 與 ETH 链上",
    "比較 BTC 與 ETH 监管", "比較 BTC 與 ETH 新闻", "比較 BTC 與 ETH 操弄風險", "比較 BTC 與 ETH 時效",
    "不要比較 BTC 與 ETH", "別比較 BTC 與 ETH", "do not compare BTC and ETH",
    "為什麼大家喜歡比較 BTC 與 ETH", "比較 BTC 與 ETH 這句話是什麼意思",
])
def test_excluded_vertical_negation_and_meta_questions(q):
    assert compile_analysis_intent(q, ["BTC", "ETH"]).matched_official_template != "dual_asset_comparison"


@pytest.mark.parametrize("q", [
    "對比 BTC 與 ETH", "對照 BTC 與 ETH", "BTC vs ETH", "BTC versus ETH",
    "比较 BTC 与 ETH", "比 較 BTC 與 ETH", "Ｃｏｍｐａｒｅ ＢＴＣ ｖｓ ＥＴＨ",
])
def test_comparison_variants_and_nfkc(q):
    assert compile_analysis_intent(q, ["BTC", "ETH"]).matched_official_template == "dual_asset_comparison"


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
