"""agent-platform-kit — 通用 agent 運維／治理／provider 整合介面骨架。

Phase 1（#1445）：定義**無 domain type** 的通用介面（Protocols）。本套件是
可複用的 agent 平台核心，供 trustforge-app（composition root）組裝，未來也供
Gyre 等其他消費者使用。

邊界鐵則（由 tests/test_import_boundaries.py 強制）：
- 本套件**不得** import `trustforge_core` 或 `trustforge`（app）。
- 本套件**不得**含任何 domain type（幣種、證據／報告 schema、信任權重、
  agent workflow 節點、金融方向規則、部署授權）。
- `trustforge-core` 與本套件互不依賴；`trustforge-app` 是唯一同時知道兩者的層。
"""
from __future__ import annotations

from .ports import (
    LLMProvider,
    AgentRuntime,
    CacheStore,
    SourceConnector,
    ObservabilitySink,
)

__all__ = [
    "LLMProvider",
    "AgentRuntime",
    "CacheStore",
    "SourceConnector",
    "ObservabilitySink",
]
