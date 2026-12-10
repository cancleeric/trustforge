"""agent-platform-kit — 通用 agent 運維／治理／provider 整合介面。

Phase 1（#1445）：定義**無 domain type** 的通用介面（Protocols）。
Phase 2（#1446）：分離 `ModelProvider`（complete / structured_output / usage）與
`AgentRuntime`（run / session / tool / trace），供 composition root 透過
`resolve_providers()` 組裝注入。

邊界鐵則（由 tests/test_import_boundaries.py 強制）：
- 本套件**不得** import `trustforge_core` 或 `trustforge`（app）。
- 本套件**不得**含任何 domain type。
- `trustforge-core` 與本套件互不依賴；`trustforge-app` 是唯一同時知道兩者的層。
"""
from __future__ import annotations

from .ports import (
    AgentRuntime,
    BaseAgentRuntime,
    BaseModelProvider,
    CacheStore,
    LLMProvider,
    ModelErrorCategory,
    ModelProvider,
    ModelProviderError,
    ModelRequest,
    ModelResponse,
    ModelUsage,
    NullAgentRuntime,
    ObservabilitySink,
    ProviderResolution,
    RunStatus,
    RuntimeCapability,
    RuntimeRun,
    RuntimeSession,
    RuntimeToolCall,
    RuntimeTraceEvent,
    SourceConnector,
    TraceLevel,
    parse_json_text,
    validate_json_shape,
)

__all__ = [
    "AgentRuntime",
    "BaseAgentRuntime",
    "BaseModelProvider",
    "CacheStore",
    "LLMProvider",
    "ModelErrorCategory",
    "ModelProvider",
    "ModelProviderError",
    "ModelRequest",
    "ModelResponse",
    "ModelUsage",
    "NullAgentRuntime",
    "ObservabilitySink",
    "ProviderResolution",
    "RunStatus",
    "RuntimeCapability",
    "RuntimeRun",
    "RuntimeSession",
    "RuntimeToolCall",
    "RuntimeTraceEvent",
    "SourceConnector",
    "TraceLevel",
    "parse_json_text",
    "validate_json_shape",
]
