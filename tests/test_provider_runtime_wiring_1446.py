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
        "TRUSTFORGE_BEDROCK_REQUEST_MAX_USD",
        "TRUSTFORGE_BUDGET_GUARD_BACKEND",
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


def test_agentcore_paid_usage_without_price_or_cost_usd_records_conservative_bound():
    """PENDING-7 / R2-3: succeeded online call with unpriced/missing usage records
    the conservative request upper bound (> $0), never raises into a $0 swallow."""
    from trustforge.ports import _conservative_agentcore_call_cost_usd

    def fake_invoker(**_kwargs):
        return {
            "run_id": "x", "status": "succeeded",
            "output": {"completion": "paid", "usage": {"input_tokens": 10, "output_tokens": 5}},
        }

    provider = AgentCoreModelProvider(invoker=fake_invoker, model_id="unpriced-model")
    resp = provider.complete(ModelRequest(system="s", prompt="p"))
    assert resp.usage.cost_usd == pytest.approx(_conservative_agentcore_call_cost_usd("unpriced-model"))
    assert resp.usage.cost_usd >= 0.05
    assert provider.usage(cumulative=True).cost_usd > 0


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


# ═══════════════════════════════════════════════════════════════════════════════
# 7. CISO / adversarial round 2: offline ARN deferral, pricing integrity, worst-case
# ═══════════════════════════════════════════════════════════════════════════════


def test_agentcore_missing_arn_offline_and_cap_hit_still_return_offline_report(monkeypatch):
    """PENDING-6: TRUSTFORGE_AGENTCORE=1 without ARN must not crash offline or cap-hit runs."""
    from trustforge.budget_guard import _RESERVATION

    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    monkeypatch.delenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", raising=False)
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_MODEL_ID", _PRICED_MODEL)
    monkeypatch.setattr(pl, "collect", lambda *a, **kw: _docs())

    # 1) Bare offline=True run succeeds with $0.
    report_off, _ev, log_off = pl.run(
        "BTC", "分析 BTC", QuestionType.MULTI_SOURCE,
        offline=True, run_scope_id="phase2-ac-no-arn-offline",
    )
    assert report_off.coin == "BTC"
    assert all(c["cost_usd"] == 0.0 for c in _cost_events(log_off))

    # 2) Cap-hit forced offline in bedrock mode also succeeds without ARN.
    monkeypatch.setattr(pl, "daily_cap_exceeded", lambda: True)
    report_cap, _ev2, log_cap = pl.run(
        "BTC", "分析 BTC", QuestionType.MULTI_SOURCE,
        data_mode="live", llm_mode="bedrock", run_scope_id="phase2-ac-no-arn-cap",
    )
    assert report_cap.coin == "BTC"
    assert any("今日 Bedrock 預算已達上限" in s for s in report_cap.limits)
    assert _RESERVATION._reserved == pytest.approx(0.0)

    # 3) resolve_providers(offline=True) succeeds, but a real online invoke still fails closed.
    ps = resolve_providers(offline=True)
    with pytest.raises(RuntimeError, match="TRUSTFORGE_AGENTCORE_RUNTIME_ARN"):
        AgentCoreModelProvider(
            transport=ps.llm.transport, offline=False
        ).complete(ModelRequest(system="s", prompt="p"))


def test_agentcore_pricing_ignores_unregistered_remote_model_and_takes_higher_priced_rate(monkeypatch):
    """PENDING-7 / R2-1: remote output.model never zeroes pricing; registered higher rate wins."""
    sonnet_priced = "us.anthropic.claude-sonnet-4-6"  # (3.0, 15.0) per 1M
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_MODEL_ID", sonnet_priced)

    # Remote returns unprefixed/unregistered model id → must still price via configured model.
    def unregistered_remote(**_kwargs):
        return {
            "run_id": "r1", "status": "succeeded",
            "output": {
                "completion": "ok",
                "model": "anthropic.claude-sonnet-4-6",  # NOT in PRICING
                "usage": {"input_tokens": 1000, "output_tokens": 100},
            },
        }

    provider = AgentCoreModelProvider(invoker=unregistered_remote)
    resp = provider.complete(ModelRequest(system="s", prompt="p"))
    assert resp.usage.cost_usd == pytest.approx(0.0045)  # 1000*3/1M + 100*15/1M

    # Remote returns a *different registered* pricier model → take the higher estimate.
    def pricier_remote(**_kwargs):
        return {
            "run_id": "r2", "status": "succeeded",
            "output": {
                "completion": "ok",
                "model": "apac.anthropic.claude-sonnet-4-6",
                "usage": {"input_tokens": 1000, "output_tokens": 100, "cost_usd": 0.001},
            },
        }

    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_MODEL_ID", _PRICED_MODEL)  # haiku (1.0, 5.0)
    provider2 = AgentCoreModelProvider(invoker=pricier_remote)
    resp2 = provider2.complete(ModelRequest(system="s", prompt="p"))
    assert resp2.usage.cost_usd == pytest.approx(0.0045)


@pytest.mark.parametrize("bad_cost", [float("nan"), float("inf"), -0.5, "not-a-number", True])
@pytest.mark.parametrize("bad_tokens", [float("nan"), -10, "garbage"])
def test_agentcore_usage_numeric_validation_rejects_nan_inf_negative_and_garbage(bad_cost, bad_tokens):
    """PENDING-7 / R2-2: NaN/Inf/negative/non-numeric usage never poisons the ledger."""
    def fake_invoker(**_kwargs):
        return {
            "run_id": "r", "status": "succeeded",
            "output": {
                "completion": "ok",
                "usage": {
                    "input_tokens": bad_tokens,
                    "output_tokens": 20,
                    "cost_usd": bad_cost,
                },
            },
        }

    provider = AgentCoreModelProvider(invoker=fake_invoker, model_id=_PRICED_MODEL)
    resp = provider.complete(ModelRequest(system="s", prompt="p"))
    assert resp.usage.input_tokens == 0
    assert resp.usage.cost_usd > 0
    assert resp.usage.cost_usd == pytest.approx(resp.usage.cost_usd)
    assert resp.usage.cost_usd != float("inf")


def test_agentcore_runtime_cost_and_estimate_take_max_not_sum():
    """PENDING-7 / R2-2: max(runtime_cost, estimated_cost), never sum nor under-report."""
    def make_invoker(cost):
        def _invoke(**_kwargs):
            return {
                "run_id": "r", "status": "succeeded",
                "output": {
                    "completion": "ok",
                    "usage": {"input_tokens": 200, "output_tokens": 50, "cost_usd": cost},
                },
            }
        return _invoke

    estimated = 200 * 1.0 / 1e6 + 50 * 5.0 / 1e6  # 0.00045
    higher = AgentCoreModelProvider(invoker=make_invoker(0.01), model_id=_PRICED_MODEL)
    assert higher.complete(ModelRequest(system="s", prompt="p")).usage.cost_usd == pytest.approx(0.01)

    lower = AgentCoreModelProvider(invoker=make_invoker(0.0001), model_id=_PRICED_MODEL)
    assert lower.complete(ModelRequest(system="s", prompt="p")).usage.cost_usd == pytest.approx(estimated)


def test_agentcore_missing_usage_records_upper_bound_and_online_zero_ledger_retains_reservation(monkeypatch):
    """PENDING-7 / R2-3: succeeded online call without usage records upper bound;
    online-admitted $0 observer callback retains shared DynamoDB reservation."""
    from trustforge.budget_guard import _RESERVATION
    from trustforge.ports import _conservative_agentcore_call_cost_usd

    # 1) Succeeded AgentCore response with NO usage at all → conservative upper bound.
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_MODEL_ID", _PRICED_MODEL)
    monkeypatch.setattr(pl, "collect", lambda *a, **kw: _docs())
    monkeypatch.setattr(pl, "daily_cap_exceeded", lambda: False)

    real_resolve = pl.resolve_providers
    monkeypatch.setattr(
        pl, "resolve_providers",
        lambda **kw: real_resolve(
            **kw,
            agentcore_invoker=lambda **k: {
                "run_id": "r", "status": "succeeded", "output": {"completion": "no usage"},
            },
        ),
    )
    _report, _ev, log = pl.run(
        "BTC", "分析 BTC", QuestionType.MULTI_SOURCE,
        data_mode="sample", llm_mode="bedrock", run_scope_id="phase2-ac-no-usage",
    )
    costs = [c for c in _cost_events(log) if c["cost_usd"] > 0]
    assert costs and all(
        c["cost_usd"] == pytest.approx(_conservative_agentcore_call_cost_usd(_PRICED_MODEL))
        for c in costs
    )
    assert _RESERVATION._reserved == pytest.approx(0.0)

    # 2) DynamoDB shared reservation: online-admitted run with $0 observer → retained.
    monkeypatch.setenv("TRUSTFORGE_BUDGET_GUARD_BACKEND", "dynamodb")
    retained: list[float] = []
    released: list[float] = []
    monkeypatch.setattr(pl, "try_reserve_request_budget", lambda: 0.05)
    monkeypatch.setattr(pl, "mark_reservation_accounting_uncertain", retained.append)
    monkeypatch.setattr(pl, "release_request_budget", released.append)

    def zero_cost_pipeline(*args, ledger_persistence_observer=None, **kwargs):
        ledger_persistence_observer(True, 0.0)
        return type("R", (), {"limits": []})(), []

    monkeypatch.setattr(pl, "run_agent_pipeline", zero_cost_pipeline)
    pl.run(
        "BTC", "分析 BTC", QuestionType.MULTI_SOURCE,
        data_mode="sample", llm_mode="bedrock", run_scope_id="phase2-online-zero-retain",
    )
    assert retained == [0.05]
    assert released == []


def test_agentcore_stance_model_id_env_end_to_end_billing(monkeypatch):
    """PENDING-8: only TRUSTFORGE_AGENTCORE_STANCE_MODEL_ID set → online-stance bills at that rate."""
    from trustforge.agent.orchestrator import _harvest_stance_cost_events
    from trustforge.pipeline import _client_from_llm_provider
    from trustforge.trust.scoring import build_stance_fn

    sonnet = "apac.anthropic.claude-sonnet-4-6"  # (3.0, 15.0)
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", "arn:test:runtime")
    monkeypatch.delenv("TRUSTFORGE_AGENTCORE_MODEL_ID", raising=False)
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_STANCE_MODEL_ID", sonnet)
    monkeypatch.setenv("TRUSTFORGE_ONLINE_STANCE", "1")

    # Real pricing gate admits stance with only STANCE_MODEL_ID configured.
    from trustforge.budget_guard import online_stance_requested, stance_model_priced
    assert online_stance_requested() is True
    assert stance_model_priced() is True

    ps = resolve_providers(
        offline=True,
        stance_offline=False,
        agentcore_invoker=lambda **k: {
            "run_id": "s", "status": "succeeded",
            "output": {
                "label": "contradiction",
                "usage": {"input_tokens": 100, "output_tokens": 20},
            },
        },
    )
    client = _client_from_llm_provider(ps.llm, offline=True, stance_offline=False)
    stance_fn = build_stance_fn(stance_client=client)
    assert stance_fn("ZQXW 強勁看漲突破", "ZQXW 沉重看跌崩盤") == "contradiction"

    log = ExecutionLog()
    _harvest_stance_cost_events(client, log)
    costs = [c for c in _cost_events(log) if c["model"] == sonnet]
    assert len(costs) == 1
    assert costs[0]["cost_usd"] == pytest.approx(100 * 3.0 / 1e6 + 20 * 15.0 / 1e6)


def test_agentcore_sonnet_concurrent_reservation_rejects_over_cap(monkeypatch):
    """PENDING-9: AgentCore Sonnet worst-case reservation includes 2 narrative calls;
    concurrent requests beyond daily cap are rejected."""
    import threading

    from trustforge import budget_guard
    from trustforge.budget_guard import _RESERVATION

    sonnet = "apac.anthropic.claude-sonnet-4-6"
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", "arn:test:runtime")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_MODEL_ID", sonnet)
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_STANCE_MODEL_ID", _PRICED_MODEL)
    monkeypatch.delenv("TRUSTFORGE_WC_STANCE_MAX_CALLS", raising=False)

    assert budget_guard._narrative_worst_case_model_id() == sonnet
    assert budget_guard._stance_worst_case_model_id() == _PRICED_MODEL
    assert budget_guard._narrative_worst_case_max_calls(comparison=False) == 2
    assert budget_guard._narrative_worst_case_max_calls(comparison=True) == 4

    from trustforge.ledger import estimate_cost
    expected = (
        2 * estimate_cost(sonnet, budget_guard._NARRATIVE_WORST_CASE_INPUT_TOKENS, 1024)
        + budget_guard._stance_worst_case_max_calls(comparison=False)
        * estimate_cost(_PRICED_MODEL, budget_guard._STANCE_WORST_CASE_INPUT_TOKENS, 128)
    )
    per_req = budget_guard.request_max_cost_usd()
    assert per_req == pytest.approx(expected)

    # Cap allows exactly 2 concurrent in-flight requests.
    monkeypatch.setenv("TRUSTFORGE_BEDROCK_DAILY_USD_CAP", str(per_req * 2.5))
    monkeypatch.setattr(pl, "collect", lambda *a, **kw: _docs())
    monkeypatch.setattr(pl, "daily_cap_exceeded", lambda: False)

    n_threads = 6
    barrier = threading.Barrier(n_threads)
    release_gate = threading.Barrier(n_threads)
    admitted: list[bool] = []
    lock = threading.Lock()

    def fake_pipeline(*args, ledger_persistence_observer=None, **kwargs):
        offline = kwargs["client"].offline
        release_gate.wait(timeout=10)
        if ledger_persistence_observer is not None:
            ledger_persistence_observer(True, 0.0)
        with lock:
            admitted.append(not offline)
        return type("R", (), {"limits": []})(), []

    real_resolve = pl.resolve_providers
    monkeypatch.setattr(pl, "run_agent_pipeline", fake_pipeline)
    monkeypatch.setattr(
        pl, "resolve_providers",
        lambda **kw: real_resolve(**kw, agentcore_invoker=lambda **k: {}),
    )

    def worker():
        barrier.wait()
        pl.run(
            "BTC", "分析 BTC", QuestionType.MULTI_SOURCE,
            data_mode="sample", llm_mode="bedrock", run_scope_id="phase2-ac-conc",
        )

    threads = [threading.Thread(target=worker) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    assert admitted.count(True) == 2
    assert admitted.count(False) == 4
    assert _RESERVATION._reserved == pytest.approx(0.0)


def test_web_live_gate_aligns_with_agentcore_model_and_arn(monkeypatch):
    """CISO observation: Web _bedrock_allowed_resolved supports pure AgentCore env."""
    from trustforge import web

    monkeypatch.delenv("BEDROCK_MODEL_ID", raising=False)
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    monkeypatch.delenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", raising=False)
    monkeypatch.delenv("TRUSTFORGE_AGENTCORE_MODEL_ID", raising=False)

    assert web._bedrock_allowed_resolved() == (False, "env")

    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", "arn:test:runtime")
    assert web._bedrock_allowed_resolved() == (False, "env")

    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_MODEL_ID", _PRICED_MODEL)
    assert web._bedrock_allowed_resolved() == (True, "env")

    cfg = type("Cfg", (), {"bedrock_enabled": False})()
    assert web._bedrock_allowed_resolved(cfg=cfg) == (False, "config")


# ═══════════════════════════════════════════════════════════════════════════════
# 8. Adversarial round 3: OverflowError, offline runtime, comparison synthesis gate
# ═══════════════════════════════════════════════════════════════════════════════


def test_agentcore_huge_int_usage_does_not_raise_overflow_error(monkeypatch):
    """PENDING-11: json.loads parses 10**400 as arbitrary-precision int; float()
    raises OverflowError unless caught. Must fall back to conservative bound."""
    from unittest import mock

    from trustforge.ports import (
        _conservative_agentcore_call_cost_usd,
        _finite_nonnegative_float,
        _nonnegative_int,
    )

    assert _finite_nonnegative_float(10**400) is None
    assert _nonnegative_int(10**400) is None

    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", "arn:test:runtime")
    boto_client = mock.Mock()
    # Raw JSON integer literal with 401 digits → parsed by json.loads into 10**400.
    boto_client.invoke_agent_runtime.return_value = {
        "runtimeSessionId": "12345678-1234-1234-1234-123456789012",
        "statusCode": 200,
        "response": io.BytesIO(
            b'{"completion": "ok", "usage": {"inputTokens": '
            + b"1" + b"0" * 400
            + b', "outputTokens": 10, "cost_usd": '
            + b"9" * 400
            + b"}}"
        ),
    }
    provider = AgentCoreModelProvider(client=boto_client, model_id=_PRICED_MODEL)
    resp = provider.complete(ModelRequest(system="s", prompt="p"))
    assert resp.usage.input_tokens == 0
    assert resp.usage.output_tokens == 10
    assert resp.usage.cost_usd >= _conservative_agentcore_call_cost_usd(_PRICED_MODEL)


def test_agentcore_runtime_offline_flag_wired_and_start_run_makes_zero_calls(monkeypatch):
    """PENDING-10: resolve_providers(offline=True) wires runtime.offline=True and
    start_run never calls the remote invoker."""
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    monkeypatch.delenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", raising=False)
    calls: list[dict] = []

    def spy_invoker(**kwargs):
        calls.append(kwargs)
        return {"run_id": "should-not-happen", "status": "succeeded", "output": {}}

    ps = resolve_providers(offline=True, agentcore_invoker=spy_invoker)
    assert isinstance(ps.runtime, AgentCoreRuntime)
    assert ps.runtime.offline is True

    session = ps.runtime.start_session({"purpose": "offline-check"})
    run = ps.runtime.start_run(
        session, input={"prompt": "analyze"}, tools=[RuntimeToolCall(name="lookup")]
    )
    assert calls == [], "offline AgentCoreRuntime.start_run must not call transport"
    assert run.status == "failed"
    assert run.output == {"error": "AgentCore runtime is offline", "offline": True}

    # Explicit offline AgentCore llm also propagates offline=True to runtime.
    explicit = resolve_providers(
        llm=AgentCoreLLMAdapter(offline=True, invoker=spy_invoker)
    )
    assert explicit.runtime.offline is True
    explicit.runtime.start_run(session, input={"prompt": "x"})
    assert calls == []


def test_agentcore_sub_micro_cost_rounds_before_zero_check():
    """CISO P2: 0 < cost_usd < 5e-7 must hit conservative bound, not round to $0."""
    def tiny_cost_invoker(**_kwargs):
        return {
            "run_id": "tiny", "status": "succeeded",
            "output": {
                "completion": "ok",
                "usage": {"input_tokens": 1, "output_tokens": 0, "cost_usd": 1e-7},
            },
        }

    provider = AgentCoreModelProvider(invoker=tiny_cost_invoker, model_id="unpriced-model")
    resp = provider.complete(ModelRequest(system="s", prompt="p"))
    assert resp.usage.cost_usd >= 0.05


def _comparison_subrun_report(coin: str, *, degraded: bool = False):
    from trustforge.schema import Report

    return Report(
        coin=coin,
        question_type="comparison",
        question="比較",
        market_judgment="中性",
        facts=[],
        inferences=[],
        key_basis=[],
        confidence=0.5,
        limits=["本次未使用線上深度分析（今日 Bedrock 預算已達上限）"] if degraded else [],
        could_flip=[],
        contrarian=[],
        generated_at="2026-12-10T00:00:00Z",
    )


def _comparison_evidence(coin: str) -> list[Evidence]:
    from trustforge.schema import Evidence as _Ev

    return [
        _Ev(
            source=f"{coin}-src", fetched_at="2026-12-10T00:00:00Z",
            content_reference=f"{coin} 收盤價格", related_claim=f"{coin} 主張",
            kind="price", trust=0.8,
        )
    ]


def test_run_comparison_tail_synthesis_blocked_when_cap_hit_or_unpriced(monkeypatch):
    """PENDING-12: daily cap hit or unpriced AgentCore must NOT call tail synthesis."""
    from trustforge.budget_guard import _RESERVATION

    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", "arn:test:runtime")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_MODEL_ID", _PRICED_MODEL)

    calls: list[dict] = []

    def spy_invoker(**kwargs):
        calls.append(kwargs)
        return {"run_id": "x", "status": "succeeded", "output": {}}

    real_resolve = pl.resolve_providers
    monkeypatch.setattr(
        pl, "resolve_providers",
        lambda **kw: real_resolve(**kw, agentcore_invoker=spy_invoker),
    )

    # 1) daily_cap_exceeded() is True → both sub-runs degrade AND tail synthesis skipped.
    monkeypatch.setattr(pl, "daily_cap_exceeded", lambda: True)
    result = pl.run_comparison(
        "BTC", "ETH", "比較", data_mode="sample", llm_mode="bedrock",
        run_scope_id="phase2-cmp-cap-hit",
    )
    assert calls == [], "tail synthesis must not invoke provider when daily cap is exceeded"
    assert any("本次比較未使用線上模型綜合" in s for s in result.comparison.limits)
    assert any(e["tool"] == "comparison.synthesis.skipped" for e in result.log.events)
    assert _RESERVATION._reserved == pytest.approx(0.0)

    # 2) Sub-runs pass, but daily cap is exhausted right after sub-runs → tail skipped.
    # (pl.run is mocked here, so daily_cap_exceeded is only called by the tail gate.)
    calls.clear()
    monkeypatch.setattr(pl, "daily_cap_exceeded", lambda: True)
    monkeypatch.setattr(
        pl, "run",
        lambda coin, query, qtype, offline=False, data_dir=None, _log=None, **kw: (
            _comparison_subrun_report(coin), _comparison_evidence(coin), _log or ExecutionLog()
        ),
    )
    result2 = pl.run_comparison(
        "BTC", "ETH", "比較", data_mode="sample", llm_mode="bedrock",
        run_scope_id="phase2-cmp-cap-after-subruns",
    )
    assert calls == [], "tail synthesis must re-check daily cap after sub-runs complete"
    assert any("本次比較未使用線上模型綜合" in s for s in result2.comparison.limits)
    assert _RESERVATION._reserved == pytest.approx(0.0)

    # 3) Sub-runs degraded (e.g. unpriced AgentCore) → tail skipped even if cap not hit.
    monkeypatch.setattr(pl, "daily_cap_exceeded", lambda: False)
    monkeypatch.setattr(
        pl, "run",
        lambda coin, query, qtype, offline=False, data_dir=None, _log=None, **kw: (
            _comparison_subrun_report(coin, degraded=True), _comparison_evidence(coin),
            _log or ExecutionLog(),
        ),
    )
    result3 = pl.run_comparison(
        "BTC", "ETH", "比較", data_mode="sample", llm_mode="bedrock",
        run_scope_id="phase2-cmp-subrun-degraded",
    )
    assert calls == []
    assert any("本次比較未使用線上模型綜合" in s for s in result3.comparison.limits)


def test_run_comparison_online_synthesis_reserves_and_ledgers_cost(monkeypatch):
    """PENDING-12: admitted tail synthesis reserves budget, records llm.cost and append_run."""
    from trustforge.budget_guard import _RESERVATION, daily_cost_usd
    from trustforge.ledger import get_ledger

    valid_synthesis = json.dumps({
        "conclusion": "線上綜合：BTC 動能優於 ETH",
        "overall_confidence": 0.7,
        "dimensions": [
            {"dimension": dim, "finding": "雙邊結構化比較", "confidence": 0.6,
             "decision": "normal", "a_evidence_refs": [0], "b_evidence_refs": [0]}
            for dim in ("價格動能", "鏈上活動", "市場情緒", "生態發展")
        ],
    }, ensure_ascii=False)

    class _SynthesisClient:
        def __init__(self, *, offline: bool = False, stance_offline=None):
            self.offline = offline
            self.stance_offline = offline if stance_offline is None else stance_offline
            self.config = BedrockConfig(model_id=_PRICED_MODEL)
            self.cost_events: list[dict] = []

        def complete(self, system: str, prompt: str) -> LLMResult:
            assert self.offline is False
            return LLMResult(
                text=valid_synthesis, input_tokens=500, output_tokens=100,
                model_id=_PRICED_MODEL,
            )

    monkeypatch.setenv("BEDROCK_MODEL_ID", _PRICED_MODEL)
    monkeypatch.setattr(pl, "daily_cap_exceeded", lambda: False)
    monkeypatch.setattr(
        pl, "run",
        lambda coin, query, qtype, offline=False, data_dir=None, _log=None, **kw: (
            _comparison_subrun_report(coin), _comparison_evidence(coin),
            _log or ExecutionLog(),
        ),
    )
    monkeypatch.setattr("trustforge.bedrock.BedrockClient", _SynthesisClient)

    before_cost = daily_cost_usd()
    result = pl.run_comparison(
        "BTC", "ETH", "比較", data_mode="sample", llm_mode="bedrock",
        run_scope_id="phase2-cmp-online-synthesis",
    )

    assert result.comparison.conclusion == "線上綜合：BTC 動能優於 ETH"
    synth_costs = [
        c for c in _cost_events(result.log)
        if c["tokens_in"] == 500 and c["tokens_out"] == 100
    ]
    # Haiku pricing: 500/1M * $1 + 100/1M * $5 = $0.001
    assert len(synth_costs) == 1
    assert synth_costs[0]["cost_usd"] == pytest.approx(0.001)
    assert daily_cost_usd() == pytest.approx(before_cost + 0.001)
    records = get_ledger().read_all()
    assert any(
        r.get("question_type") == "comparison_synthesis"
        and r.get("total_cost_usd") == pytest.approx(0.001)
        for r in records
    )
    assert _RESERVATION._reserved == pytest.approx(0.0)


# ═══════════════════════════════════════════════════════════════════════════════
# 9. PENDING-13 / R4-1: comparison synthesis preserves AgentCore authoritative cost
# ═══════════════════════════════════════════════════════════════════════════════

_VALID_SYNTHESIS_JSON = json.dumps({
    "conclusion": "AgentCore 綜合：BTC 動能優於 ETH",
    "overall_confidence": 0.72,
    "dimensions": [
        {"dimension": dim, "finding": "雙邊結構化比較", "confidence": 0.6,
         "decision": "normal", "a_evidence_refs": [0], "b_evidence_refs": [0]}
        for dim in ("價格動能", "鏈上活動", "市場情緒", "生態發展")
    ],
}, ensure_ascii=False)


def _run_agentcore_comparison_synthesis(monkeypatch, agentcore_output: dict):
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", "arn:test:runtime")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_MODEL_ID", _PRICED_MODEL)
    monkeypatch.setattr(pl, "daily_cap_exceeded", lambda: False)
    monkeypatch.setattr(
        pl, "run",
        lambda coin, query, qtype, offline=False, data_dir=None, _log=None, **kw: (
            _comparison_subrun_report(coin), _comparison_evidence(coin),
            _log or ExecutionLog(),
        ),
    )
    real_resolve = pl.resolve_providers
    monkeypatch.setattr(
        pl, "resolve_providers",
        lambda **kw: real_resolve(
            **kw,
            agentcore_invoker=lambda **k: {
                "run_id": "ac-synth", "status": "succeeded", "output": agentcore_output,
            },
        ),
    )
    return pl.run_comparison(
        "BTC", "ETH", "比較", data_mode="sample", llm_mode="bedrock",
        run_scope_id="phase2-cmp-ac-authoritative",
    )


def test_agentcore_comparison_synthesis_missing_usage_ledgers_conservative_bound(monkeypatch):
    """PENDING-13 / R4-1: AgentCore synthesis without usage records >= $0.05 in
    both llm.cost and comparison_synthesis ledger (not estimate_cost(..., 0, 0)=$0)."""
    from trustforge.budget_guard import _RESERVATION
    from trustforge.ledger import get_ledger

    result = _run_agentcore_comparison_synthesis(
        monkeypatch, {"completion": _VALID_SYNTHESIS_JSON}
    )

    assert result.comparison.conclusion == "AgentCore 綜合：BTC 動能優於 ETH"
    synth_costs = [
        c for c in _cost_events(result.log)
        if c["tokens_in"] == 0 and c["tokens_out"] == 0 and c["cost_usd"] > 0
    ]
    assert len(synth_costs) == 1
    assert synth_costs[0]["cost_usd"] >= 0.05

    records = get_ledger().read_all()
    synth_records = [r for r in records if r.get("question_type") == "comparison_synthesis"]
    assert len(synth_records) == 1
    assert synth_records[0]["total_cost_usd"] >= 0.05
    assert _RESERVATION._reserved == pytest.approx(0.0)


def test_agentcore_comparison_synthesis_preserves_remote_cost_usd_with_zero_tokens(monkeypatch):
    """PENDING-13 / R4-1: remote cost_usd=$0.025 with 0 tokens is preserved end-to-end."""
    from trustforge.ledger import get_ledger

    result = _run_agentcore_comparison_synthesis(
        monkeypatch,
        {
            "completion": _VALID_SYNTHESIS_JSON,
            "usage": {"inputTokens": 0, "outputTokens": 0, "cost_usd": 0.025},
        },
    )

    assert result.comparison.conclusion == "AgentCore 綜合：BTC 動能優於 ETH"
    synth_costs = [
        c for c in _cost_events(result.log)
        if c["tokens_in"] == 0 and c["tokens_out"] == 0
    ]
    assert len(synth_costs) == 1
    assert synth_costs[0]["cost_usd"] == pytest.approx(0.025)

    synth_records = [
        r for r in get_ledger().read_all()
        if r.get("question_type") == "comparison_synthesis"
    ]
    assert len(synth_records) == 1
    assert synth_records[0]["total_cost_usd"] == pytest.approx(0.025)


def test_comparison_synthesis_zero_cost_does_not_release_dynamodb_reservation(monkeypatch):
    """PENDING-13: online-admitted tail synthesis with $0 total cost retains
    shared DynamoDB reservation instead of releasing on ledger write success."""
    valid_zero_client_calls: list[str] = []

    class _ZeroCostClient:
        def __init__(self, *, offline: bool = False, stance_offline=None):
            self.offline = offline
            self.stance_offline = offline if stance_offline is None else stance_offline
            self.config = BedrockConfig(model_id="unpriced-label")

        def complete(self, system: str, prompt: str) -> LLMResult:
            valid_zero_client_calls.append(prompt)
            return LLMResult(
                text=_VALID_SYNTHESIS_JSON, input_tokens=0, output_tokens=0,
                model_id="unpriced-label",
            )

    monkeypatch.setenv("BEDROCK_MODEL_ID", _PRICED_MODEL)
    monkeypatch.setenv("TRUSTFORGE_BUDGET_GUARD_BACKEND", "dynamodb")
    monkeypatch.setattr(pl, "daily_cap_exceeded", lambda: False)
    monkeypatch.setattr(
        pl, "run",
        lambda coin, query, qtype, offline=False, data_dir=None, _log=None, **kw: (
            _comparison_subrun_report(coin), _comparison_evidence(coin),
            _log or ExecutionLog(),
        ),
    )
    monkeypatch.setattr("trustforge.bedrock.BedrockClient", _ZeroCostClient)
    retained: list[float] = []
    released: list[float] = []
    monkeypatch.setattr(pl, "try_reserve_request_budget", lambda: 0.05)
    monkeypatch.setattr(pl, "mark_reservation_accounting_uncertain", retained.append)
    monkeypatch.setattr(pl, "release_request_budget", released.append)

    pl.run_comparison(
        "BTC", "ETH", "比較", data_mode="sample", llm_mode="bedrock",
        run_scope_id="phase2-cmp-zero-dynamodb",
    )

    assert valid_zero_client_calls, "tail synthesis should have executed"
    assert retained == [0.05]
    assert released == []


def test_run_comparison_rate_limit_reason_not_masked_by_subrun_degrade(monkeypatch):
    """dev-manager suggestion: force_stance_offline + online_stance_requested
    classifies tail skip as rate_limit even when sub-runs also degraded."""
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE", "1")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_RUNTIME_ARN", "arn:test:runtime")
    monkeypatch.setenv("TRUSTFORGE_AGENTCORE_MODEL_ID", _PRICED_MODEL)
    monkeypatch.setenv("TRUSTFORGE_ONLINE_STANCE", "1")
    monkeypatch.setattr(pl, "daily_cap_exceeded", lambda: False)
    monkeypatch.setattr(
        pl, "run",
        lambda coin, query, qtype, offline=False, data_dir=None, _log=None, **kw: (
            _comparison_subrun_report(coin, degraded=True), _comparison_evidence(coin),
            _log or ExecutionLog(),
        ),
    )

    result = pl.run_comparison(
        "BTC", "ETH", "比較", data_mode="live", llm_mode="bedrock",
        force_stance_offline=True, run_scope_id="phase2-cmp-rate-limit-reason",
    )

    skipped = [e for e in result.log.events if e["tool"] == "comparison.synthesis.skipped"]
    assert len(skipped) == 1
    assert skipped[0]["params"]["reason"] == "rate_limit"
    assert any("本 IP 線上分析請求過於頻繁" in s for s in result.comparison.limits)
