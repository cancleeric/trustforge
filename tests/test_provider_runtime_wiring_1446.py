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


def test_pipeline_agentcore_mode_runs_end_to_end_via_resolver(monkeypatch):
    """TRUSTFORGE_AGENTCORE=1 drives pipeline LLM work through AgentCore (mocked, $0 AWS)."""
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    # Budget guard still governs admission before provider resolution (fail-closed).
    monkeypatch.setattr(pl, "narrative_model_priced", lambda: True)
    monkeypatch.setattr(pl, "stance_model_priced", lambda: True)
    monkeypatch.setattr(pl, "collect", lambda *a, **kw: _docs())
    monkeypatch.setattr(pl, "daily_cap_exceeded", lambda: False)

    calls: list[str] = []

    def fake_invoker(*, agent_name, input_text, session_id=None, runtime_payload=None):
        calls.append(input_text)
        return {"run_id": "ac-1", "status": "succeeded", "output": {"completion": "AgentCore 管線敘述"}}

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

    def extract_claims_with_llm(self, docs, log=None, *, mode=None, question=None):
        from trustforge.trust.scoring import extract_claims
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
