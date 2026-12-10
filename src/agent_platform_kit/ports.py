"""agent-platform-kit 通用 ports（runtime-checkable Protocols）。

全部為**無 domain type** 的通用介面，消費者（app composition root）
注入具體實作。

Phase 2（#1446）將模型呼叫與 agent 執行環境拆成兩個獨立邊界：
- `ModelProvider`：單輪文字／結構化補全（`complete` / `structured_output` / `usage`）。
  大多數 LLM 工作只需要這個最小介面，不背負 session／tool 生命週期。
- `AgentRuntime`：agent 執行環境（`start_session` / `start_run`（含 tool calls）/
  `cancel_run` / `trace`，另提供 `open_session` / `run` / `invoke_tool` / `emit_trace`
  便利方法）。

Phase 3（#1447）：`SourceConnector` 改用通用 `SourceRequest` / `SourceResult`
envelope；產品專屬查詢參數與文件 schema 由 app 層 adapter 轉譯。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Mapping, Protocol, runtime_checkable


# ═══════════════════════════════════════════════════════════════════════════════
# Port: Model Provider（complete / structured_output / usage）
# ═══════════════════════════════════════════════════════════════════════════════

@runtime_checkable
class LLMProvider(Protocol):
    """Phase 1 compatibility protocol for plain text completion.

    Retained as a non-breaking alias for Phase 1 consumers; new code should
    depend on ``ModelProvider`` (which also carries usage and structured output).
    """

    def complete(self, prompt: str, *, max_tokens: int | None = None,
                 model: str | None = None) -> str:
        """Return a text completion; implementations own auth, quota, and timeout."""
        ...

ModelErrorCategory = Literal[
    "provider_unavailable",
    "rate_limited",
    "timeout",
    "bad_request",
    "auth_error",
    "safety_blocked",
    "unknown",
]


@dataclass(frozen=True)
class ModelRequest:
    """Provider-neutral model request."""

    system: str
    prompt: str
    response_format: Literal["text", "json"] = "text"
    model: str | None = None
    temperature: float | None = None
    max_output_tokens: int | None = None


@dataclass(frozen=True)
class ModelUsage:
    """Token/cost usage sufficient for budget ledger accounting."""

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0


@dataclass(frozen=True)
class ModelResponse:
    """Provider-neutral completion response."""

    text: str
    model: str
    provider: str
    usage: ModelUsage = field(default_factory=ModelUsage)
    structured: dict[str, Any] | list[Any] | None = None


class ModelProviderError(RuntimeError):
    """Classified model-provider failure."""

    def __init__(self, message: str, *, category: ModelErrorCategory = "unknown"):
        super().__init__(message)
        self.category = category


@runtime_checkable
class ModelProvider(Protocol):
    """Minimal provider-neutral model completion contract."""

    provider_id: str

    def complete(self, request: ModelRequest) -> ModelResponse:
        """Run one text or structured-output completion."""
        ...


def parse_json_text(text: str) -> dict[str, Any] | list[Any] | None:
    """Best-effort JSON extraction from raw or fenced model text."""
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        if type(parsed) in (dict, list):
            return parsed
    except (json.JSONDecodeError, ValueError):
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        start = raw.find(opener)
        end = raw.rfind(closer) + 1
        if start != -1 and end > start:
            try:
                parsed = json.loads(raw[start:end])
                if type(parsed) in (dict, list):
                    return parsed
            except (json.JSONDecodeError, ValueError):
                continue
    return None


def validate_json_shape(value: Any, schema: Mapping[str, Any]) -> None:
    """Minimal stdlib structural check (``type`` and ``required`` keys).

    Raises ``ModelProviderError(category="bad_request")`` when the structured
    payload violates the requested schema. Full JSON Schema validation belongs
    to the consuming application's boundary.
    """
    expected = schema.get("type")
    if expected == "object" and type(value) is not dict:
        raise ModelProviderError("structured output is not an object", category="bad_request")
    if expected == "array" and type(value) is not list:
        raise ModelProviderError("structured output is not an array", category="bad_request")
    if type(value) is dict:
        missing = [key for key in schema.get("required", []) if key not in value]
        if missing:
            raise ModelProviderError(
                f"structured output missing required keys: {missing}",
                category="bad_request",
            )


class BaseModelProvider:
    """Convenience base adding ``structured_output()`` and ``usage()`` atop ``complete()``."""

    provider_id: str = "unknown"
    offline: bool = False
    default_model: str | None = None

    def __init__(self) -> None:
        self._last_usage = ModelUsage()
        self._total_usage = ModelUsage()

    def _track_usage(self, usage: ModelUsage) -> ModelUsage:
        self._last_usage = usage
        self._total_usage = ModelUsage(
            input_tokens=self._total_usage.input_tokens + usage.input_tokens,
            output_tokens=self._total_usage.output_tokens + usage.output_tokens,
            total_tokens=self._total_usage.total_tokens + usage.total_tokens,
            cost_usd=round(self._total_usage.cost_usd + usage.cost_usd, 6),
        )
        return usage

    def usage(self, *, cumulative: bool = False) -> ModelUsage:
        """Return the most recent call's usage, or cumulative usage when requested."""
        return self._total_usage if cumulative else self._last_usage

    def structured_output(
        self,
        request: ModelRequest,
        schema: Mapping[str, Any] | None = None,
    ) -> ModelResponse:
        """Request JSON output, parse text fallback, and optionally check ``schema``."""
        response = self.complete(replace(request, response_format="json"))
        structured = response.structured
        if structured is None:
            structured = parse_json_text(response.text)
            if structured is not None:
                response = replace(response, structured=structured)
        if structured is None:
            raise ModelProviderError("model did not return structured output", category="bad_request")
        if schema is not None:
            validate_json_shape(structured, schema)
        return response


# ═══════════════════════════════════════════════════════════════════════════════
# Port: Agent Runtime（run / session / tool / trace）
# ═══════════════════════════════════════════════════════════════════════════════

RunStatus = Literal["queued", "running", "succeeded", "failed", "cancelled"]
TraceLevel = Literal["debug", "info", "warning", "error"]


@dataclass(frozen=True)
class RuntimeCapability:
    """Provider-neutral runtime capability declaration."""

    name: str
    version: str = ""
    limits: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RuntimeSession:
    """Opaque agent runtime session handle."""

    session_id: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RuntimeToolCall:
    """Tool invocation request for an agent runtime."""

    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    timeout_sec: float | None = None


@dataclass(frozen=True)
class RuntimeTraceEvent:
    """Structured runtime trace event."""

    event: str
    level: TraceLevel = "info"
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RuntimeRun:
    """Opaque run handle and status."""

    run_id: str
    status: RunStatus
    output: dict[str, Any] | None = None


@runtime_checkable
class AgentRuntime(Protocol):
    """Minimal provider-neutral agent runtime contract (session/run/tool/trace)."""

    runtime_id: str

    def capabilities(self) -> list[RuntimeCapability]:
        """Return runtime capabilities without starting a run."""
        ...

    def start_session(self, metadata: dict[str, Any] | None = None) -> RuntimeSession:
        """Create or attach to an agent session."""
        ...

    def start_run(
        self,
        session: RuntimeSession,
        *,
        input: dict[str, Any],
        tools: list[RuntimeToolCall] | None = None,
    ) -> RuntimeRun:
        """Start an agent run."""
        ...

    def cancel_run(self, run_id: str) -> bool:
        """Cancel a running agent run."""
        ...

    def trace(self, run_id: str, event: RuntimeTraceEvent) -> None:
        """Record a runtime trace event."""
        ...


class BaseAgentRuntime:
    """Convenience aliases matching open_session/run/invoke_tool/emit_trace vocabulary."""

    runtime_id: str = "unknown"

    def open_session(self, metadata: dict[str, Any] | None = None) -> RuntimeSession:
        return self.start_session(metadata)

    def run(
        self,
        session: RuntimeSession,
        *,
        input: dict[str, Any],
        tools: list[RuntimeToolCall] | None = None,
    ) -> RuntimeRun:
        return self.start_run(session, input=input, tools=tools)

    def invoke_tool(self, session: RuntimeSession, tool: RuntimeToolCall) -> RuntimeRun:
        return self.start_run(session, input={}, tools=[tool])

    def emit_trace(self, run_id: str, event: RuntimeTraceEvent) -> None:
        self.trace(run_id, event)


class NullAgentRuntime(BaseAgentRuntime):
    """Offline no-op agent runtime that never contacts an external service."""

    runtime_id = "null"
    offline = True

    def __init__(self) -> None:
        self.sessions: list[RuntimeSession] = []
        self.runs: dict[str, RuntimeRun] = {}
        self.traces: list[tuple[str, RuntimeTraceEvent]] = []

    def capabilities(self) -> list[RuntimeCapability]:
        return [RuntimeCapability(name="offline-noop", version="1")]

    def start_session(self, metadata: dict[str, Any] | None = None) -> RuntimeSession:
        session = RuntimeSession(
            session_id=f"offline-session-{len(self.sessions) + 1}",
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
            run_id=f"offline-run-{len(self.runs) + 1}",
            status="succeeded",
            output={"session_id": session.session_id, "offline": True},
        )
        self.runs[run.run_id] = run
        return run

    def cancel_run(self, run_id: str) -> bool:
        if run_id not in self.runs:
            return False
        self.runs[run_id] = RuntimeRun(run_id=run_id, status="cancelled")
        return True

    def trace(self, run_id: str, event: RuntimeTraceEvent) -> None:
        self.traces.append((run_id, event))


# ═══════════════════════════════════════════════════════════════════════════════
# Provider resolution record
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class ProviderResolution:
    """Record of one provider resolution for execution-log auditability."""

    key: str
    configured: str = "builtin"
    resolved: str = "builtin"
    invoked: bool = False
    revision: str = ""
    fallback_reason: str = ""


# ═══════════════════════════════════════════════════════════════════════════════
# Storage / connector / observability ports
# ═══════════════════════════════════════════════════════════════════════════════

@runtime_checkable
class CacheStore(Protocol):
    """Generic key-value cache (opaque key/value, no domain schema)."""

    def get(self, key: str) -> bytes | None: ...
    def set(self, key: str, value: bytes, *, ttl_seconds: float | None = None) -> None: ...


@dataclass(frozen=True)
class SourceRequest:
    """Generic source fetch request envelope.

    Product-specific selectors (e.g. asset/topic/tenant identifiers) travel in
    ``parameters`` as opaque values owned by the consuming application.
    """

    query: str
    parameters: Mapping[str, Any] = field(default_factory=dict)
    limit: int | None = None


@dataclass(frozen=True)
class SourceResult:
    """Generic source fetch result envelope with opaque raw records."""

    records: list[Mapping[str, Any]] = field(default_factory=list)
    source_id: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class SourceConnector(Protocol):
    """Generic data-source connector using a request/result envelope."""

    def fetch(self, request: SourceRequest) -> SourceResult: ...


@runtime_checkable
class ObservabilitySink(Protocol):
    """Generic observability sink (events/metrics) without domain semantics."""

    def emit(self, event: str, fields: Mapping[str, Any]) -> None: ...
