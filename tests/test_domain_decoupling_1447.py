"""Extraction Gate 3 (#1447): generic platform contracts carry zero product vocabulary.

Covers all seven domain-decoupling seams plus the ``analysis_flow`` provider
resolution wiring debt, while asserting zero behavior drift on default
Bedrock / offline / AgentCore paths.
"""
from __future__ import annotations

import ast
import dataclasses
import json
import re
from pathlib import Path
from typing import Any

import pytest

import agent_platform_kit as kit
from agent_platform_kit.budget import (
    InMemoryQuotaGuard,
    MicrosReservation,
    PricingAdapter,
    PricingRequest,
    ProviderPricing,
    QuotaReservationProvider,
)
from agent_platform_kit.events import EventProjector, ExecutionEventLog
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
)
from agent_platform_kit.skill import CatalogSkillRegistry, SkillCatalog, SkillFamilySpec
from agent_platform_kit.upgrade import (
    ModuleDescriptor,
    StaticModuleCatalog,
    decision_transition,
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

# Case-insensitive product vocabulary that must never appear in the kit.
PRODUCT_TERMS = (
    "coin",
    "stance",
    "evidence",
    "hermes",
    "gyre",
    "report",
    "trust_weight",
    "trustscore",
    "market_judgment",
    "bedrock",
    "trustforge",
)


def test_kit_source_has_zero_product_vocabulary():
    hits: list[str] = []
    for path in sorted(KIT_SRC.glob("*.py")):
        raw = path.read_text(encoding="utf-8")
        text = raw.lower()
        for term in PRODUCT_TERMS:
            if term == "evidence":
                # ``Evidence`` as a schema/type name is forbidden; the lowercase
                # ``PolicyDecision.evidence`` audit-metadata bag (#416) is generic.
                if re.search(r"\bEvidence\b", raw):
                    hits.append(f"{path.name}: Evidence")
                continue
            # Word-boundary match avoids false positives such as "isinstance".
            if re.search(rf"\b{re.escape(term)}\b", text):
                hits.append(f"{path.name}: {term}")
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

    compiled = compile_typed_policy(
        {"family": "inventory", "policy": {"max_items": 12, "ignored": "x"}},
        schemas={"inventory": InventoryPolicy},
    )
    assert compiled == InventoryPolicy(max_items=12)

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
    with pytest.raises(ValueError, match="invalid quota settlement"):
        guard.settle(second, 600)
    with pytest.raises(ValueError, match="only an active reservation can be released"):
        guard.release(second)

    reservation = MicrosReservation(reservation_id="r", amount_micros=100)
    assert reservation.can_settle(0) is True
    assert reservation.can_settle(100) is True
    assert reservation.can_settle(101) is False
    assert reservation.can_settle(-1) is False
    assert reservation.can_settle(True) is False  # type: ignore[arg-type]

    from trustforge.quota import QuotaReservationProvider as AppQuotaProvider

    assert AppQuotaProvider is QuotaReservationProvider

    pricing = default_pricing_adapter()
    assert isinstance(pricing, PricingAdapter)
    assert isinstance(pricing, ProviderPricing)
    priced_model = next(iter(kit_model_pricing()))
    assert pricing.estimate_cost_usd(priced_model, 1000, 500) == estimate_cost(
        priced_model, 1000, 500
    )
    assert pricing.estimate_cost_usd("unknown-model", 1000, 500) == 0.0
    quote = pricing.quote(
        PricingRequest(provider_id="bedrock", sku=priced_model, input_units=1000, output_units=500)
    )
    assert quote.cost_usd == estimate_cost(priced_model, 1000, 500)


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
    assert decision.evidence["context"] == {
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
