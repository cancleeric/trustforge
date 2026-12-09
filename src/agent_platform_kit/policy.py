"""通用政策解析介面（無 domain type）。"""
from __future__ import annotations
from typing import Any, Mapping, Protocol, runtime_checkable


@runtime_checkable
class PolicyResolver(Protocol):
    """解析某 family 的生效政策（回傳 opaque mapping，由消費者詮釋）。"""

    def resolve(self, family: str) -> Mapping[str, Any]: ...
