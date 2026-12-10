"""Provider ports — Trust Kernel 的外層介面定義。

本模組定義 TrustForge 各子系統的 Protocol（ports），讓 Trust Kernel
與外層透過抽象介面互動，而非直接依賴具體實作。這是 Hexagonal Architecture
（ports-and-adapters）模式的「port」層。

設計原則：
  - 所有 Protocol 使用 @runtime_checkable 以支持 isinstance 驗證
  - 每個 Protocol 對應一個關注面（LLM / Cache / Source / Observability / Budget）
  - Adapter 實作放在 adapters.py（builtin）或外部模組（agentcore）
  - Trust Kernel 不直接 import 本模組——由外層（agent/pipeline）負責注入

Ref: Issue #386, Spec .kiro/specs/provider-ports-386.md
"""
from __future__ import annotations

import dataclasses
import inspect
import json
import math
import os
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, runtime_checkable

from agent_platform_kit.ports import (
    AgentRuntime,
    BaseAgentRuntime,
    BaseModelProvider,
    ModelErrorCategory,
    ModelProvider,
    ModelProviderError,
    ModelRequest,
    ModelResponse,
    ModelUsage,
    NullAgentRuntime,
    ProviderResolution,
    RunStatus,
    RuntimeCapability,
    RuntimeRun,
    RuntimeSession,
    RuntimeToolCall,
    RuntimeTraceEvent,
    SourceConnector,
    SourceRequest,
    SourceResult,
    TraceLevel,
    parse_json_text,
)
from agent_platform_kit.security import (
    DecisionAction,
    PolicyDecision,
    PolicyRequest,
    SecurityDecisionProvider,
    evaluate_security_decision,
    redact_policy_context,
)

# Backward-compatible alias: the generic runtime contract lives in agent_platform_kit.
AgentRuntimeProvider = AgentRuntime


# ═══════════════════════════════════════════════════════════════════════════════
# Port: generic Model Provider (re-exported from agent_platform_kit.ports)
# ═══════════════════════════════════════════════════════════════════════════════


# ═══════════════════════════════════════════════════════════════════════════════
# Port: legacy LLM Provider
# ═══════════════════════════════════════════════════════════════════════════════

@runtime_checkable
class LLMProvider(Protocol):
    """語言模型抽象。

    - complete()：通用文字生成（system prompt + user prompt）
    - classify_stance()：兩條主張的語意關係分類
      回傳值限定：'entailment' | 'contradiction' | 'neutral'
    """

    def complete(self, system: str, prompt: str) -> str:
        """Generate text completion given system and user prompt."""
        ...

    def classify_stance(self, claim_a: str, claim_b: str) -> str:
        """Classify semantic relationship between two claims.

        Returns one of: 'entailment', 'contradiction', 'neutral'.
        """
        ...


@runtime_checkable
class StanceClassifier(Protocol):
    """Application-owned semantic stance port (#1447).

    Stance vocabulary ('entailment' | 'contradiction' | 'neutral') is a
    TrustForge domain concern and intentionally stays out of ``agent_platform_kit``.
    """

    def classify_stance(self, claim_a: str, claim_b: str) -> str:
        """Classify the semantic relationship between two claims."""
        ...


# ═══════════════════════════════════════════════════════════════════════════════
# Port: Cache Provider
# ═══════════════════════════════════════════════════════════════════════════════

@runtime_checkable
class CacheProvider(Protocol):
    """快取存取抽象。

    - get()：讀取快取，miss 回傳 None
    - set()：寫入快取，帶 TTL（秒）
    """

    def get(self, key: str) -> dict | None:
        """Retrieve cached value by key. Returns None on miss."""
        ...

    def set(self, key: str, value: dict, ttl: int) -> None:
        """Store value with TTL in seconds."""
        ...


# ═══════════════════════════════════════════════════════════════════════════════
# Port: Source Provider
# ═══════════════════════════════════════════════════════════════════════════════

@runtime_checkable
class SourceProvider(Protocol):
    """多源資料連接器抽象。

    fetch() 依查詢與幣種抓取文件，回傳 list[dict]。
    每個 dict 應符合 Document schema（含 id/kind/source/text/ts/meta）。
    """

    def fetch(self, query: str, coin: str) -> list[dict]:
        """Fetch documents matching query and coin."""
        ...


class SourceProviderConnectorAdapter:
    """Adapt the app's coin/Document ``SourceProvider`` to kit ``SourceConnector``.

    The product selector travels in ``SourceRequest.parameters['coin']`` and the
    raw Document dicts are wrapped in ``SourceResult.records`` (#1447).
    """

    def __init__(self, provider: SourceProvider) -> None:
        self._provider = provider

    def fetch(self, request: SourceRequest) -> SourceResult:
        coin = str(request.parameters.get("coin", ""))
        documents = self._provider.fetch(request.query, coin)
        if request.limit is not None:
            documents = documents[: max(0, request.limit)]
        records = [self._to_record(doc) for doc in documents]
        return SourceResult(records=records, metadata={"coin": coin})

    @staticmethod
    def _to_record(doc: Any) -> Any:
        if isinstance(doc, dict):
            return doc
        if dataclasses.is_dataclass(doc) and not isinstance(doc, type):
            if hasattr(doc, "schema_version"):
                from .ingestion.cache import doc_to_dict

                return doc_to_dict(doc)
            return dataclasses.asdict(doc)
        return doc


def as_source_connector(provider: SourceProvider) -> SourceConnector:
    """Expose an application ``SourceProvider`` through the generic kit envelope."""
    return SourceProviderConnectorAdapter(provider)


# ═══════════════════════════════════════════════════════════════════════════════
# Port: Observability Provider
# ═══════════════════════════════════════════════════════════════════════════════

@runtime_checkable
class ObservabilityProvider(Protocol):
    """可觀測性抽象——發送遙測事件。"""

    def emit(self, event: str, payload: dict) -> None:
        """Emit a telemetry event with associated payload."""
        ...


# ═══════════════════════════════════════════════════════════════════════════════
# Port: Budget Provider
# ═══════════════════════════════════════════════════════════════════════════════

@runtime_checkable
class BudgetProvider(Protocol):
    """預算控管抽象。

    - check()：判斷此次呼叫是否在預算內（True = 允許）
    - record()：記錄實際消耗
    """

    def check(self, model_id: str, input_tokens: int, output_tokens: int) -> bool:
        """Check if the call is within budget. Returns True if allowed."""
        ...

    def record(self, model_id: str, input_tokens: int, output_tokens: int, cost_usd: float) -> None:
        """Record actual token consumption and cost."""
        ...


# ═══════════════════════════════════════════════════════════════════════════════
# Port: Security Decision Provider (re-exported from agent_platform_kit.security)
# ═══════════════════════════════════════════════════════════════════════════════
# DecisionAction / PolicyRequest / PolicyDecision / SecurityDecisionProvider /
# evaluate_security_decision / redact_policy_context live in the kit (#1447);
# product-specific Web/API/role rules remain in trustforge adapters.


# ═══════════════════════════════════════════════════════════════════════════════
# Port: Agent Runtime (re-exported from agent_platform_kit.ports)
# ═══════════════════════════════════════════════════════════════════════════════
# RunStatus / TraceLevel / RuntimeCapability / RuntimeSession / RuntimeToolCall /
# RuntimeTraceEvent / RuntimeRun / AgentRuntime (alias AgentRuntimeProvider) /
# ProviderResolution are imported from agent_platform_kit.ports above.


@dataclass
class ProviderSet:
    """一次執行所使用的全部 providers，由 resolve_providers() 產出。"""

    llm: LLMProvider | None = None
    cache: CacheProvider | None = None
    source: SourceProvider | None = None
    observability: ObservabilityProvider | None = None
    budget: BudgetProvider | None = None
    resolutions: list[ProviderResolution] = field(default_factory=list)
    model: ModelProvider | None = None
    runtime: AgentRuntime | None = None


# ═══════════════════════════════════════════════════════════════════════════════
# Fake implementations（測試用）
# ═══════════════════════════════════════════════════════════════════════════════

class FakeLLMProvider:
    """測試用 LLM fake——回傳固定文字，記錄呼叫歷史。"""

    def __init__(self, default_response: str = "fake response", default_stance: str = "neutral"):
        self.default_response = default_response
        self.default_stance = default_stance
        self.calls: list[dict] = []

    def complete(self, system: str, prompt: str) -> str:
        self.calls.append({"method": "complete", "system": system, "prompt": prompt})
        return self.default_response

    def classify_stance(self, claim_a: str, claim_b: str) -> str:
        self.calls.append({"method": "classify_stance", "claim_a": claim_a, "claim_b": claim_b})
        return self.default_stance


class FakeModelProvider:
    """Test model provider implementing the generic ModelProvider contract."""

    provider_id = "fake"

    def __init__(
        self,
        default_text: str = "fake model response",
        *,
        default_model: str = "fake-model",
        default_structured: dict[str, Any] | list[Any] | None = None,
        usage: ModelUsage | None = None,
    ) -> None:
        self.default_text = default_text
        self.default_model = default_model
        self.default_structured = default_structured
        self.usage = usage or ModelUsage()
        self.calls: list[ModelRequest] = []

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.calls.append(request)
        return ModelResponse(
            text=self.default_text,
            model=request.model or self.default_model,
            provider=self.provider_id,
            usage=self.usage,
            structured=self.default_structured if request.response_format == "json" else None,
        )


class NullModelProvider(BaseModelProvider):
    """Offline model provider that never calls an external service."""

    provider_id = "null"
    offline = True

    def __init__(self) -> None:
        super().__init__()

    def complete(self, request: ModelRequest) -> ModelResponse:
        structured: dict[str, Any] | None = {} if request.response_format == "json" else None
        return ModelResponse(
            text="",
            model=request.model or "offline/null",
            provider=self.provider_id,
            usage=self._track_usage(ModelUsage()),
            structured=structured,
        )


class FakeAgentRuntimeProvider(BaseAgentRuntime):
    """Test fake for the generic AgentRuntimeProvider contract."""

    runtime_id = "fake-agent-runtime"

    def __init__(self, capabilities: list[RuntimeCapability] | None = None) -> None:
        self._capabilities = capabilities or [RuntimeCapability(name="session")]
        self.sessions: list[RuntimeSession] = []
        self.runs: dict[str, RuntimeRun] = {}
        self.traces: list[tuple[str, RuntimeTraceEvent]] = []
        self.cancelled: list[str] = []

    def capabilities(self) -> list[RuntimeCapability]:
        return list(self._capabilities)

    def start_session(self, metadata: dict[str, Any] | None = None) -> RuntimeSession:
        session = RuntimeSession(
            session_id=f"session-{len(self.sessions) + 1}",
            metadata=dict(metadata or {}),
        )
        self.sessions.append(session)
        return session

    def start_run(
        self,
        session: RuntimeSession,
        *,
        input: dict[str, Any],
        tools: list[RuntimeToolCall] | None = None,
    ) -> RuntimeRun:
        run = RuntimeRun(
            run_id=f"run-{len(self.runs) + 1}",
            status="running",
            output={
                "session_id": session.session_id,
                "input": dict(input),
                "tools": [tool.name for tool in tools or []],
            },
        )
        self.runs[run.run_id] = run
        return run

    def cancel_run(self, run_id: str) -> bool:
        if run_id not in self.runs:
            return False
        self.runs[run_id] = RuntimeRun(run_id=run_id, status="cancelled")
        self.cancelled.append(run_id)
        return True

    def trace(self, run_id: str, event: RuntimeTraceEvent) -> None:
        self.traces.append((run_id, event))


class FakeCacheProvider:
    """測試用記憶體快取——dict-backed，記錄操作歷史。"""

    def __init__(self) -> None:
        self._store: dict[str, dict] = {}
        self.calls: list[dict] = []

    def get(self, key: str) -> dict | None:
        self.calls.append({"method": "get", "key": key})
        return self._store.get(key)

    def set(self, key: str, value: dict, ttl: int) -> None:
        self.calls.append({"method": "set", "key": key, "ttl": ttl})
        self._store[key] = value


class FakeSourceProvider:
    """測試用資料源——回傳預設文件 list。"""

    def __init__(self, documents: list[dict] | None = None):
        self._documents = documents or []
        self.calls: list[dict] = []

    def fetch(self, query: str, coin: str) -> list[dict]:
        self.calls.append({"method": "fetch", "query": query, "coin": coin})
        return self._documents


class FakeObservabilityProvider:
    """測試用遙測——記錄所有 emit 事件。"""

    def __init__(self) -> None:
        self.events: list[dict] = []

    def emit(self, event: str, payload: dict) -> None:
        self.events.append({"event": event, "payload": payload})


class FakeBudgetProvider:
    """測試用預算——預設允許，記錄所有呼叫。"""

    def __init__(self, allow: bool = True):
        self._allow = allow
        self.checks: list[dict] = []
        self.records: list[dict] = []

    def check(self, model_id: str, input_tokens: int, output_tokens: int) -> bool:
        self.checks.append({"model_id": model_id, "input_tokens": input_tokens, "output_tokens": output_tokens})
        return self._allow

    def record(self, model_id: str, input_tokens: int, output_tokens: int, cost_usd: float) -> None:
        self.records.append({
            "model_id": model_id, "input_tokens": input_tokens,
            "output_tokens": output_tokens, "cost_usd": cost_usd,
        })


class FakeSecurityDecisionProvider:
    """Test fake for the generic SecurityDecisionProvider contract."""

    provider_id = "fake-security"

    def __init__(self, decision: PolicyDecision | None = None, *, failure: Exception | None = None) -> None:
        self.decision = decision or PolicyDecision(action="allow", reason="matched")
        self.failure = failure
        self.requests: list[PolicyRequest] = []

    def evaluate(self, request: PolicyRequest) -> PolicyDecision:
        self.requests.append(request)
        if self.failure is not None:
            raise self.failure
        return self.decision


# ═══════════════════════════════════════════════════════════════════════════════
# Builtin Adapters（production 用）
# ═══════════════════════════════════════════════════════════════════════════════


class BedrockLLMAdapter:
    """Builtin LLM adapter via bedrock.BedrockClient."""

    def __init__(self, client=None):
        if client is None:
            from .bedrock import BedrockClient
            self._client = BedrockClient()
        else:
            self._client = client

    @property
    def client(self):
        """Return the underlying Bedrock client for legacy orchestration bridges."""
        return self._client

    def complete(self, system: str, prompt: str) -> str:
        return self._client.complete(system=system, prompt=prompt).text

    def classify_stance(self, claim_a: str, claim_b: str) -> str:
        return self._client.classify_stance(claim_a, claim_b)


class BedrockModelProvider(BaseModelProvider):
    """Builtin provider-neutral model adapter via bedrock.BedrockClient."""

    provider_id = "bedrock"

    def __init__(self, client=None):
        super().__init__()
        if client is None:
            from .bedrock import BedrockClient
            self._client = BedrockClient()
        else:
            self._client = client

    @property
    def client(self):
        """Return the underlying Bedrock client for compatibility bridges."""
        return self._client

    @property
    def offline(self) -> bool:
        return bool(getattr(self._client, "offline", False))

    @property
    def default_model(self) -> str | None:
        return getattr(getattr(self._client, "config", None), "model_id", None)

    def complete(self, request: ModelRequest) -> ModelResponse:
        try:
            result = self._client.complete(system=request.system, prompt=request.prompt)
        except TimeoutError as exc:
            raise ModelProviderError(str(exc), category="timeout") from exc
        except PermissionError as exc:
            raise ModelProviderError(str(exc), category="auth_error") from exc
        except ValueError as exc:
            raise ModelProviderError(str(exc), category="bad_request") from exc
        except Exception as exc:
            raise ModelProviderError(str(exc), category="unknown") from exc

        # Preserve ``None`` model when offline so ledger consumers record "offline"
        # (rather than a synthetic model id) exactly as before.
        model = request.model or result.model_id or ""
        total_tokens = result.input_tokens + result.output_tokens
        cost_usd = 0.0
        if result.model_id:
            from .ledger import estimate_cost
            cost_usd = estimate_cost(result.model_id, result.input_tokens, result.output_tokens)
        usage = self._track_usage(ModelUsage(
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            total_tokens=total_tokens,
            cost_usd=cost_usd,
        ))
        return ModelResponse(
            text=result.text,
            model=model,
            provider=self.provider_id,
            usage=usage,
            structured=None,
        )


def authoritative_call_cost(client: Any) -> float | None:
    """Read provider-authoritative cost from a client without Mock/NaN coercion.

    Checks ``last_cost_usd`` then ``last_usage.cost_usd``; returns ``None`` when
    absent or not a finite non-negative number so callers fall back to ledger
    estimation (#1447 F2).
    """
    for candidate in (
        getattr(client, "last_cost_usd", None),
        getattr(getattr(client, "last_usage", None), "cost_usd", None),
    ):
        if (
            isinstance(candidate, (int, float))
            and not isinstance(candidate, bool)
            and math.isfinite(candidate)
            and candidate >= 0
        ):
            return float(candidate)
    return None


class _LegacyClientModelProvider(BaseModelProvider):
    """Adapt a legacy duck-typed ``complete(system, prompt) -> LLMResult`` client to ModelProvider."""

    provider_id = "legacy"

    def __init__(self, client: Any) -> None:
        super().__init__()
        self._client = client

    @property
    def offline(self) -> bool:
        return bool(getattr(self._client, "offline", False))

    @property
    def default_model(self) -> str | None:
        return getattr(getattr(self._client, "config", None), "model_id", None)

    def complete(self, request: ModelRequest) -> ModelResponse:
        result = self._client.complete(system=request.system, prompt=request.prompt)
        if isinstance(result, str):
            text, input_tokens, output_tokens, model_id = result, 0, 0, None
        else:
            text = result.text
            input_tokens = int(getattr(result, "input_tokens", 0) or 0)
            output_tokens = int(getattr(result, "output_tokens", 0) or 0)
            model_id = getattr(result, "model_id", None) or getattr(
                self._client, "last_model", None
            )
        from .ledger import estimate_cost
        authoritative = authoritative_call_cost(self._client)
        cost_usd = (
            authoritative
            if authoritative is not None
            else estimate_cost(model_id, input_tokens, output_tokens)
        )
        usage = self._track_usage(ModelUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            cost_usd=cost_usd,
        ))
        return ModelResponse(
            text=text,
            model=request.model or model_id or "",
            provider=self.provider_id,
            usage=usage,
            structured=parse_json_text(text) if request.response_format == "json" else None,
        )


class _LegacyLLMModelProvider(BaseModelProvider):
    """Adapt a legacy ``LLMProvider`` (text-only ``complete``) to ``ModelProvider``."""

    def __init__(self, llm: LLMProvider) -> None:
        super().__init__()
        self._llm = llm
        self.provider_id = getattr(llm, "provider_id", None) or type(llm).__name__

    @property
    def offline(self) -> bool:
        return isinstance(self._llm, NullLLMAdapter) or bool(
            getattr(self._llm, "offline", False)
        )

    @property
    def default_model(self) -> str | None:
        return getattr(self._llm, "model_id", None)

    def complete(self, request: ModelRequest) -> ModelResponse:
        from .ledger import estimate_cost
        text = self._llm.complete(request.system, request.prompt)
        raw_usage = getattr(self._llm, "last_usage", None)
        model_id = getattr(self._llm, "last_model", None) or request.model or ""
        input_tokens = int(getattr(raw_usage, "input_tokens", 0) or 0)
        output_tokens = int(getattr(raw_usage, "output_tokens", 0) or 0)
        cost_usd = float(
            getattr(raw_usage, "cost_usd", 0.0)
            or estimate_cost(model_id, input_tokens, output_tokens)
        )
        usage = self._track_usage(ModelUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            cost_usd=cost_usd,
        ))
        return ModelResponse(
            text=text,
            model=model_id,
            provider=self.provider_id,
            usage=usage,
            structured=parse_json_text(text) if request.response_format == "json" else None,
        )


class _ModelProviderLLMAdapter:
    """Adapt a ``ModelProvider`` to the legacy ``LLMProvider`` surface."""

    def __init__(self, model: ModelProvider) -> None:
        self._model = model
        self.offline = bool(getattr(model, "offline", model.provider_id == "null"))
        self.stance_offline = self.offline
        shared_events = getattr(model, "cost_events", None)
        self.cost_events: list[dict] = shared_events if isinstance(shared_events, list) else []

    def complete(self, system: str, prompt: str) -> str:
        if self.offline:
            return "[offline]"
        return self._model.complete(ModelRequest(system=system, prompt=prompt)).text

    def classify_stance(self, claim_a: str, claim_b: str) -> str:
        classify = getattr(self._model, "classify_stance", None)
        if callable(classify) and not self.stance_offline:
            return classify(claim_a, claim_b)
        return "neutral"


def _takes_model_request(fn: Any) -> bool:
    """True when ``complete`` accepts a single ``ModelRequest`` argument."""
    try:
        params = [
            p for p in inspect.signature(fn).parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
    except (TypeError, ValueError):
        return False
    return len(params) == 1 and params[0].name in {"request", "req"}


def as_model_provider(target: Any) -> ModelProvider:
    """Return ``target`` as a ``ModelProvider``, adapting legacy clients when needed.

    ``@runtime_checkable ModelProvider`` only checks for ``provider_id`` and
    ``complete`` attributes, so a legacy ``LLMProvider`` that happens to carry
    ``provider_id`` (with ``complete(system, prompt) -> str``) must be detected
    via ``LLMProvider`` + signature *before* accepting it as a ``ModelProvider``.
    """
    if isinstance(target, (BedrockLLMAdapter, AgentCoreLLMAdapter)):
        return _model_provider_for_llm(target)
    if isinstance(target, ModelProvider) and (
        not isinstance(target, LLMProvider) or _takes_model_request(target.complete)
    ):
        return target
    if isinstance(target, LLMProvider) and not hasattr(target, "config"):
        return _LegacyLLMModelProvider(target)
    return _LegacyClientModelProvider(target)


class SQLiteCacheAdapter:
    """Builtin Cache adapter backed by SQLite."""

    def get(self, key: str) -> dict | None:
        from .ingestion.cache import get_cache_backend, cache_get
        result = cache_get(get_cache_backend(), key)
        if result is None:
            return None
        if hasattr(result, '__iter__'):
            return {"documents": [getattr(d, '__dict__', d) for d in result]}
        return None

    def set(self, key: str, value: dict, ttl: int = 3600) -> None:
        import time as _time
        from .ingestion.cache import get_cache_backend, cache_set
        cache_set(get_cache_backend(), key, value, fetched_at=_time.time(), ttl_seconds=ttl)


_AGENTCORE_MAX_RESPONSE_BYTES = 1_048_576
_AGENTCORE_MAX_RESPONSE_EVENTS = 4_096
_STANCE_LABELS = frozenset({"entailment", "contradiction", "neutral"})


def _read_agentcore_stream(response: Any) -> bytes:
    if response is None:
        return b""
    if hasattr(response, "read"):
        raw = response.read(_AGENTCORE_MAX_RESPONSE_BYTES + 1)
        if not isinstance(raw, bytes):
            raise TypeError("AgentCore response body must be bytes")
        if len(raw) > _AGENTCORE_MAX_RESPONSE_BYTES:
            raise ValueError("AgentCore response body is too large")
        return raw
    body = bytearray()
    for event_count, event in enumerate(response, start=1):
        if event_count > _AGENTCORE_MAX_RESPONSE_EVENTS:
            raise ValueError("AgentCore response has too many events")
        chunk = event.get("chunk", {}).get("bytes", b"")
        if not isinstance(chunk, bytes):
            raise TypeError("AgentCore response chunk must be bytes")
        if chunk:
            if len(body) + len(chunk) > _AGENTCORE_MAX_RESPONSE_BYTES:
                raise ValueError("AgentCore response body is too large")
            body.extend(chunk)
    return bytes(body)


class _AgentCoreTransport:
    """Offline-testable transport for AWS Bedrock AgentCore ``invoke_agent_runtime``.

    Tests inject ``invoker`` or a mock boto3 ``client`` so no real AWS call is made.
    Online construction (``require_arn=True``, default) requires
    ``TRUSTFORGE_AGENTCORE_RUNTIME_ARN`` immediately; offline construction defers
    the ARN check to an actual online ``invoke()`` so offline/cap-hit runs never
    crash on a missing ARN (#1446 PENDING-6).
    """

    def __init__(
        self,
        *,
        runtime_arn: str | None = None,
        agent_name: str = "trustforge-agent",
        invoker: Callable[..., dict[str, Any]] | None = None,
        client: Any | None = None,
        require_arn: bool = True,
    ) -> None:
        arn = runtime_arn if runtime_arn is not None else os.environ.get(
            "TRUSTFORGE_AGENTCORE_RUNTIME_ARN", ""
        )
        self.runtime_arn = arn.strip()
        self.agent_name = agent_name
        self._invoker = invoker
        self._client = client
        if require_arn:
            self._require_runtime_arn()

    def _require_runtime_arn(self) -> None:
        if not self.runtime_arn and self._invoker is None:
            raise RuntimeError(
                "TRUSTFORGE_AGENTCORE requires TRUSTFORGE_AGENTCORE_RUNTIME_ARN "
                "(unsupported configuration without a runtime ARN); use BEDROCK_MODEL_ID"
            )

    def _boto3_client(self) -> Any:
        if self._client is None:
            import boto3
            from botocore.config import Config
            self._client = boto3.client(
                "bedrock-agentcore",
                config=Config(
                    retries={"max_attempts": 2, "mode": "standard"},
                    connect_timeout=10,
                    read_timeout=120,
                ),
            )
        return self._client

    def invoke(
        self,
        *,
        input_text: str,
        session_id: str | None = None,
        runtime_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self._invoker is not None:
            return self._invoker(
                agent_name=self.agent_name,
                input_text=input_text,
                session_id=session_id,
                runtime_payload=runtime_payload,
            )

        try:
            self._require_runtime_arn()
        except RuntimeError as exc:
            return {"run_id": "", "status": "failed", "output": {"error": str(exc)}}

        runtime_session_id = session_id or str(uuid.uuid4())
        if not 33 <= len(runtime_session_id) <= 256:
            return {
                "run_id": "",
                "status": "failed",
                "output": {"error": "AgentCore session ID is invalid"},
            }
        payload_dict = dict(runtime_payload or {})
        payload_dict.setdefault("prompt", input_text)
        payload_dict["agent_name"] = self.agent_name
        try:
            response = self._boto3_client().invoke_agent_runtime(
                agentRuntimeArn=self.runtime_arn,
                runtimeSessionId=runtime_session_id,
                contentType="application/json",
                accept="application/json",
                payload=json.dumps(payload_dict, ensure_ascii=False).encode("utf-8"),
            )
            raw = _read_agentcore_stream(response.get("response"))
            status_code = response.get("statusCode")
            if not isinstance(status_code, int) or not 200 <= status_code < 300:
                raise ValueError("AgentCore response has no successful status code")
            if not raw:
                raise ValueError("AgentCore response body is empty")
            output = json.loads(raw.decode("utf-8"))
            if not isinstance(output, dict) or not output:
                raise ValueError("AgentCore response body is invalid")
            return {
                "run_id": str(response.get("runtimeSessionId", "")),
                "status": "succeeded",
                "output": output,
            }
        except Exception as exc:
            # Never leak ARNs, credentials, or raw response bodies in errors.
            return {
                "run_id": "",
                "status": "failed",
                "output": {"error": f"AgentCore invocation failed: {type(exc).__name__}"},
            }


def _agentcore_output_text(output: dict[str, Any]) -> str:
    for key in ("completion", "text"):
        value = output.get(key)
        if isinstance(value, str):
            return value
    if isinstance(output.get("output"), str):
        return output["output"]
    return json.dumps(output, ensure_ascii=False)


def _finite_nonnegative_float(value: Any) -> float | None:
    """Parse a finite ``>= 0`` float; reject bool/NaN/Inf/overflow/negative/garbage."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int) and abs(value) > 2**53:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) and parsed >= 0 else None


def _nonnegative_int(value: Any) -> int | None:
    parsed = _finite_nonnegative_float(value)
    if parsed is None or not parsed.is_integer():
        return None
    return int(parsed)


def _conservative_agentcore_call_cost_usd(priced_model: str | None) -> float:
    """Single-call conservative upper bound using only platform-layer ledger.

    Mirrors ``budget_guard.request_max_cost_usd()`` semantics (explicit valid
    ``TRUSTFORGE_BEDROCK_REQUEST_MAX_USD`` override wins; otherwise
    ``max(model worst-case single-call estimate, $0.05 floor)``) without
    importing the agent-layer ``budget_guard`` module into ``platform``.
    """
    from .ledger import estimate_cost

    raw = os.environ.get("TRUSTFORGE_BEDROCK_REQUEST_MAX_USD")
    if raw is not None and raw.strip():
        override = _finite_nonnegative_float(raw)
        if override is not None:
            return override
    wc_in = _nonnegative_int(os.environ.get("TRUSTFORGE_WC_NARRATIVE_INPUT_TOKENS")) or 8000
    max_out = _nonnegative_int(os.environ.get("BEDROCK_MAX_TOKENS")) or 1024
    model_est = estimate_cost(priced_model, wc_in, max_out) if priced_model else 0.0
    return round(max(model_est, 0.05), 6)


def _agentcore_usage_and_cost(
    output: dict[str, Any],
    *,
    priced_model: str | None,
    label_model: str | None = None,
) -> tuple[ModelUsage, str]:
    """Validate usage and compute fail-closed cost for a succeeded online call.

    - Pricing always uses the admission-approved ``priced_model`` (never an
      unregistered remote ``output.model``); if ``output.model`` is also in
      ``PRICING``, the higher estimated cost wins.
    - Token counts must be non-negative integers and ``cost_usd`` a finite
      ``>= 0`` number; invalid fields are ignored and fall back to estimation.
    - When both runtime ``cost_usd > 0`` and an estimate exist, take ``max``
      (never sum) so remote under-reporting cannot zero out spend.
    - A succeeded online call with missing/invalid/zero usage and no positive
      ``cost_usd`` is unmetered spend: record the conservative request upper
      bound, never $0 (#1446 PENDING-7).
    """
    from .ledger import PRICING, estimate_cost

    raw_usage = output.get("usage") if isinstance(output.get("usage"), dict) else None
    input_tokens = (
        _nonnegative_int(raw_usage.get("input_tokens", raw_usage.get("inputTokens")))
        if raw_usage is not None else None
    )
    output_tokens = (
        _nonnegative_int(raw_usage.get("output_tokens", raw_usage.get("outputTokens")))
        if raw_usage is not None else None
    )
    runtime_cost = (
        _finite_nonnegative_float(raw_usage.get("cost_usd"))
        if raw_usage is not None else None
    )
    remote_model = output.get("model") if isinstance(output.get("model"), str) else ""
    label = label_model or remote_model or priced_model or "agentcore/runtime"

    has_valid_tokens = (
        input_tokens is not None and output_tokens is not None
        and (input_tokens + output_tokens) > 0
    )
    has_runtime_cost = runtime_cost is not None and runtime_cost > 0
    estimated_cost = 0.0
    if has_valid_tokens:
        if priced_model:
            estimated_cost = estimate_cost(priced_model, input_tokens, output_tokens)
        if remote_model and remote_model != priced_model and remote_model in PRICING:
            estimated_cost = max(
                estimated_cost, estimate_cost(remote_model, input_tokens, output_tokens)
            )

    if not has_valid_tokens and not has_runtime_cost:
        # Succeeded online invocation with missing/corrupt usage: treat as spent
        # but unmeasured and charge the conservative per-request upper bound.
        cost_usd = max(_conservative_agentcore_call_cost_usd(priced_model), estimated_cost)
    else:
        cost_usd = max(runtime_cost or 0.0, estimated_cost)

    # Round to ledger precision BEFORE testing for zero: a positive sub-micro
    # value (e.g. 1e-7) would otherwise round to 0.0 after skipping the
    # conservative upper bound and silently record $0 (#1446 CISO P2).
    cost_usd = round(cost_usd, 6)
    if cost_usd <= 0:
        cost_usd = round(max(_conservative_agentcore_call_cost_usd(priced_model), estimated_cost), 6)

    return (
        ModelUsage(
            input_tokens=input_tokens or 0,
            output_tokens=output_tokens or 0,
            total_tokens=(input_tokens or 0) + (output_tokens or 0),
            cost_usd=cost_usd,
        ),
        label,
    )


def _configured_agentcore_model(model_id: str | None) -> str | None:
    if model_id is not None:
        return model_id.strip() or None
    return os.environ.get("TRUSTFORGE_AGENTCORE_MODEL_ID", "").strip() or None


def _configured_agentcore_stance_model(model_id: str | None, narrative_model: str | None) -> str | None:
    if model_id is not None:
        return model_id.strip() or None
    return os.environ.get("TRUSTFORGE_AGENTCORE_STANCE_MODEL_ID", "").strip() or narrative_model


class AgentCoreLLMAdapter:
    """AgentCore-backed legacy ``LLMProvider`` (complete + fail-safe stance classification)."""

    def __init__(
        self,
        *,
        runtime_arn: str | None = None,
        agent_name: str = "trustforge-agent",
        session_id: str | None = None,
        invoker: Callable[..., dict[str, Any]] | None = None,
        client: Any | None = None,
        transport: _AgentCoreTransport | None = None,
        offline: bool = False,
        stance_offline: bool | None = None,
        model_id: str | None = None,
        stance_model_id: str | None = None,
    ) -> None:
        self._transport = transport or _AgentCoreTransport(
            runtime_arn=runtime_arn,
            agent_name=agent_name,
            invoker=invoker,
            client=client,
            require_arn=not offline,
        )
        self._session_id = session_id
        self.offline = offline
        self.stance_offline = offline if stance_offline is None else stance_offline
        self.model_id = _configured_agentcore_model(model_id)
        self.stance_model_id = _configured_agentcore_stance_model(stance_model_id, self.model_id)
        self.last_usage: ModelUsage | None = None
        self.last_model: str | None = None
        self.cost_events: list[dict] = []
        self.last_stance_failed = False

    @property
    def transport(self) -> _AgentCoreTransport:
        return self._transport

    def complete(self, system: str, prompt: str) -> str:
        if self.offline:
            return ""
        result = self._transport.invoke(
            input_text=prompt,
            session_id=self._session_id,
            runtime_payload={"system": system, "prompt": prompt, "response_format": "text"},
        )
        if result.get("status") != "succeeded":
            raise RuntimeError(str((result.get("output") or {}).get("error", "AgentCore failed")))
        output = result.get("output") or {}
        usage, model = _agentcore_usage_and_cost(output, priced_model=self.model_id)
        self.last_usage = usage
        self.last_model = model or None
        return _agentcore_output_text(output)

    def classify_stance(self, claim_a: str, claim_b: str) -> str:
        """Classify semantic relation; records real usage in ``cost_events``.

        Mirrors ``BedrockClient.classify_stance``: offline/stance_offline or any
        failure fails safe to ``"neutral"`` without raising, while successful
        paid calls accumulate token/cost events for orchestrator harvesting.
        Pricing uses ``TRUSTFORGE_AGENTCORE_STANCE_MODEL_ID`` when configured.
        """
        if self.stance_offline:
            return "neutral"
        try:
            result = self._transport.invoke(
                input_text=(
                    "判斷命題 B 相對命題 A 的語意關係，只輸出 JSON "
                    '{"label": "entailment|contradiction|neutral"}。\n'
                    f"命題 A：{claim_a}\n命題 B：{claim_b}"
                ),
                session_id=self._session_id,
                runtime_payload={
                    "system": "你是嚴格的語意關係分類器，只輸出 JSON。",
                    "response_format": "json",
                },
            )
            if result.get("status") != "succeeded":
                self.last_stance_failed = True
                return "neutral"
            output = result.get("output") or {}
            usage, model = _agentcore_usage_and_cost(
                output, priced_model=self.stance_model_id
            )
            self.last_usage = usage
            self.last_model = model or None
            self.cost_events.append({
                "model": model or "offline",
                "tokens_in": usage.input_tokens,
                "tokens_out": usage.output_tokens,
                "cost_usd": usage.cost_usd,
            })
            structured = output.get("structured")
            if not isinstance(structured, dict):
                structured = parse_json_text(_agentcore_output_text(output))
            label = (structured or {}).get("label")
            return label if label in _STANCE_LABELS else "neutral"
        except Exception:
            # Sticky until orchestrator harvest clears it (#1563 PENDING-3).
            self.last_stance_failed = True
            return "neutral"


class AgentCoreModelProvider(BaseModelProvider):
    """AgentCore-backed ``ModelProvider`` (complete / structured_output / usage)."""

    provider_id = "agentcore"

    def __init__(
        self,
        *,
        runtime_arn: str | None = None,
        agent_name: str = "trustforge-agent",
        session_id: str | None = None,
        invoker: Callable[..., dict[str, Any]] | None = None,
        client: Any | None = None,
        transport: _AgentCoreTransport | None = None,
        offline: bool = False,
        model_id: str | None = None,
    ) -> None:
        super().__init__()
        self._transport = transport or _AgentCoreTransport(
            runtime_arn=runtime_arn,
            agent_name=agent_name,
            invoker=invoker,
            client=client,
            require_arn=not offline,
        )
        self._session_id = session_id
        self.offline = offline
        self._configured_model_id = _configured_agentcore_model(model_id)
        self.default_model = self._configured_model_id or "agentcore/runtime"

    def complete(self, request: ModelRequest) -> ModelResponse:
        if self.offline:
            return ModelResponse(
                text="",
                model="",
                provider=self.provider_id,
                usage=self._track_usage(ModelUsage()),
                structured={} if request.response_format == "json" else None,
            )
        payload: dict[str, Any] = {
            "system": request.system,
            "prompt": request.prompt,
            "response_format": request.response_format,
        }
        if request.model is not None:
            payload["model"] = request.model
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.max_output_tokens is not None:
            payload["max_output_tokens"] = request.max_output_tokens
        try:
            result = self._transport.invoke(
                input_text=request.prompt,
                session_id=self._session_id,
                runtime_payload=payload,
            )
        except TimeoutError as exc:
            raise ModelProviderError(str(exc), category="timeout") from exc
        except PermissionError as exc:
            raise ModelProviderError(str(exc), category="auth_error") from exc
        except ValueError as exc:
            raise ModelProviderError(str(exc), category="bad_request") from exc
        except Exception as exc:
            raise ModelProviderError(str(exc), category="provider_unavailable") from exc
        if result.get("status") != "succeeded":
            raise ModelProviderError(
                str((result.get("output") or {}).get("error", "AgentCore failed")),
                category="provider_unavailable",
            )
        output = result.get("output") or {}
        text = _agentcore_output_text(output)
        structured = output.get("structured")
        if not isinstance(structured, (dict, list)):
            structured = parse_json_text(text) if request.response_format == "json" else None
        usage, response_model = _agentcore_usage_and_cost(
            output,
            priced_model=self._configured_model_id,
            label_model=request.model,
        )
        usage = self._track_usage(usage)
        return ModelResponse(
            text=text,
            model=response_model,
            provider=self.provider_id,
            usage=usage,
            structured=structured,
        )


class AgentCoreRuntime(BaseAgentRuntime):
    """AgentCore-backed ``AgentRuntime`` (session / run / tool / trace)."""

    runtime_id = "agentcore"

    def __init__(
        self,
        *,
        runtime_arn: str | None = None,
        agent_name: str = "trustforge-agent",
        invoker: Callable[..., dict[str, Any]] | None = None,
        client: Any | None = None,
        transport: _AgentCoreTransport | None = None,
        offline: bool = False,
    ) -> None:
        self.offline = offline
        self._transport = transport or _AgentCoreTransport(
            runtime_arn=runtime_arn,
            agent_name=agent_name,
            invoker=invoker,
            client=client,
            require_arn=not offline,
        )
        self._runs: dict[str, RuntimeRun] = {}
        self.traces: list[tuple[str, RuntimeTraceEvent]] = []

    def capabilities(self) -> list[RuntimeCapability]:
        return [
            RuntimeCapability(name="session", version="1"),
            RuntimeCapability(name="tool-run", version="1"),
        ]

    def start_session(self, metadata: dict[str, Any] | None = None) -> RuntimeSession:
        return RuntimeSession(session_id=str(uuid.uuid4()), metadata=dict(metadata or {}))

    def start_run(
        self,
        session: RuntimeSession,
        *,
        input: dict[str, Any],
        tools: list[RuntimeToolCall] | None = None,
    ) -> RuntimeRun:
        if self.offline:
            # Offline runtime must never issue an external AgentCore request
            # (#1446 PENDING-10); fail closed with an explicit offline status.
            run = RuntimeRun(
                run_id=f"offline-{session.session_id}",
                status="failed",
                output={"error": "AgentCore runtime is offline", "offline": True},
            )
            self._runs[run.run_id] = run
            return run
        payload = {
            "input": dict(input),
            "tools": [
                {"name": tool.name, "arguments": dict(tool.arguments), "timeout_sec": tool.timeout_sec}
                for tool in tools or []
            ],
        }
        prompt = str(input.get("prompt") or input.get("task") or "")
        result = self._transport.invoke(
            input_text=prompt,
            session_id=session.session_id,
            runtime_payload=payload,
        )
        status: RunStatus = "succeeded" if result.get("status") == "succeeded" else "failed"
        run = RuntimeRun(
            run_id=str(result.get("run_id") or session.session_id),
            status=status,
            output=dict(result.get("output") or {}),
        )
        self._runs[run.run_id] = run
        return run

    def cancel_run(self, run_id: str) -> bool:
        run = self._runs.get(run_id)
        if run is None:
            return False
        self._runs[run_id] = RuntimeRun(run_id=run_id, status="cancelled", output=run.output)
        return True

    def trace(self, run_id: str, event: RuntimeTraceEvent) -> None:
        self.traces.append((run_id, event))


class NullLLMAdapter:
    """Offline LLM adapter — 回傳固定佔位字串。"""

    def complete(self, system: str, prompt: str) -> str:
        return "[offline]"

    def classify_stance(self, claim_a: str, claim_b: str) -> str:
        return "neutral"


class NullCacheAdapter:
    """Offline Cache adapter — 永遠 miss。"""

    def get(self, key: str) -> dict | None:
        return None

    def set(self, key: str, value: dict, ttl: int = 3600) -> None:
        pass


# ═══════════════════════════════════════════════════════════════════════════════
# Runtime Resolver
# ═══════════════════════════════════════════════════════════════════════════════


def _make_bedrock_client(factory, *, offline: bool, stance_offline: bool | None):
    if factory is None:
        from .bedrock import BedrockClient
        return BedrockClient(offline=offline, stance_offline=stance_offline)
    try:
        params = inspect.signature(factory).parameters.values()
        accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        names = {p.name for p in params}
    except (TypeError, ValueError):
        accepts_kwargs, names = False, set()
    if accepts_kwargs or "offline" in names or "stance_offline" in names:
        return factory(offline=offline, stance_offline=stance_offline)
    return factory()


def _resolve_llm_from_env(
    *,
    bedrock_client_factory=None,
    stance_offline: bool | None = None,
    default_llm: str | None = None,
    agentcore_invoker: Callable[..., dict[str, Any]] | None = None,
) -> tuple[LLMProvider, str]:
    """根據環境變數與預設後端選擇 LLM adapter。"""
    if os.environ.get("TRUSTFORGE_AGENTCORE") == "1":
        return AgentCoreLLMAdapter(
            invoker=agentcore_invoker, offline=False, stance_offline=stance_offline
        ), "agentcore"

    if os.environ.get("BEDROCK_MODEL_ID") or default_llm == "bedrock":
        client = _make_bedrock_client(
            bedrock_client_factory, offline=False, stance_offline=stance_offline
        )
        return BedrockLLMAdapter(client=client), "bedrock"

    return NullLLMAdapter(), "null"


def _resolve_cache_from_env() -> tuple[CacheProvider, str]:
    """根據環境變數選擇 Cache adapter。"""
    if os.environ.get("CACHE_BACKEND", "").lower() == "sqlite":
        return SQLiteCacheAdapter(), "sqlite"

    return NullCacheAdapter(), "null"


def _model_provider_for_llm(llm: LLMProvider) -> ModelProvider:
    if isinstance(llm, BedrockLLMAdapter):
        return BedrockModelProvider(client=llm.client)
    if isinstance(llm, AgentCoreLLMAdapter):
        return AgentCoreModelProvider(
            transport=llm.transport,
            offline=llm.offline,
            model_id=llm.model_id,
        )
    return as_model_provider(llm)


def resolve_providers(
    *,
    llm: LLMProvider | None = None,
    model: ModelProvider | None = None,
    runtime: AgentRuntime | None = None,
    cache: CacheProvider | None = None,
    source: SourceProvider | None = None,
    observability: ObservabilityProvider | None = None,
    budget: BudgetProvider | None = None,
    offline: bool = False,
    stance_offline: bool | None = None,
    default_llm: str | None = None,
    bedrock_client_factory=None,
    agentcore_invoker: Callable[..., dict[str, Any]] | None = None,
) -> ProviderSet:
    """Resolve model, agent runtime, and supporting providers for a pipeline run.

    Explicit instances take precedence; otherwise providers resolve from runtime
    environment (``TRUSTFORGE_AGENTCORE=1`` → AgentCore; ``BEDROCK_MODEL_ID`` or
    ``default_llm="bedrock"`` → Bedrock; ``offline=True`` → offline adapters).
    The resolved ``llm``, ``model``, and ``runtime`` share the same underlying
    client/transport so provider identity is consistent across all consumers.
    """
    resolutions: list[ProviderResolution] = []
    has_explicit_llm_or_model = llm is not None or model is not None

    # --- LLM (legacy bridge until Phase 3 domain decoupling) ---
    if llm is not None:
        resolved_llm = llm
        llm_configured = llm_resolved = "explicit"
        llm_fallback = ""
    elif model is not None:
        # Explicit ModelProvider without explicit llm: derive a consistent llm
        # bridge instead of leaving llm as an unrelated NullLLMAdapter.
        resolved_llm = _ModelProviderLLMAdapter(model)
        llm_configured = llm_resolved = "explicit"
        llm_fallback = ""
    elif offline:
        llm_fallback = "offline=True"
        if os.environ.get("TRUSTFORGE_AGENTCORE") == "1":
            resolved_llm = AgentCoreLLMAdapter(
                offline=True,
                stance_offline=stance_offline,
                invoker=agentcore_invoker,
            )
            llm_configured, llm_resolved = "offline", "agentcore"
        elif default_llm == "bedrock":
            resolved_llm = BedrockLLMAdapter(
                client=_make_bedrock_client(
                    bedrock_client_factory, offline=True, stance_offline=stance_offline
                )
            )
            llm_configured, llm_resolved = "offline", "bedrock"
        else:
            resolved_llm = NullLLMAdapter()
            llm_configured, llm_resolved = "offline", "null"
    else:
        resolved_llm, llm_resolved = _resolve_llm_from_env(
            bedrock_client_factory=bedrock_client_factory,
            stance_offline=stance_offline,
            default_llm=default_llm,
            agentcore_invoker=agentcore_invoker,
        )
        llm_configured = llm_resolved
        llm_fallback = ""
    resolutions.append(ProviderResolution(
        key="llm", configured=llm_configured, resolved=llm_resolved,
        invoked=False, fallback_reason=llm_fallback,
    ))

    # --- ModelProvider (complete / structured_output / usage) ---
    if model is not None:
        resolved_model = model
        model_configured = model_resolved = "explicit"
        model_fallback = ""
    else:
        resolved_model = _model_provider_for_llm(resolved_llm)
        model_configured = llm_configured
        model_resolved = (
            "bedrock" if isinstance(resolved_llm, BedrockLLMAdapter)
            else "agentcore" if isinstance(resolved_llm, AgentCoreLLMAdapter)
            else "null" if isinstance(resolved_llm, NullLLMAdapter)
            else "explicit"
        )
        model_fallback = llm_fallback
    resolutions.append(ProviderResolution(
        key="model", configured=model_configured, resolved=model_resolved,
        invoked=False, fallback_reason=model_fallback,
    ))

    # --- AgentRuntime (session / run / tool / trace) ---
    if runtime is not None:
        resolved_runtime = runtime
        resolutions.append(ProviderResolution(
            key="runtime", configured="explicit", resolved="explicit", invoked=False,
        ))
    elif has_explicit_llm_or_model:
        # Explicit llm/model must not be silently paired with an env-selected
        # online AgentCoreRuntime (e.g. explicit NullLLMAdapter + AGENTCORE=1).
        if isinstance(resolved_llm, AgentCoreLLMAdapter):
            resolved_runtime = AgentCoreRuntime(
                transport=resolved_llm.transport, offline=resolved_llm.offline
            )
            runtime_resolved = "agentcore"
        elif isinstance(resolved_model, AgentCoreModelProvider):
            resolved_runtime = AgentCoreRuntime(
                transport=resolved_model._transport, offline=resolved_model.offline
            )
            runtime_resolved = "agentcore"
        else:
            resolved_runtime = NullAgentRuntime()
            runtime_resolved = "null"
        resolutions.append(ProviderResolution(
            key="runtime", configured="explicit", resolved=runtime_resolved,
            invoked=False,
            fallback_reason="" if runtime_resolved == "agentcore"
            else "explicit provider does not select AgentCore runtime",
        ))
    elif isinstance(resolved_llm, AgentCoreLLMAdapter):
        resolved_runtime = AgentCoreRuntime(
            transport=resolved_llm.transport, offline=offline or resolved_llm.offline
        )
        resolutions.append(ProviderResolution(
            key="runtime",
            configured="offline" if offline else "agentcore",
            resolved="agentcore",
            invoked=False,
            fallback_reason="offline=True" if offline else "",
        ))
    elif offline:
        resolved_runtime = NullAgentRuntime()
        resolutions.append(ProviderResolution(
            key="runtime", configured="offline", resolved="null",
            invoked=False, fallback_reason="offline=True",
        ))
    else:
        resolved_runtime = NullAgentRuntime()
        resolutions.append(ProviderResolution(
            key="runtime", configured="builtin", resolved="null",
            invoked=False, fallback_reason="no agent runtime configured",
        ))

    # --- Cache ---
    if cache is not None:
        resolved_cache = cache
        resolutions.append(ProviderResolution(
            key="cache", configured="explicit", resolved="explicit", invoked=False,
        ))
    elif offline:
        resolved_cache = NullCacheAdapter()
        resolutions.append(ProviderResolution(
            key="cache", configured="offline", resolved="null",
            invoked=False, fallback_reason="offline=True",
        ))
    else:
        resolved_cache, cache_name = _resolve_cache_from_env()
        resolutions.append(ProviderResolution(
            key="cache", configured=cache_name, resolved=cache_name, invoked=False,
        ))

    # --- Source / Observability / Budget ---
    def _resolve_generic(key: str, explicit: object | None, fallback_factory: type) -> tuple[object, ProviderResolution]:
        if explicit is not None:
            return explicit, ProviderResolution(key=key, configured="explicit", resolved="explicit", invoked=False)
        instance = fallback_factory()
        return instance, ProviderResolution(key=key, configured="builtin", resolved="builtin", invoked=False, fallback_reason="no explicit provider given")

    resolved_source, r = _resolve_generic("source", source, FakeSourceProvider)
    resolutions.append(r)
    resolved_obs, r = _resolve_generic("observability", observability, FakeObservabilityProvider)
    resolutions.append(r)
    resolved_budget, r = _resolve_generic("budget", budget, FakeBudgetProvider)
    resolutions.append(r)

    return ProviderSet(
        llm=resolved_llm,  # type: ignore[arg-type]
        cache=resolved_cache,  # type: ignore[arg-type]
        source=resolved_source,  # type: ignore[arg-type]
        observability=resolved_obs,  # type: ignore[arg-type]
        budget=resolved_budget,  # type: ignore[arg-type]
        resolutions=resolutions,
        model=resolved_model,
        runtime=resolved_runtime,
    )
