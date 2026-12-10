"""Extraction Gate 3 (#1447): generic platform contracts carry zero product vocabulary.

Covers all seven domain-decoupling seams plus the ``analysis_flow`` provider
resolution wiring debt, while asserting zero behavior drift on default
Bedrock / offline / AgentCore paths.
"""
from __future__ import annotations

import ast
import dataclasses
import json
from collections import OrderedDict, defaultdict
from pathlib import Path
from typing import Any

import pytest

import agent_platform_kit as kit
from agent_platform_kit.budget import (
    FakeQuotaReservationProvider,
    InMemoryQuotaGuard,
    MicrosReservation,
    PricingAdapter,
    PricingRequest,
    ProviderPricing,
    QuotaRequest,
    QuotaReservationProvider,
    UnpricedModelError,
)
from agent_platform_kit.events import (
    REDACTED,
    EventProjector,
    ExecutionEventLog,
    redact_secrets,
)
from agent_platform_kit.policy import compile_typed_policy
from agent_platform_kit.ports import (
    LLMProvider as KitLLMProvider,
    ModelProvider,
    SourceConnector,
    SourceRequest,
    SourceResult,
)
from agent_platform_kit.security import (
    PolicyDecision,
    PolicyRequest,
    SecurityDecisionProvider,
    evaluate_security_decision,
    redact_policy_context,
)
from agent_platform_kit.skill import CatalogSkillRegistry, SkillCatalog, SkillFamilySpec
from agent_platform_kit.upgrade import (
    ModuleDescriptor,
    StaticModuleCatalog,
    decision_transition,
)
from tests.test_import_boundaries import (
    KIT_DOMAIN_TERM_ALLOWLIST,
    identifier_ngrams,
    kit_domain_term_hits,
)
from trustforge import upgrade_control
from trustforge.budget_guard import default_pricing_adapter
from trustforge.execution_event_log import HermesEventProjector, to_public_events
from trustforge.execlog import HERMES_NODES, ExecutionLog
from trustforge.ledger import estimate_cost
from trustforge.policy.compiler import compile_policy
from trustforge.policy.schema import FAMILY_SCHEMA
from trustforge.ports import (
    FakeLLMProvider,
    FakeSourceProvider,
    StanceClassifier,
    as_source_connector,
)
from trustforge.skills import SKILL_FAMILIES, TRUSTFORGE_SKILL_CATALOG, skill_id_for, validate_artifact

ROOT = Path(__file__).resolve().parents[1]
KIT_SRC = ROOT / "src" / "agent_platform_kit"


def test_kit_source_has_zero_product_vocabulary():
    extra_forbidden = {"bedrock", "trustforge"}
    hits: list[str] = []
    for path in sorted(KIT_SRC.rglob("*.py")):
        rel = path.relative_to(KIT_SRC)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        allowed = KIT_DOMAIN_TERM_ALLOWLIST.get(rel.name, frozenset())
        leaked = sorted(
            set(kit_domain_term_hits(rel, tree))
            | ((identifier_ngrams(tree) & extra_forbidden) - allowed)
        )
        if leaked:
            hits.append(f"{rel}: {leaked}")
    assert hits == []


def test_kit_public_symbols_and_dataclass_fields_have_no_product_vocabulary():
    leaked: list[str] = []
    for name in kit.__all__:
        if any(term in name.lower() for term in ("coin", "stance", "hermes", "gyre", "evidence")):
            leaked.append(f"symbol:{name}")
        obj = getattr(kit, name)
        if dataclasses.is_dataclass(obj):
            for field in dataclasses.fields(obj):
                if any(
                    term in field.name.lower()
                    for term in ("coin", "stance", "hermes", "gyre")
                ):
                    leaked.append(f"{name}.{field.name}")
    assert leaked == []


# ── 1. LLMProvider.classify_stance() stays in app ──────────────────────────


def test_stance_classifier_lives_in_app_not_kit():
    assert not hasattr(KitLLMProvider, "classify_stance")
    assert not hasattr(ModelProvider, "classify_stance")
    assert not hasattr(kit.BaseModelProvider, "classify_stance")

    fake = FakeLLMProvider(default_stance="entailment")
    assert isinstance(fake, KitLLMProvider)
    assert isinstance(fake, StanceClassifier)
    assert fake.classify_stance("A", "B") == "entailment"


# ── 2. SourceProvider.fetch(query, coin) → generic request/result envelope ──


def test_source_connector_envelope_and_app_coin_adapter():
    class InventoryConnector:
        def fetch(self, request: SourceRequest) -> SourceResult:
            return SourceResult(
                records=[{"query": request.query, **dict(request.parameters)}],
                source_id="inventory",
            )

    connector = InventoryConnector()
    assert isinstance(connector, SourceConnector)
    result = connector.fetch(SourceRequest(query="audit", parameters={"coin": "BTC"}))
    assert result.records == [{"query": "audit", "coin": "BTC"}]

    docs = [{"id": "d1", "text": "alpha"}, {"id": "d2", "text": "beta"}]
    app_source = FakeSourceProvider(documents=docs)
    adapted = as_source_connector(app_source)
    assert isinstance(adapted, SourceConnector)

    fetched = adapted.fetch(SourceRequest(query="risk", parameters={"coin": "ETH"}, limit=1))
    assert fetched.records == docs[:1]
    assert fetched.metadata == {"coin": "ETH"}
    assert app_source.calls == [{"method": "fetch", "query": "risk", "coin": "ETH"}]

    # Document dataclass instances are converted to JSON-compatible dicts in app.
    from trustforge.ingestion.base import Document

    doc = Document(id="d3", kind="news", source="wire", text="gamma", ts=123.0, meta={"k": 1})
    doc_result = as_source_connector(FakeSourceProvider(documents=[doc])).fetch(
        SourceRequest(query="risk", parameters={"coin": "BTC"})
    )
    assert isinstance(doc_result.records[0], dict)
    assert doc_result.records[0]["id"] == "d3"
    assert doc_result.records[0]["meta"] == {"k": 1}


# ── 3. ExecutionLog → generic event log in kit, Hermes projector in app ─────


def test_generic_event_log_and_hermes_projector_split():
    from trustforge.execution_event_log import ExecutionEventLog as AppEventLog

    assert AppEventLog is ExecutionEventLog
    projector = HermesEventProjector()
    assert isinstance(projector, EventProjector)

    log = ExecutionLog(now_fn=lambda: 1000.0, run_id="hermes-gate3")
    log.record("ingestion.collect", params={"coin": "BTC", "api_key": "secret"})
    log.record_llm_cost("model-x", tokens_in=10, tokens_out=4, cost_usd=0.002)

    lines = [json.loads(line) for line in log.to_jsonl().splitlines()]
    assert lines == log.events
    assert lines[1]["params"]["hermes"]["node_id"] == "source_ingestion"
    assert lines[1]["params"]["api_key"] == "[REDACTED]"
    manifest = log.manifest()
    assert manifest["agent"] == "hermes"
    assert manifest["nodes"] == [
        {"id": node_id, "label": label, "order": order}
        for node_id, label, order in HERMES_NODES
    ]
    public = to_public_events(log.events)
    assert all(set(event["params"]) == {"hermes"} for event in public)


def test_mapping_subclasses_cannot_bypass_secret_redaction():
    nested = OrderedDict([
        ("api_key", "sk-leak"),
        ("items", [defaultdict(lambda: None, {"Authorization": "Bearer leak"})]),
        ("safe", "visible"),
    ])
    redacted = redact_secrets({"outer": nested, "token": "leak"})
    assert redacted == {
        "outer": {"api_key": REDACTED, "items": [{"Authorization": REDACTED}], "safe": "visible"},
        "token": REDACTED,
    }

    class IntKeyDict(dict):
        pass

    policy_redacted = redact_policy_context(
        OrderedDict([
            ("password", "pw-leak"),
            (123, "numeric-key-ok"),
            ("nested", (defaultdict(lambda: None, {"secret": "s-leak"}),)),
        ])
    )
    assert policy_redacted == {
        "password": "<redacted>",
        123: "numeric-key-ok",
        "nested": ({"secret": "<redacted>"},),
    }
    assert redact_policy_context(IntKeyDict({"api_key": "k"})) == {"api_key": "<redacted>"}

    log = ExecutionLog(now_fn=lambda: 1000.0, run_id="hermes-subclass")
    log.record("custom.event", params={"nested": nested})
    blob = log.to_jsonl()
    assert "sk-leak" not in blob and "Bearer leak" not in blob
    assert REDACTED in blob


# ── 4. Skill registry → generic registry with app-injected family catalog ───


def test_skill_catalog_is_injected_without_fixed_kit_families():
    empty = SkillCatalog()
    assert empty.families() == frozenset()

    custom = SkillCatalog([
        SkillFamilySpec(name="social-listening", requires_approval=False),
        SkillFamilySpec(name="market-ops", requires_approval=True),
    ])
    registry = CatalogSkillRegistry(
        custom, {"skill-a": "social-listening", "skill-b": "market-ops"}
    )
    assert registry.is_known("skill-a") is True
    assert registry.requires_approval("skill-a") is False
    assert registry.requires_approval("skill-b") is True
    # Fail-closed for unknown skills.
    assert registry.is_known("unknown") is False
    assert registry.requires_approval("unknown") is True

    @dataclasses.dataclass(frozen=True)
    class OpsSchema:
        retries: int = 1

    typed_catalog = SkillCatalog([SkillFamilySpec(name="ops", schema=OpsSchema)])
    typed_catalog.validate_artifact({"family": "ops", "policy": {"retries": 3}})
    with pytest.raises(ValueError, match="expects int"):
        typed_catalog.validate_artifact({"family": "ops", "policy": {"retries": "many"}})

    # App injects its own five outer families.
    assert TRUSTFORGE_SKILL_CATALOG.families() == SKILL_FAMILIES
    assert skill_id_for("source") == "outer-source"
    with pytest.raises(ValueError, match="unsupported skill family"):
        skill_id_for("social-listening")
    with pytest.raises(ValueError, match="archived/forbidden"):
        validate_artifact({"family": "core", "rules": ["x"]})
    with pytest.raises(ValueError, match="non-empty rules"):
        validate_artifact({"family": "source", "rules": []})
    with pytest.raises(ValueError, match="core controls"):
        validate_artifact({"family": "source", "rules": ["x"], "trust_weights": {}})


# ── 5. Policy compilation → generic kit mechanism + app-injected schemas ────


def test_policy_compiler_accepts_app_injected_schemas():
    @dataclasses.dataclass(frozen=True)
    class InventoryPolicy:
        max_items: int = 5
        enabled: bool = True

    with pytest.raises(ValueError, match="requires a guard"):
        compile_typed_policy(
            {"family": "inventory", "policy": {"max_items": 12}},
            schemas={"inventory": InventoryPolicy},
        )

    compiled = compile_typed_policy(
        {"family": "inventory", "policy": {"max_items": 12, "ignored": "x"}},
        schemas={"inventory": InventoryPolicy},
        allow_unguarded=True,
    )
    assert compiled == InventoryPolicy(max_items=12)

    guarded_calls: list[Any] = []
    guarded = compile_typed_policy(
        {"family": "inventory"},
        schemas={"inventory": InventoryPolicy},
        guard=lambda artifact: guarded_calls.append(artifact),
    )
    assert guarded == InventoryPolicy() and len(guarded_calls) == 1

    # TrustForge app injection preserves typed compilation across all families.
    for family, schema_cls in FAMILY_SCHEMA.items():
        policy = compile_policy({"family": family, "rules": ["r"]})
        assert isinstance(policy, schema_cls)
    with pytest.raises(ValueError, match="unsupported policy family"):
        compile_policy({"family": "inventory", "rules": ["r"]})


# ── 6. Upgrade control → kit state machine + app-injected module catalog ────


def test_upgrade_state_machine_and_injected_module_catalog(monkeypatch, tmp_path):
    assert decision_transition("sandbox_passed", "approve").state == "approved"
    with pytest.raises(ValueError, match="passed sandbox"):
        decision_transition("llm_reviewed", "approve")

    monkeypatch.setenv("TRUSTFORGE_IMPROVEMENT_REPORT", str(tmp_path / "none.json"))
    monkeypatch.setenv("TRUSTFORGE_HISTORICAL_COVERAGE_REPORT", str(tmp_path / "cov.json"))

    class Catalog:
        def history(self):
            return []

        def manifest(self):
            return {
                "outer_skills": [
                    {"family": family, "revision": family * 12, "origin": "baseline"}
                    for family in sorted(SKILL_FAMILIES)
                ]
            }

    custom = StaticModuleCatalog((
        ModuleDescriptor(
            module_id="custom-connector",
            label="Custom Connector",
            plane="DATA PLANE",
            channel="sandbox-policy",
            family="source",
        ),
    ))
    projected = upgrade_control.upgrade_status(Catalog(), module_catalog=custom)
    assert [m["id"] for m in projected["modules"]] == ["custom-connector"]
    assert projected["coverage"] == {"registered": 1, "complete": True}

    default_projected = upgrade_control.upgrade_status(Catalog())
    assert len(default_projected["modules"]) == 31
    assert default_projected["modules"] == upgrade_control.upgrade_status(
        Catalog(), module_catalog=upgrade_control.TRUSTFORGE_MODULE_CATALOG
    )["modules"]


# ── 7a. Budget guard → generic quota reservation + app pricing adapter ──────


def test_generic_quota_reservation_and_bedrock_pricing_adapter():
    guard = InMemoryQuotaGuard(limit_micros=1_000)
    first = guard.reserve(600)
    with pytest.raises(RuntimeError, match="quota limit exceeded"):
        guard.reserve(500)
    guard.settle(first, 450)
    assert guard.get(first).state == "settled"
    assert guard.get(first).settled_micros == 450

    second = guard.reserve(500)
    guard.mark_uncertain(second)
    assert guard.get(second).state == "uncertain"
    with pytest.raises(ValueError, match="invalid quota settlement"):
        guard.settle(second, 600)
    # Uncertain reservations retain capacity until reconciled: valid settle allowed.
    guard.settle(second, 200)
    assert guard.get(second).state == "settled"
    assert guard.get(second).settled_micros == 200
    with pytest.raises(ValueError, match="only a reserved or uncertain reservation"):
        guard.release(second)

    third = guard.reserve(300)
    guard.mark_uncertain(third)
    guard.release(third)
    assert guard.get(third).state == "released"

    reservation = MicrosReservation(reservation_id="r", amount_micros=100)
    assert reservation.can_settle(0) is True
    assert reservation.can_settle(100) is True
    assert reservation.can_settle(101) is False
    assert reservation.can_settle(-1) is False
    assert reservation.can_settle(True) is False  # type: ignore[arg-type]

    from trustforge.quota import QuotaReservationProvider as AppQuotaProvider

    assert AppQuotaProvider is QuotaReservationProvider

    # Reservation IDs never collide after commit/release pops entries.
    fake_quota = FakeQuotaReservationProvider(capacity_units=10)
    r1 = fake_quota.reserve(QuotaRequest(account_id="a", units=4, operation="op"))
    fake_quota.commit(r1.reservation)
    r2 = fake_quota.reserve(QuotaRequest(account_id="a", units=4, operation="op"))
    assert r2.reservation.reservation_id != r1.reservation.reservation_id

    pricing = default_pricing_adapter()
    assert isinstance(pricing, PricingAdapter)
    assert isinstance(pricing, ProviderPricing)
    priced_model = next(iter(kit_model_pricing()))
    assert pricing.estimate_cost_usd(priced_model, 1000, 500) == estimate_cost(
        priced_model, 1000, 500
    )
    with pytest.raises(UnpricedModelError):
        pricing.estimate_cost_usd("unknown-model", 1000, 500)
    with pytest.raises(UnpricedModelError):
        pricing.quote(
            PricingRequest(provider_id="bedrock", sku="unknown-model", input_units=1, output_units=1)
        )
    with pytest.raises(ValueError, match="provider_id mismatch"):
        pricing.quote(
            PricingRequest(provider_id="other", sku=priced_model, input_units=1, output_units=1)
        )
    for bad_units in (1.5, -1, True):
        with pytest.raises(ValueError, match="non-negative integer"):
            pricing.estimate_cost_usd(priced_model, bad_units, 0)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="non-negative integer"):
            pricing.quote(
                PricingRequest(
                    provider_id="bedrock", sku=priced_model,
                    input_units=bad_units, output_units=0,  # type: ignore[arg-type]
                )
            )
    quote = pricing.quote(
        PricingRequest(provider_id="bedrock", sku=priced_model, input_units=1000, output_units=500)
    )
    assert quote.cost_usd == estimate_cost(priced_model, 1000, 500)
    assert quote.priced is True


def kit_model_pricing():
    from trustforge.ledger import PRICING

    return PRICING


# ── 7b. Security gate → generic decision contract in kit ────────────────────


def test_security_decision_contract_in_kit_fail_closed():
    from trustforge.ports import PolicyDecision as AppDecision
    from trustforge.ports import PolicyRequest as AppRequest

    assert AppDecision is PolicyDecision
    assert AppRequest is PolicyRequest

    class FailingGate:
        provider_id = "app-rules"

        def evaluate(self, request: PolicyRequest) -> PolicyDecision:
            raise RuntimeError("rule backend unavailable")

    gate = FailingGate()
    assert isinstance(gate, SecurityDecisionProvider)
    decision = evaluate_security_decision(
        gate,
        PolicyRequest(
            subject="user-1",
            action="analyze",
            resource="report",
            context={"token": "leak-me", "nested": {"password": "pw"}},
        ),
    )
    assert decision.allowed is False
    assert decision.action == "deny"
    assert decision.details["context"] == {
        "token": "<redacted>",
        "nested": {"password": "<redacted>"},
    }


# ── Wiring debt: analysis_flow.py routes all 3 client sites via resolver ────


def test_analysis_flow_has_no_direct_bedrock_client_calls():
    path = ROOT / "src" / "trustforge" / "analysis_flow.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    calls = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == "BedrockClient")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "BedrockClient")
        )
    ]
    assert calls == []


def test_analysis_flow_resolves_clients_via_resolve_providers(tmp_path, monkeypatch):
    from trustforge import analysis_flow, analysis_flow_ports, budget_guard

    priced_model = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
    monkeypatch.delenv("TRUSTFORGE_AGENTCORE", raising=False)
    monkeypatch.setattr(analysis_flow_ports, "_bedrock_allowed_provider", lambda: True)
    monkeypatch.setenv("BEDROCK_MODEL_ID", priced_model)

    constructed: list[dict[str, Any]] = []

    class FakeClient:
        def __init__(self, *, offline: bool):
            self.offline = offline
            self.stance_offline = offline
            self.last_claim_extraction_model_invoked = not offline
            self.config = type("Cfg", (), {"model_id": priced_model})()
            constructed.append({"offline": offline})

        def extract_claims_with_llm(self, docs, log=None, *, mode=None, question=None):
            if not self.offline and log is not None:
                log.record_llm_cost(self.config.model_id, 100, 50, 0.01)
            return []

    monkeypatch.setattr(analysis_flow, "BedrockClient", FakeClient)
    resolver_calls: list[dict[str, Any]] = []
    real_resolver = analysis_flow.resolve_providers

    def spy_resolver(**kwargs):
        resolver_calls.append(kwargs)
        return real_resolver(**kwargs)

    monkeypatch.setattr(analysis_flow, "resolve_providers", spy_resolver)
    released: list[Any] = []
    monkeypatch.setattr(
        budget_guard, "release_request_budget", lambda r, **k: released.append(r)
    )

    flow = analysis_flow.AnalysisFlow(tmp_path / "flow.sqlite3")
    package = {
        "docs": [],
        "log": ExecutionLog(run_id="gate3-live"),
        "job": {"job_id": "j1", "mode": "risk", "question": "q", "coin": "BTC"},
    }
    result = flow._stage_claim_extraction(package)

    assert result["client"].offline is False
    assert constructed == [{"offline": False}]
    assert resolver_calls[-1]["default_llm"] == "bedrock"
    assert resolver_calls[-1]["offline"] is False
    cost_events = [e for e in result["log"].events if e["tool"] == "llm.cost"]
    assert len(cost_events) == 1
    assert cost_events[0]["params"]["cost_usd"] == pytest.approx(0.01)
    assert cost_events[0]["params"]["model"] == priced_model
    assert len(released) == 1


def test_analysis_flow_agentcore_offline_client_uses_resolver(monkeypatch):
    from trustforge import analysis_flow

    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", "arn:test:runtime")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_MODEL_ID", "au.anthropic.claude-sonnet-4-6")

    def forbidden_invoker(**kwargs):
        raise AssertionError("offline stage client must never invoke AgentCore")

    client = analysis_flow._resolve_analysis_client(offline=True)
    client._provider._transport._invoker = forbidden_invoker
    assert client.offline is True
    assert client.complete("s", "p").text == "[offline]"
    assert client.extract_claims_with_llm([], mode="risk", question="q") == []


# ── F2: AgentCore authoritative cost, reservation & offline-state parity ────


def _minimal_multi_angle_report():
    from trustforge.multi_angle import synthesize_angles

    return synthesize_angles([], "BTC", "snap-cost")


def test_narrate_synthesis_uses_authoritative_cost(monkeypatch):
    from trustforge.bedrock import LLMResult
    from trustforge.multi_angle import narrate_synthesis

    monkeypatch.setenv("TRUSTFORGE_MULTI_ANGLE_NARRATION", "1")
    report = _minimal_multi_angle_report()

    class BoundedClient:
        offline = False
        last_cost_usd = 0.05
        last_model = "agentcore/runtime"

        def complete(self, system, prompt):
            return LLMResult(
                text="沒有獨立交叉佐證：" + "x" * 20,
                input_tokens=0, output_tokens=0, model_id=None,
            )

    log = ExecutionLog(run_id="ma-authoritative")
    narration = narrate_synthesis(report, BoundedClient(), log)
    assert narration == "沒有獨立交叉佐證：" + "x" * 20
    costs = [e for e in log.events if e["tool"] == "llm.cost"]
    assert len(costs) == 1
    assert costs[0]["params"]["cost_usd"] == pytest.approx(0.05)

    # Default Bedrock client without authoritative cost still uses estimate_cost.
    priced_model = next(iter(kit_model_pricing()))

    class PlainBedrockLike:
        offline = False

        def complete(self, system, prompt):
            return LLMResult(
                text="沒有獨立交叉佐證：" + "y" * 20,
                input_tokens=1000, output_tokens=500, model_id=priced_model,
            )

    log2 = ExecutionLog(run_id="ma-estimate")
    narrate_synthesis(report, PlainBedrockLike(), log2)
    cost2 = [e for e in log2.events if e["tool"] == "llm.cost"][0]
    assert cost2["params"]["cost_usd"] == pytest.approx(estimate_cost(priced_model, 1000, 500))


def test_as_model_provider_preserves_provider_client_authoritative_cost():
    from trustforge.bedrock import LLMResult
    from trustforge.pipeline import _ProviderClient
    from trustforge.ports import ModelRequest, ModelUsage, as_model_provider

    class FakeOnlineLLM:
        offline = False
        model_id = "agentcore/runtime"

        def __init__(self):
            self.last_usage = ModelUsage(input_tokens=0, output_tokens=0, cost_usd=0.05)
            self.last_model = "agentcore/runtime"

        def complete(self, system, prompt):
            return "z" * 20

    bridge = _ProviderClient(FakeOnlineLLM(), offline=False, stance_offline=False)
    assert bridge.complete("s", "p").text == "z" * 20
    model = as_model_provider(bridge)
    resp = model.complete(ModelRequest(system="s", prompt="p"))
    assert resp.usage.cost_usd == pytest.approx(0.05)


def test_analysis_flow_agentcore_step1_regex_skips_live_reservation(tmp_path, monkeypatch):
    from trustforge import analysis_flow, analysis_flow_ports, budget_guard

    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", "arn:test:runtime")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_MODEL_ID", "au.anthropic.claude-sonnet-4-6")
    monkeypatch.setattr(analysis_flow_ports, "_bedrock_allowed_provider", lambda: True)

    reserved: list[Any] = []
    unledgered: list[Any] = []
    monkeypatch.setattr(
        budget_guard, "try_reserve_request_budget",
        lambda *a, **k: reserved.append((a, k)) or 0.5,
    )
    monkeypatch.setattr(
        budget_guard, "record_unledgered_spend", lambda *a, **k: unledgered.append((a, k))
    )

    flow = analysis_flow.AnalysisFlow(tmp_path / "flow.sqlite3")
    package = {
        "docs": [],
        "log": ExecutionLog(run_id="agentcore-step1"),
        "job": {"job_id": "j-ac", "mode": "risk", "question": "q", "coin": "BTC"},
    }
    result = flow._stage_claim_extraction(package)

    assert reserved == [] and unledgered == []
    assert result["client"].offline is True
    assert result["client"].last_claim_extraction_model_invoked is False
    assert result["claim_extraction_context"]["model_invoked"] is False
    tools = [e["tool"] for e in result["log"].events]
    assert "llm.accounting_uncertain" not in tools
    assert "atomic.accounting_uncertain" not in tools
    step1_done = [e for e in result["log"].events if e["tool"] == "bedrock.complete"]
    assert len(step1_done) == 1 and step1_done[0]["params"]["llm_active"] is False


def test_analysis_flow_agentcore_step3_live_reresolves_online_client(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from trustforge import analysis_flow, budget_guard
    from trustforge.bedrock import LLMResult

    priced_model = "au.anthropic.claude-sonnet-4-6"
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", "arn:test:runtime")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_MODEL_ID", priced_model)

    invocations: list[dict[str, Any]] = []

    def fake_invoker(*, agent_name, input_text, session_id=None, runtime_payload=None):
        invocations.append({"input_text": input_text})
        return {
            "run_id": "ac-step3",
            "status": "succeeded",
            "output": {
                "completion": "線上敘事完成",
                "model": priced_model,
                "usage": {"input_tokens": 120, "output_tokens": 30, "cost_usd": 0.07},
            },
        }

    real_resolver = analysis_flow.resolve_providers

    def resolver_with_invoker(**kwargs):
        kwargs["agentcore_invoker"] = fake_invoker
        return real_resolver(**kwargs)

    monkeypatch.setattr(analysis_flow, "resolve_providers", resolver_with_invoker)
    monkeypatch.setattr(budget_guard, "try_reserve_request_budget", lambda *a, **k: 0.5)
    monkeypatch.setattr(budget_guard, "release_request_budget", lambda *a, **k: None)
    monkeypatch.setattr(budget_guard, "append_run", lambda *a, **k: True, raising=False)
    monkeypatch.setattr(analysis_flow, "append_run", lambda *a, **k: True)

    @contextmanager
    def live_gate(_log, **_kwargs):
        yield True

    monkeypatch.setattr(analysis_flow, "_bedrock_live_attempt", live_gate)

    seen_clients: list[Any] = []

    def fake_build_report(*args, client=None, log=None, **kwargs):
        seen_clients.append(client)
        assert client.offline is False
        assert client._provider.offline is False
        result = client.complete("system", "prompt")
        assert isinstance(result, LLMResult)
        log.record_llm_cost(result.model_id, result.input_tokens, result.output_tokens, client.last_cost_usd)
        return object(), []

    monkeypatch.setattr(analysis_flow, "build_report", fake_build_report)

    flow = analysis_flow.AnalysisFlow(tmp_path / "flow.sqlite3")
    monkeypatch.setattr(flow, "_agos_assert_tool_allowed", lambda *a, **k: True)
    monkeypatch.setattr(flow, "_agos_begin_tool", lambda *a, **k: "inv-1")
    monkeypatch.setattr(flow, "_agos_complete_tool", lambda *a, **k: None)
    monkeypatch.setattr(flow, "_agos_mark_evidence_used", lambda *a, **k: None)

    log = ExecutionLog(run_id="agentcore-step3")
    package = {
        "job": {"job_id": "j-ac3", "question": "q", "coin": "BTC", "question_type": "multi_source"},
        "client": analysis_flow._resolve_analysis_client(offline=True),
        "brief": None,
        "stance": None,
        "scored": [],
        "kernel_judgment": None,
        "log": log,
    }
    assert package["client"]._provider.offline is True

    flow._stage_evidence_assembly(package)

    assert len(invocations) == 1
    assert package["client"].offline is False
    costs = [e for e in log.events if e["tool"] == "llm.cost"]
    assert len(costs) == 1
    assert costs[0]["params"]["cost_usd"] == pytest.approx(0.07)


# ── N1 & Compatibility shim: PolicyDecision.evidence + AgentCore atomic batch ──


def test_policy_decision_evidence_backward_compatible_alias():
    canonical = PolicyDecision(action="allow", reason="matched", details={"rule": "r1"})
    assert canonical.details == {"rule": "r1"}
    assert canonical.evidence == {"rule": "r1"}
    with pytest.raises(dataclasses.FrozenInstanceError):
        canonical.details = {}  # type: ignore[misc]

    legacy = PolicyDecision(action="deny", reason="miss", evidence={"rule": "r2"})
    assert legacy.details == {"rule": "r2"}
    assert legacy.evidence == {"rule": "r2"}
    assert dataclasses.asdict(legacy) == {
        "action": "deny", "reason": "miss", "details": {"rule": "r2"},
    }
    replaced = dataclasses.replace(legacy, reason="updated")
    assert replaced.details == {"rule": "r2"} and replaced.evidence == {"rule": "r2"}

    with pytest.raises(TypeError, match="either details or evidence"):
        PolicyDecision(action="allow", reason="x", details={"a": 1}, evidence={"b": 2})


def test_agentcore_atomic_batch_completes_dual_receipts_and_settles(tmp_path, monkeypatch):
    from decimal import Decimal

    from trustforge import analysis_flow, analysis_flow_ports
    from trustforge.multi_angle_batch_store import ANGLE_MODES

    priced_model = "us.anthropic.claude-sonnet-4-6"
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", "arn:test:runtime")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_MODEL_ID", priced_model)
    monkeypatch.setenv("TRUSTFORGE_MULTI_ANGLE_NARRATION", "0")
    monkeypatch.delenv("TRUSTFORGE_ENV", raising=False)
    monkeypatch.setattr(analysis_flow_ports, "_bedrock_allowed_provider", lambda: True)

    invocations: list[str] = []

    def fake_invoker(*, agent_name, input_text, session_id=None, runtime_payload=None):
        invocations.append(input_text)
        return {
            "run_id": f"ac-{len(invocations)}",
            "status": "succeeded",
            "output": {
                "completion": "偏多",
                "model": priced_model,
                "usage": {"input_tokens": 100, "output_tokens": 20, "cost_usd": 0.01},
            },
        }

    real_resolver = analysis_flow.resolve_providers

    def resolver_with_invoker(**kwargs):
        kwargs["agentcore_invoker"] = fake_invoker
        return real_resolver(**kwargs)

    monkeypatch.setattr(analysis_flow, "resolve_providers", resolver_with_invoker)
    # Step 1 must never touch legacy per-call reservation on an atomic batch.
    monkeypatch.setattr(
        analysis_flow.budget_guard, "try_reserve_request_budget",
        lambda *a, **k: pytest.fail("atomic batch must not use legacy reserve"),
    )

    with analysis_flow.AnalysisFlow(tmp_path / "flow.db") as flow:
        monkeypatch.setattr(flow, "_spawn_worker", lambda *a, **k: None)
        submitted = flow.submit_multi_angle(
            "BTC", "agentcore atomic", caller_id="caller", idempotency_key="ac-atomic",
        )
        batch_id = flow._job(submitted["job_ids"]["risk"])["atomic_batch_id"]
        assert batch_id

        # Step 1 (pure regex) + Step 3 (live narrative) + terminal for all 5 jobs.
        for mode, job_id in submitted["job_ids"].items():
            package = flow._stage_source_ingestion({"job_id": job_id})
            package = flow._stage_claim_extraction(package)
            assert package["allocation_owner_token"]
            assert package["client"].offline is True
            assert package["claim_extraction_context"]["model_invoked"] is False

            store = flow._atomic_store()
            conn = store._connect()
            try:
                claim_row = conn.execute(
                    "SELECT actual_cost_usd FROM atomic_call_costs WHERE job_id=? AND slot='claim_extraction'",
                    (job_id,),
                ).fetchone()
            finally:
                conn.close()
            assert claim_row is not None and Decimal(claim_row[0]) == Decimal(0)

            package = flow._stage_trust_reasoning(package)
            package = flow._stage_evidence_assembly(package)
            assert package["client"].offline is False
            package = flow._stage_report_delivery(package)

            conn = store._connect()
            try:
                slots = {
                    row[0]: Decimal(row[1])
                    for row in conn.execute(
                        "SELECT slot,actual_cost_usd FROM atomic_call_costs WHERE job_id=?",
                        (job_id,),
                    ).fetchall()
                }
                outcome = conn.execute(
                    "SELECT state,actual_cost_usd FROM atomic_job_outcomes WHERE job_id=?",
                    (job_id,),
                ).fetchone()
            finally:
                conn.close()
            assert set(slots) == {"claim_extraction", "evidence_narrative"}
            assert slots["claim_extraction"] == Decimal(0)
            assert slots["evidence_narrative"] > 0
            assert outcome is not None and outcome[0] == "completed"

        settlement = flow._atomic_store().settle_batch(batch_id=batch_id)
        assert settlement.settled is True
        assert settlement.synthesis_claimed is True
        assert Decimal(0) < settlement.actual_cost_usd < Decimal("1.00")
        assert settlement.released_usd > 0
        assert len(invocations) > 0
        assert set(submitted["job_ids"]) == set(ANGLE_MODES)
