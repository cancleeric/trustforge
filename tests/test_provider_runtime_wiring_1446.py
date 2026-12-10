"""Phase 2 / Extraction Gate 2 regressions (#1446).

Covers:
- No direct ``BedrockClient`` import/construction in orchestrator or pipeline.
- ``ModelProvider`` (complete / structured_output / usage) separated from
  ``AgentRuntime`` (run / session / tool / trace).
- ``AgentCoreLLMAdapter`` / ``AgentCoreModelProvider`` / ``AgentCoreRuntime``
  implemented with offline-testable injected invokers/clients (zero AWS calls).
- Production ``pipeline.run`` resolves real provider identities via
  ``resolve_providers()`` and drives all LLM consumers consistently.
- Default path vs injected ``ModelProvider`` path produce identical reports,
  evidence, and ledger cost events.
"""
from __future__ import annotations

import ast
import io
import json
from dataclasses import asdict
from pathlib import Path

import pytest

from agent_platform_kit import (
    AgentRuntime,
    BaseModelProvider,
    ModelProvider,
    ModelProviderError,
    ModelRequest,
    ModelResponse,
    ModelUsage,
    RuntimeToolCall,
    RuntimeTraceEvent,
)
from trustforge import pipeline as pl
from trustforge.agent.orchestrator import run_agent_pipeline
from trustforge.bedrock import BedrockClient, BedrockConfig, LLMResult
from trustforge.execlog import ExecutionLog
from trustforge.ingestion.base import Document
from trustforge.ports import (
    AgentCoreLLMAdapter,
    AgentCoreModelProvider,
    AgentCoreRuntime,
    BedrockLLMAdapter,
    BedrockModelProvider,
    NullAgentRuntime,
    resolve_providers,
)
from trustforge.schema import QuestionType

ROOT = Path(__file__).resolve().parents[1]
_PRICED_MODEL = "au.anthropic.claude-haiku-4-5-20251001-v1:0"


@pytest.fixture(autouse=True)
def _clean_provider_env(monkeypatch):
    for key in (
        "TRUSTFORGE_AGENTCORE",
        "TRUSTFORGE_AGENTCORE_RUNTIME_ARN",
        "TRUSTFORGE_AGENTCORE_MODEL_ID",
        "TRUSTFORGE_AGENTCORE_STANCE_MODEL_ID",
        "BEDROCK_MODEL_ID",
        "BEDROCK_HAIKU_MODEL_ID",
        "TRUSTFORGE_ONLINE_STANCE",
        "TRUSTFORGE_BEDROCK_DAILY_USD_CAP",
    ):
        monkeypatch.delenv(key, raising=False)


def _docs() -> list[Document]:
    return [
        Document(
            id="btc-p1", kind="price", source="ohlcv-csv",
            text="BTC 今日收盤 30000 美元，漲幅 1.2%。", ts=1_700_000_000.0,
        ),
        Document(
            id="btc-n1", kind="news", source="coindesk",
            text="分析師指出 BTC 現貨需求升溫，鏈上流入增加。", ts=1_700_000_100.0,
        ),
        Document(
            id="btc-r1", kind="regulatory", source="sec",
            text="監管機構發布 BTC 託管指引，市場關注後續合規進展。", ts=1_700_000_200.0,
        ),
    ]


def _cost_events(log: ExecutionLog) -> list[dict]:
    return [e["params"] for e in log.events if e["tool"] == "llm.cost"]


def _step_events(log: ExecutionLog) -> list[dict]:
    return [
        {k: v for k, v in e["params"].items() if k != "step_elapsed_sec"}
        for e in log.events if e["tool"] == "bedrock.complete"
    ]


# ═══════════════════════════════════════════════════════════════════════════════
# 1. Static guard: orchestrator & pipeline never import/construct BedrockClient
# ═══════════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    "relative",
    ["src/trustforge/agent/orchestrator.py", "src/trustforge/pipeline.py"],
)
def test_production_modules_do_not_import_or_construct_bedrock_client(relative: str):
    tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not any(alias.name == "BedrockClient" for alias in node.names), (
                f"{relative} must not import BedrockClient"
            )
        elif isinstance(node, ast.Import):
            assert not any(alias.name.endswith("BedrockClient") for alias in node.names)
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else (
                func.attr if isinstance(func, ast.Attribute) else ""
            )
            assert name != "BedrockClient", f"{relative} must not construct BedrockClient"


def test_orchestrator_client_parameter_uses_precise_protocol_union_not_any():
    import typing

    from trustforge.agent import orchestrator as orch
    from trustforge.ports import NullModelProvider

    for fn in (orch.build_report, orch.run_agent_pipeline):
        hint = typing.get_type_hints(fn)["client"]
        assert hint != typing.Any
        args = typing.get_args(hint)
        assert type(None) in args
        assert orch.OrchestratorClientLike in args
        assert ModelProvider in args

    # BedrockClient, the ModelProvider bridge, and NullModelProvider all satisfy
    # the declared entrypoint contract without runtime BedrockClient imports.
    assert isinstance(BedrockClient(offline=True), orch.OrchestratorClientLike)
    bridge_client, _ = orch._resolve_orchestrator_providers(None, NullModelProvider())
    assert isinstance(bridge_client, orch.OrchestratorClientLike)


# ═══════════════════════════════════════════════════════════════════════════════
# 2. ModelProvider vs AgentRuntime separation
# ═══════════════════════════════════════════════════════════════════════════════


class _MinimalModelProvider(BaseModelProvider):
    """Implements ONLY complete() — no BedrockClient, no session/tool surface."""

    provider_id = "minimal-test"

    def __init__(self, text: str = "模型生成敘述"):
        super().__init__()
        self.text = text
        self.requests: list[ModelRequest] = []

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return ModelResponse(
            text=self.text,
            model=_PRICED_MODEL,
            provider=self.provider_id,
            usage=self._track_usage(ModelUsage(
                input_tokens=100, output_tokens=20, total_tokens=120, cost_usd=0.0002,
            )),
            structured={"label": "entailment"} if request.response_format == "json" else None,
        )


def test_model_provider_only_runs_full_agent_pipeline_without_bedrock_client():
    provider = _MinimalModelProvider()
    log = ExecutionLog(now_fn=lambda: 1_700_000_300.0)

    report, evidence = run_agent_pipeline(
        "分析 BTC", "BTC", QuestionType.MULTI_SOURCE, _docs(),
        model_provider=provider,
        log=log,
        now_fn=lambda: 1_700_000_300.0,
        run_scope_id="phase2-minimal-model",
    )

    assert provider.requests, "narrative completion must go through ModelProvider.complete"
    assert report.coin == "BTC"
    assert evidence
    costs = _cost_events(log)
    assert costs and all(c["model"] == _PRICED_MODEL for c in costs)
    assert sum(c["cost_usd"] for c in costs) > 0
    # ModelProvider-only run must not require AgentRuntime methods.
    assert not hasattr(provider, "start_run")
    assert isinstance(provider, ModelProvider)
    assert not isinstance(provider, AgentRuntime)


def test_structured_output_and_usage_contract():
    class _JsonProvider(BaseModelProvider):
        provider_id = "json-test"

        def complete(self, request: ModelRequest) -> ModelResponse:
            return ModelResponse(
                text='```json\n{"answer": 42}\n```',
                model="m1",
                provider=self.provider_id,
                usage=self._track_usage(ModelUsage(
                    input_tokens=10, output_tokens=5, total_tokens=15, cost_usd=0.001,
                )),
            )

    provider = _JsonProvider()
    resp = provider.structured_output(
        ModelRequest(system="s", prompt="p"),
        schema={"type": "object", "required": ["answer"]},
    )
    assert resp.structured == {"answer": 42}
    assert provider.usage() == ModelUsage(
        input_tokens=10, output_tokens=5, total_tokens=15, cost_usd=0.001,
    )

    provider.structured_output(ModelRequest(system="s", prompt="p2"))
    assert provider.usage(cumulative=True).total_tokens == 30
    assert provider.usage(cumulative=True).cost_usd == pytest.approx(0.002)

    with pytest.raises(ModelProviderError) as excinfo:
        provider.structured_output(
            ModelRequest(system="s", prompt="p3"),
            schema={"type": "object", "required": ["missing_key"]},
        )
    assert excinfo.value.category == "bad_request"


def test_agent_runtime_lifecycle_is_independent_of_model_provider():
    runtime = resolve_providers(offline=True).runtime
    assert isinstance(runtime, NullAgentRuntime)
    assert isinstance(runtime, AgentRuntime)

    session = runtime.open_session({"purpose": "phase2"})
    run = runtime.invoke_tool(session, RuntimeToolCall(name="lookup", arguments={"q": "x"}))
    runtime.emit_trace(run.run_id, RuntimeTraceEvent(event="tool.done", payload={"ok": True}))

    assert run.status == "succeeded"
    assert runtime.traces[-1][1].event == "tool.done"
    assert runtime.cancel_run(run.run_id) is True


# ═══════════════════════════════════════════════════════════════════════════════
# 3. AgentCore adapters (implemented, offline-testable, fail-closed)
# ═══════════════════════════════════════════════════════════════════════════════


def test_agentcore_llm_adapter_complete_and_stance_with_injected_invoker():
    calls: list[dict] = []

    def fake_invoker(*, agent_name, input_text, session_id=None, runtime_payload=None):
        calls.append({
            "agent_name": agent_name,
            "input_text": input_text,
            "session_id": session_id,
            "runtime_payload": runtime_payload,
        })
        if (runtime_payload or {}).get("response_format") == "json":
            return {"run_id": "r1", "status": "succeeded", "output": {"label": "contradiction"}}
        return {"run_id": "r1", "status": "succeeded", "output": {"completion": "AgentCore 敘述"}}

    adapter = AgentCoreLLMAdapter(invoker=fake_invoker, session_id="s" * 36)
    assert adapter.complete("系統提示", "使用者問題") == "AgentCore 敘述"
    assert calls[0]["runtime_payload"] == {
        "system": "系統提示", "prompt": "使用者問題", "response_format": "text",
    }
    assert adapter.classify_stance("A 看漲", "B 看跌") == "contradiction"


def test_agentcore_llm_adapter_fails_closed_on_error_and_fails_safe_on_stance():
    def failing_invoker(**_kwargs):
        return {"run_id": "", "status": "failed", "output": {"error": "AgentCore invocation failed: TimeoutError"}}

    adapter = AgentCoreLLMAdapter(invoker=failing_invoker)
    with pytest.raises(RuntimeError, match="TimeoutError"):
        adapter.complete("s", "p")
    assert adapter.classify_stance("a", "b") == "neutral"

    def invalid_label_invoker(**_kwargs):
        return {"run_id": "r", "status": "succeeded", "output": {"completion": "not-a-label"}}

    assert AgentCoreLLMAdapter(invoker=invalid_label_invoker).classify_stance("a", "b") == "neutral"


def test_agentcore_missing_arn_fails_closed_without_aws_call():
    with pytest.raises(RuntimeError, match="TRUSTFORGE_AGENTCORE_RUNTIME_ARN"):
        AgentCoreModelProvider()
    with pytest.raises(RuntimeError, match="TRUSTFORGE_AGENTCORE_RUNTIME_ARN"):
        AgentCoreRuntime()


def test_agentcore_model_provider_uses_boto3_runtime_contract_and_parses_usage(monkeypatch):
    from unittest import mock

    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", "arn:aws:bedrock:us-east-1:123:runtime/secret-id")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_MODEL_ID", _PRICED_MODEL)
    boto_client = mock.Mock()
    boto_client.invoke_agent_runtime.return_value = {
        "runtimeSessionId": "12345678-1234-1234-1234-123456789012",
        "statusCode": 200,
        "response": io.BytesIO(json.dumps({
            "completion": '{"direction": "bullish"}',
            "usage": {"inputTokens": 12, "outputTokens": 7},
        }).encode("utf-8")),
    }
    provider = AgentCoreModelProvider(client=boto_client)

    resp = provider.structured_output(
        ModelRequest(system="sys", prompt="usr"),
        schema={"type": "object", "required": ["direction"]},
    )

    assert resp.provider == "agentcore"
    assert resp.structured == {"direction": "bullish"}
    assert resp.usage.input_tokens == 12
    assert resp.usage.output_tokens == 7
    # Runtime omitted cost_usd → fallback to estimate_cost(_PRICED_MODEL, 12, 7).
    assert resp.usage.cost_usd == pytest.approx(0.000047)
    assert provider.usage().total_tokens == 19
    sent = boto_client.invoke_agent_runtime.call_args.kwargs
    assert sent["agentRuntimeArn"] == "arn:aws:bedrock:us-east-1:123:runtime/secret-id"
    assert json.loads(sent["payload"])["prompt"] == "usr"


def test_agentcore_transport_error_never_leaks_arn(monkeypatch):
    from unittest import mock

    secret_arn = "arn:aws:bedrock:us-east-1:123:runtime/super-secret"
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", secret_arn)
    boto_client = mock.Mock()
    boto_client.invoke_agent_runtime.side_effect = RuntimeError(f"denied for {secret_arn}")

    provider = AgentCoreModelProvider(client=boto_client)
    with pytest.raises(ModelProviderError) as excinfo:
        provider.complete(ModelRequest(system="s", prompt="p"))
    assert secret_arn not in str(excinfo.value)


def test_agentcore_runtime_session_run_tool_trace_with_invoker():
    seen: list[dict] = []

    def fake_invoker(*, agent_name, input_text, session_id=None, runtime_payload=None):
        seen.append({"input_text": input_text, "session_id": session_id, "payload": runtime_payload})
        return {"run_id": "ac-run-1", "status": "succeeded", "output": {"completion": "ok"}}

    runtime = AgentCoreRuntime(invoker=fake_invoker)
    session = runtime.open_session({"tenant": "t1"})
    assert len(session.session_id) >= 33

    run = runtime.run(
        session,
        input={"prompt": " summarize "},
        tools=[RuntimeToolCall(name="search", arguments={"q": "btc"})],
    )
    runtime.emit_trace(run.run_id, RuntimeTraceEvent(event="run.completed"))

    assert run.status == "succeeded"
    assert run.output == {"completion": "ok"}
    assert seen[0]["session_id"] == session.session_id
    assert seen[0]["payload"]["tools"][0]["name"] == "search"
    assert runtime.cancel_run(run.run_id) is True
    assert runtime.cancel_run("unknown") is False


def test_resolve_providers_agentcore_identity_consistent_across_consumers(monkeypatch):
    def fake_invoker(*, agent_name, input_text, session_id=None, runtime_payload=None):
        return {"run_id": "r", "status": "succeeded", "output": {"completion": "ok"}}

    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    ps = resolve_providers(agentcore_invoker=fake_invoker)

    assert isinstance(ps.llm, AgentCoreLLMAdapter)
    assert isinstance(ps.model, AgentCoreModelProvider)
    assert isinstance(ps.runtime, AgentCoreRuntime)
    # All three resolved providers share the same underlying transport.
    assert ps.llm.transport is ps.model._transport
    assert ps.llm.transport is ps.runtime._transport
    by_key = {r.key: r.resolved for r in ps.resolutions}
    assert by_key["llm"] == by_key["model"] == by_key["runtime"] == "agentcore"


# ═══════════════════════════════════════════════════════════════════════════════
# 4. Production pipeline end-to-end provider resolution & identity consistency
# ═══════════════════════════════════════════════════════════════════════════════


def test_pipeline_default_offline_resolves_bedrock_identity_and_constructs_offline_client(monkeypatch):
    monkeypatch.setattr(pl, "collect", lambda *a, **kw: _docs())
    constructed: list[dict] = []
    real_init = BedrockClient.__init__

    def spy_init(self, *args, **kwargs):
        constructed.append(kwargs)
        return real_init(self, *args, **kwargs)

    monkeypatch.setattr(BedrockClient, "__init__", spy_init)

    report, evidence, log = pl.run(
        "BTC", "分析 BTC", QuestionType.MULTI_SOURCE,
        offline=True, run_scope_id="phase2-default-offline",
    )

    assert constructed == [{"offline": True, "stance_offline": True}]
    assert report.coin == "BTC" and evidence
    assert all(c["cost_usd"] == 0.0 and c["model"] == "offline" for c in _cost_events(log))

    resolutions = {
        e["params"]["key"]: e["params"]
        for e in log.events if e["tool"] == "provider.resolve"
    }
    assert resolutions["llm"]["resolved"] == "bedrock"
    assert resolutions["llm"]["configured"] == "offline"
    assert resolutions["llm"]["invoked"] is True
    assert resolutions["model"]["resolved"] == "bedrock"
    assert resolutions["runtime"]["resolved"] == "null"
    assert resolutions["llm"]["fallback_reason"] == "offline=True"


def test_pipeline_live_bedrock_shares_single_resolved_client_across_all_consumers(monkeypatch):
    monkeypatch.setenv("BEDROCK_MODEL_ID", _PRICED_MODEL)
    monkeypatch.setattr(pl, "collect", lambda *a, **kw: _docs())
    monkeypatch.setattr(pl, "daily_cap_exceeded", lambda: False)

    constructed: list[BedrockClient] = []
    real_init = BedrockClient.__init__

    def spy_init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        constructed.append(self)

    monkeypatch.setattr(BedrockClient, "__init__", spy_init)
    monkeypatch.setattr(
        BedrockClient, "complete",
        lambda self, system, prompt: LLMResult(
            text="線上敘述", input_tokens=50, output_tokens=10, model_id=_PRICED_MODEL,
        ),
    )

    _report, _evidence, log = pl.run(
        "BTC", "分析 BTC", QuestionType.MULTI_SOURCE,
        data_mode="sample", llm_mode="bedrock", run_scope_id="phase2-live-shared",
    )

    assert len(constructed) == 1, "pipeline.run must resolve one shared BedrockClient"
    assert constructed[0].offline is False
    resolutions = {
        e["params"]["key"]: e["params"]
        for e in log.events if e["tool"] == "provider.resolve"
    }
    assert resolutions["llm"]["resolved"] == resolutions["model"]["resolved"] == "bedrock"
    assert resolutions["llm"]["configured"] == "bedrock"


def test_pipeline_agentcore_mode_runs_end_to_end_via_real_pricing_gate(monkeypatch):
    """Pure AgentCore env (no BEDROCK_MODEL_ID, no gate monkeypatch) runs online
    only when TRUSTFORGE_AGENTCORE_MODEL_ID is priced, and records real cost."""
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_MODEL_ID", _PRICED_MODEL)
    monkeypatch.setattr(pl, "collect", lambda *a, **kw: _docs())
    monkeypatch.setattr(pl, "daily_cap_exceeded", lambda: False)

    calls: list[str] = []

    def fake_invoker(*, agent_name, input_text, session_id=None, runtime_payload=None):
        calls.append(input_text)
        return {
            "run_id": "ac-1",
            "status": "succeeded",
            "output": {
                "completion": "AgentCore 管線敘述",
                "usage": {"input_tokens": 200, "output_tokens": 50},
            },
        }

    real_resolve = pl.resolve_providers

    def resolve_with_fake(**kwargs):
        kwargs["agentcore_invoker"] = fake_invoker
        return real_resolve(**kwargs)

    monkeypatch.setattr(pl, "resolve_providers", resolve_with_fake)

    report, _evidence, log = pl.run(
        "BTC", "分析 BTC", QuestionType.MULTI_SOURCE,
        data_mode="sample", llm_mode="bedrock", run_scope_id="phase2-agentcore-e2e",
    )

    assert calls, "AgentCore invoker must be called by the production pipeline"
    assert any("AgentCore 管線敘述" in line for line in report.inferences)
    resolutions = {
        e["params"]["key"]: e["params"]
        for e in log.events if e["tool"] == "provider.resolve"
    }
    assert resolutions["llm"]["resolved"] == "agentcore"
    assert resolutions["model"]["resolved"] == "agentcore"
    assert resolutions["runtime"]["resolved"] == "agentcore"
    costs = [c for c in _cost_events(log) if c["model"] == _PRICED_MODEL]
    assert costs and all(c["cost_usd"] > 0 for c in costs), (
        f"AgentCore paid calls must never be recorded as $0: {_cost_events(log)}"
    )


# ═══════════════════════════════════════════════════════════════════════════════
# 5. Zero-drift regression: default resolved path vs injected ModelProvider path
# ═══════════════════════════════════════════════════════════════════════════════


class _StubPricedBedrockClient:
    """Deterministic offline stub with priced usage; never touches boto3."""

    def __init__(self, config=None, offline: bool = False, stance_offline=None):
        self.config = config or BedrockConfig(model_id=_PRICED_MODEL)
        self.offline = offline
        self.stance_offline = offline if stance_offline is None else stance_offline
        self.cost_events: list[dict] = []
        self.last_claim_extraction_model_invoked = False

    def extract_claims_with_llm(self, docs, log=None, *, mode=None, question=None):
        from trustforge.trust.scoring import extract_claims
        self.last_claim_extraction_model_invoked = False
        return extract_claims(docs)

    def complete(self, system: str, prompt: str) -> LLMResult:
        if self.offline:
            return LLMResult(text="離線模式未執行線上模型生成。", input_tokens=0, output_tokens=0, model_id=None)
        return LLMResult(
            text="[1] 穩定敘述", input_tokens=200, output_tokens=50, model_id=self.config.model_id,
        )

    def classify_stance(self, a: str, b: str) -> str:
        return "neutral"


@pytest.mark.parametrize("offline", [True, False])
def test_default_pipeline_path_matches_injected_model_provider_path(monkeypatch, offline: bool):
    monkeypatch.setenv("BEDROCK_MODEL_ID", _PRICED_MODEL)
    monkeypatch.setattr(pl, "collect", lambda *a, **kw: _docs())
    monkeypatch.setattr(pl, "daily_cap_exceeded", lambda: False)
    monkeypatch.setattr("trustforge.bedrock.BedrockClient", _StubPricedBedrockClient)

    # Path A: production pipeline.run() → resolve_providers() → orchestrator.
    report_a, ev_a, log_a = pl.run(
        "BTC", "分析 BTC", QuestionType.MULTI_SOURCE,
        data_mode="sample", llm_mode="off" if offline else "bedrock",
        _log=ExecutionLog(run_id="hermes-phase2-parity"),
        run_scope_id="phase2-parity",
    )

    # Path B: inject a ModelProvider (no BedrockClient passed to orchestrator).
    stub_client = _StubPricedBedrockClient(offline=offline, stance_offline=offline)
    model_provider = BedrockModelProvider(client=stub_client)
    log_b = ExecutionLog(run_id="hermes-phase2-parity")
    report_b, ev_b = run_agent_pipeline(
        "分析 BTC", "BTC", QuestionType.MULTI_SOURCE, _docs(),
        model_provider=model_provider,
        log=log_b,
        run_scope_id="phase2-parity",
    )

    dict_a, dict_b = asdict(report_a), asdict(report_b)
    assert dict_a.pop("generated_at")
    assert dict_b.pop("generated_at")
    # pipeline.run() appends its own data_mode/llm_mode disclosure notes after
    # run_agent_pipeline returns; every orchestrator-produced limit must match.
    expected_outer_notes = ["本次使用離線示範樣本資料，不代表即時市場資料。"]
    if offline:
        expected_outer_notes.append("本次未使用線上模型生成；推論由結構化規則與可追溯證據產生。")
    assert dict_a["limits"] == dict_b["limits"] + expected_outer_notes
    dict_a["limits"] = dict_b["limits"]
    assert dict_a == dict_b
    assert [asdict(e) for e in ev_a] == [asdict(e) for e in ev_b]
    assert _cost_events(log_a) == _cost_events(log_b)
    assert _step_events(log_a) == _step_events(log_b)
    assert model_provider.usage(cumulative=True).input_tokens == sum(
        c["tokens_in"] for c in _cost_events(log_b) if c["model"] != "offline"
    )


def test_bedrock_model_provider_and_llm_adapter_share_underlying_client():
    client = _StubPricedBedrockClient(offline=True, stance_offline=True)
    ps = resolve_providers(llm=BedrockLLMAdapter(client=client), offline=True)
    assert isinstance(ps.model, BedrockModelProvider)
    assert ps.model.client is client


# ═══════════════════════════════════════════════════════════════════════════════
# 6. P1/P2 review findings: cost-gate integrity, reservation release, type safety
# ═══════════════════════════════════════════════════════════════════════════════


def test_agentcore_without_priced_model_fails_closed_and_never_calls_invoker(monkeypatch):
    """Pure AgentCore env without TRUSTFORGE_AGENTCORE_MODEL_ID must NOT be admitted
    online even if BEDROCK_MODEL_ID is priced, and must release its reservation."""
    from trustforge.budget_guard import _RESERVATION

    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", "arn:test:runtime")
    monkeypatch.setenv("BEDROCK_MODEL_ID", _PRICED_MODEL)  # must NOT admit AgentCore
    monkeypatch.setattr(pl, "collect", lambda *a, **kw: _docs())
    monkeypatch.setattr(pl, "daily_cap_exceeded", lambda: False)

    calls: list[str] = []

    def fake_invoker(**kwargs):
        calls.append(kwargs)
        return {"run_id": "x", "status": "succeeded", "output": {"completion": "should not run"}}

    real_resolve = pl.resolve_providers
    monkeypatch.setattr(
        pl, "resolve_providers",
        lambda **kw: real_resolve(**kw, agentcore_invoker=fake_invoker),
    )

    report, _ev, log = pl.run(
        "BTC", "分析 BTC", QuestionType.MULTI_SOURCE,
        data_mode="sample", llm_mode="bedrock", run_scope_id="phase2-ac-unpriced",
    )

    assert calls == [], "unpriced AgentCore must never receive a paid invocation"
    assert any("TRUSTFORGE_AGENTCORE_MODEL_ID" in s and "尚未登記計價" in s for s in report.limits)
    assert all(c["cost_usd"] == 0.0 for c in _cost_events(log))
    assert _RESERVATION._reserved == pytest.approx(0.0)


def test_agentcore_unpriced_model_blocks_online_stance_only(monkeypatch):
    """Narrative off + online-stance requested under AgentCore requires priced stance model."""
    from trustforge.budget_guard import _RESERVATION

    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", "arn:test:runtime")
    monkeypatch.setenv("TRUSTFORGE_ONLINE_STANCE", "1")
    monkeypatch.setattr(pl, "collect", lambda *a, **kw: _docs())
    monkeypatch.setattr(pl, "daily_cap_exceeded", lambda: False)

    calls: list[str] = []
    real_resolve = pl.resolve_providers
    monkeypatch.setattr(
        pl, "resolve_providers",
        lambda **kw: real_resolve(**kw, agentcore_invoker=lambda **k: calls.append(k)),
    )

    report, _ev, log = pl.run(
        "BTC", "分析 BTC", QuestionType.MULTI_SOURCE,
        data_mode="live", llm_mode="off", run_scope_id="phase2-ac-stance-unpriced",
    )

    assert calls == []
    assert any("TRUSTFORGE_AGENTCORE_MODEL_ID" in s for s in report.limits)
    assert _RESERVATION._reserved == pytest.approx(0.0)


def test_agentcore_honors_runtime_cost_usd_and_prices_stance_cost_events(monkeypatch):
    """Runtime-provided cost_usd > 0 wins; stance calls emit harvestable cost_events."""
    from trustforge.pipeline import _ProviderClient

    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_MODEL_ID", _PRICED_MODEL)

    def fake_invoker(*, agent_name, input_text, session_id=None, runtime_payload=None):
        if (runtime_payload or {}).get("response_format") == "json":
            return {
                "run_id": "s1", "status": "succeeded",
                "output": {
                    "label": "contradiction",
                    "usage": {"input_tokens": 40, "output_tokens": 10, "cost_usd": 0.012345},
                },
            }
        return {
            "run_id": "c1", "status": "succeeded",
            "output": {
                "completion": "runtime priced",
                "usage": {"input_tokens": 100, "output_tokens": 20, "cost_usd": 0.025},
            },
        }

    provider = AgentCoreModelProvider(invoker=fake_invoker)
    resp = provider.complete(ModelRequest(system="s", prompt="p"))
    assert resp.usage.cost_usd == pytest.approx(0.025)

    llm = AgentCoreLLMAdapter(invoker=fake_invoker, offline=True, stance_offline=False)
    client = _ProviderClient(llm, offline=True, stance_offline=False)
    assert client.classify_stance("A 看漲", "B 看跌") == "contradiction"
    assert client.cost_events == [{
        "model": _PRICED_MODEL, "tokens_in": 40, "tokens_out": 10, "cost_usd": 0.012345,
    }]

    log = ExecutionLog()
    from trustforge.agent.orchestrator import _harvest_stance_cost_events
    _harvest_stance_cost_events(client, log)
    assert client.cost_events == []
    assert _cost_events(log) == [{
        "model": _PRICED_MODEL, "tokens_in": 40, "tokens_out": 10, "cost_usd": 0.012345,
        "hermes": _cost_events(log)[0]["hermes"],
    }]


def test_agentcore_paid_usage_without_price_or_cost_usd_raises_model_provider_error():
    def fake_invoker(**_kwargs):
        return {
            "run_id": "x", "status": "succeeded",
            "output": {"completion": "paid", "usage": {"input_tokens": 10, "output_tokens": 5}},
        }

    provider = AgentCoreModelProvider(invoker=fake_invoker, model_id="unpriced-model")
    with pytest.raises(ModelProviderError, match="without a priced model"):
        provider.complete(ModelRequest(system="s", prompt="p"))
    assert provider.usage(cumulative=True).cost_usd == 0.0


def test_resolver_failure_releases_budget_reservation_across_repeated_runs(monkeypatch):
    """P1-2: resolve_providers() raising inside try...finally must not leak _reservation."""
    from trustforge.budget_guard import _RESERVATION

    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_MODEL_ID", _PRICED_MODEL)
    monkeypatch.delenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", raising=False)
    monkeypatch.setattr(pl, "collect", lambda *a, **kw: _docs())
    monkeypatch.setattr(pl, "daily_cap_exceeded", lambda: False)

    for _ in range(3):
        with pytest.raises(RuntimeError, match="TRUSTFORGE_AGENTCORE_RUNTIME_ARN"):
            pl.run(
                "BTC", "分析 BTC", QuestionType.MULTI_SOURCE,
                data_mode="sample", llm_mode="bedrock", run_scope_id="phase2-reservation-leak",
            )
        assert _RESERVATION._reserved == pytest.approx(0.0)


def test_as_model_provider_handles_custom_llm_with_provider_id():
    """P2-3: runtime_checkable ModelProvider must not misclassify legacy LLMProvider."""

    class CustomLLM:
        provider_id = "custom-legacy"

        def __init__(self):
            self.calls: list[tuple[str, str]] = []

        def complete(self, system: str, prompt: str) -> str:
            self.calls.append((system, prompt))
            return "custom text"

        def classify_stance(self, a: str, b: str) -> str:
            return "entailment"

    from trustforge.ports import as_model_provider

    custom = CustomLLM()
    adapted = as_model_provider(custom)
    resp = adapted.complete(ModelRequest(system="sys", prompt="usr"))
    assert resp.text == "custom text"
    assert custom.calls == [("sys", "usr")]


def test_run_agent_pipeline_accepts_model_provider_and_llm_provider_via_client_kwarg():
    """P2-4: passing providers directly as client= must bridge instead of crashing."""
    from trustforge.ports import FakeLLMProvider, FakeModelProvider

    model = FakeModelProvider(default_text="model via client kwarg")
    report_m, ev_m = run_agent_pipeline(
        "分析 BTC", "BTC", QuestionType.MULTI_SOURCE, _docs(),
        client=model, run_scope_id="phase2-client-model",
    )
    assert report_m.coin == "BTC" and ev_m
    assert model.calls, "ModelProvider passed as client= must receive completions"

    llm = FakeLLMProvider(default_response="llm via client kwarg")
    report_l, ev_l = run_agent_pipeline(
        "分析 BTC", "BTC", QuestionType.MULTI_SOURCE, _docs(),
        client=llm, run_scope_id="phase2-client-llm",
    )
    assert report_l.coin == "BTC" and ev_l
    assert any(c["method"] == "complete" for c in llm.calls)


def test_pure_model_provider_step1_honesty_step4_review_and_direction(monkeypatch):
    """P2-5: pure ModelProvider logs llm_active=False, runs Step 4, drives _direction."""
    from trustforge.agent import orchestrator as orch

    class _PurePricedProvider(BaseModelProvider):
        provider_id = "pure-priced"
        default_model = _PRICED_MODEL
        offline = False

        def __init__(self):
            super().__init__()
            self.calls: list[ModelRequest] = []

        def complete(self, request: ModelRequest) -> ModelResponse:
            self.calls.append(request)
            text = (
                '["補充限制一", "LIMITS_OK"]'
                if request.system == orch._STEP4_SYSTEM
                else '{"direction": "bullish", "confidence": 0.9, "reasoning": "pure"}'
                if "JSON" in request.system
                else "純 ModelProvider 敘述"
            )
            return ModelResponse(
                text=text, model=_PRICED_MODEL, provider=self.provider_id,
                usage=self._track_usage(ModelUsage(
                    input_tokens=100, output_tokens=20, total_tokens=120, cost_usd=0.0002,
                )),
            )

    provider = _PurePricedProvider()
    fixed_now = 1_700_000_500.0
    log = ExecutionLog(now_fn=lambda: fixed_now)
    report, _ev = run_agent_pipeline(
        "分析 BTC", "BTC", QuestionType.MULTI_SOURCE, _docs(),
        model_provider=provider, log=log, now_fn=lambda: fixed_now,
        run_scope_id="phase2-pure-provider",
    )

    steps = {e["params"]["step"]: e["params"] for e in log.events if e["tool"] == "bedrock.complete"}
    assert steps[1]["llm_active"] is False, "regex-only bridge must not claim LLM mode"
    assert 4 in steps, "online pure ModelProvider must run Step 4"
    assert steps[4]["model"] == _PRICED_MODEL
    assert "補充限制一" in report.limits

    # Without default_model, Step 4 still runs and labels from response.model.
    class _NoDefaultModelProvider(_PurePricedProvider):
        provider_id = "pure-no-default"
        default_model = None

    no_default = _NoDefaultModelProvider()
    log2 = ExecutionLog(now_fn=lambda: fixed_now)
    run_agent_pipeline(
        "分析 BTC", "BTC", QuestionType.MULTI_SOURCE, _docs(),
        model_provider=no_default, log=log2, now_fn=lambda: fixed_now,
        run_scope_id="phase2-pure-no-default",
    )
    steps2 = {e["params"]["step"]: e["params"] for e in log2.events if e["tool"] == "bedrock.complete"}
    assert steps2[1]["llm_active"] is False
    assert 4 in steps2 and steps2[4]["model"] == _PRICED_MODEL

    # _direction consumes the same pure ModelProvider when kernel_judgment is absent.
    scored = [
        type("SC", (), {
            "claim": type("C", (), {
                "doc": type("D", (), {"kind": "price"})(),
                "text": "BTC 上漲",
            })(),
        })()
    ]
    assert orch._direction(scored, model_provider=provider) == "偏多"


def test_resolve_providers_explicit_model_and_offline_llm_consistency(monkeypatch):
    """P2-6: explicit model derives matching llm; explicit offline llm blocks env runtime."""
    from trustforge.ports import FakeModelProvider, NullLLMAdapter

    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", "arn:test:runtime")

    fake_model = FakeModelProvider(default_text="explicit model")
    ps = resolve_providers(model=fake_model)
    assert not isinstance(ps.llm, NullLLMAdapter)
    assert ps.llm.complete("s", "p") == "explicit model"
    assert isinstance(ps.runtime, NullAgentRuntime)
    by_key = {r.key: r for r in ps.resolutions}
    assert by_key["llm"].resolved == by_key["model"].resolved == "explicit"
    assert by_key["runtime"].configured == "explicit"
    assert by_key["runtime"].resolved == "null"

    ps_offline = resolve_providers(llm=NullLLMAdapter())
    assert isinstance(ps_offline.runtime, NullAgentRuntime), (
        "explicit offline llm must not be paired with env-selected online AgentCoreRuntime"
    )


def test_step3_does_not_call_online_provider_when_client_is_offline():
    """P2-6: offline client + online ModelProvider must never issue a paid call."""
    calls: list[ModelRequest] = []

    class _OnlineSpy(BaseModelProvider):
        provider_id = "online-spy"
        offline = False

        def complete(self, request: ModelRequest) -> ModelResponse:
            calls.append(request)
            return ModelResponse(text="PAID", model="m", provider=self.provider_id)

    from trustforge.agent.orchestrator import build_report
    from trustforge.trust.scoring import Claim, aggregate, score

    docs = _docs()
    claims = [Claim(f"{d.id}#0", d.text, d) for d in docs]
    scored = score(claims, now=1_700_000_300.0, offline=True)
    brief = aggregate(scored, "分析 BTC", coin="BTC")
    log = ExecutionLog()
    report, _ev = build_report(
        "分析 BTC", "BTC", QuestionType.MULTI_SOURCE, brief,
        client=BedrockClient(offline=True),
        model_provider=_OnlineSpy(),
        log=log,
        run_scope_id="phase2-offline-no-paid-call",
    )
    assert calls == [], "offline Step 3 must not invoke an online paid ModelProvider"
    assert all(c["cost_usd"] == 0.0 and c["model"] == "offline" for c in _cost_events(log))
    assert report.coin == "BTC"


def test_null_model_provider_cost_label_and_kit_llm_provider_alias():
    """P2-7: NullModelProvider records 'offline' in ledger; kit keeps LLMProvider alias."""
    from agent_platform_kit import LLMProvider as KitLLMProvider
    from trustforge.ports import NullModelProvider

    class _LegacyKitImpl:
        def complete(self, prompt: str, *, max_tokens=None, model=None) -> str:
            return "ok"

    assert isinstance(_LegacyKitImpl(), KitLLMProvider)

    log = ExecutionLog()
    report, _ev = run_agent_pipeline(
        "分析 BTC", "BTC", QuestionType.MULTI_SOURCE, _docs(),
        model_provider=NullModelProvider(), log=log, run_scope_id="phase2-null-label",
    )
    assert report.coin == "BTC"
    costs = _cost_events(log)
    assert costs and all(c["model"] == "offline" and c["cost_usd"] == 0.0 for c in costs)


def test_agentcore_online_stance_wiring_harvests_real_cost_and_keeps_narrative_free(monkeypatch):
    """AgentCore narrative-offline + stance-online: stance pays & is harvested; narrative $0."""
    from trustforge.agent.orchestrator import _harvest_stance_cost_events
    from trustforge.pipeline import _client_from_llm_provider
    from trustforge.trust.scoring import build_stance_fn

    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", "arn:test:runtime")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_MODEL_ID", _PRICED_MODEL)

    def fake_invoker(*, agent_name, input_text, session_id=None, runtime_payload=None):
        return {
            "run_id": "st-1", "status": "succeeded",
            "output": {
                "label": "contradiction",
                "usage": {"input_tokens": 60, "output_tokens": 15},
            },
        }

    ps = resolve_providers(
        offline=True, stance_offline=False, agentcore_invoker=fake_invoker,
    )
    client = _client_from_llm_provider(ps.llm, offline=True, stance_offline=False)
    assert ps.model is not None and ps.model.offline is True

    stance_fn = build_stance_fn(stance_client=client)
    assert stance_fn is not None
    label = stance_fn("ZQXW 現貨買盤強勁大漲突破", "ZQXW 合約賣壓沉重大跌崩盤")
    assert label == "contradiction"

    log = ExecutionLog()
    _harvest_stance_cost_events(client, log)
    stance_costs = [c for c in _cost_events(log) if c["model"] == _PRICED_MODEL]
    assert len(stance_costs) == 1
    assert stance_costs[0]["tokens_in"] == 60
    assert stance_costs[0]["cost_usd"] == pytest.approx(0.000135)

    # Narrative completion through resolved offline AgentCoreModelProvider costs $0.
    narrative = ps.model.complete(ModelRequest(system="s", prompt="p"))
    assert narrative.usage.cost_usd == 0.0
    assert narrative.usage.total_tokens == 0
