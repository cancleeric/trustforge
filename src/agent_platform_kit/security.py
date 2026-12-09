"""通用安全／授權／冪等閘門介面（無 domain type）。"""
from __future__ import annotations
from typing import Mapping, Any, Protocol, runtime_checkable


@runtime_checkable
class AuthorizationGate(Protocol):
    """授權閘門：判斷某 principal 是否可執行某 action。"""

    def authorize(self, principal: str, action: str, scope: Mapping[str, Any]) -> bool: ...


@runtime_checkable
class IdempotencyStore(Protocol):
    """冪等鍵存取（generic key/result）。"""

    def get(self, key: str) -> bytes | None: ...
    def put_if_absent(self, key: str, value: bytes) -> bool: ...
