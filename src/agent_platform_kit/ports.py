"""agent-platform-kit 通用 ports（runtime-checkable Protocols）。

全部為**無 domain type** 的通用介面：不涉及幣種、證據／報告結構、信任權重等
TrustForge 特定概念。消費者（trustforge-app）注入具體實作。
"""
from __future__ import annotations

from typing import Any, Mapping, Protocol, runtime_checkable


@runtime_checkable
class LLMProvider(Protocol):
    """通用 LLM 呼叫介面（不涉及特定廠商或 domain prompt）。"""

    def complete(self, prompt: str, *, max_tokens: int | None = None,
                 model: str | None = None) -> str:
        """回傳文字補全。實作自負認證／配額／timeout。"""
        ...


@runtime_checkable
class AgentRuntime(Protocol):
    """通用 agent 執行環境（沙箱／工具編排的最小介面）。"""

    def invoke(self, capability: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        """以 capability 名稱呼叫一項受控能力，回傳結構化結果。"""
        ...


@runtime_checkable
class CacheStore(Protocol):
    """通用鍵值快取（opaque key/value，無 domain schema）。"""

    def get(self, key: str) -> bytes | None: ...
    def set(self, key: str, value: bytes, *, ttl_seconds: float | None = None) -> None: ...


@runtime_checkable
class SourceConnector(Protocol):
    """通用資料來源連接器（回傳未結構化的原始記錄，由消費者解讀）。"""

    def fetch(self, query: str) -> list[Mapping[str, Any]]: ...


@runtime_checkable
class ObservabilitySink(Protocol):
    """通用觀測匯（事件／指標），無 domain 語意。"""

    def emit(self, event: str, fields: Mapping[str, Any]) -> None: ...
