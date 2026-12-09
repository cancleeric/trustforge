"""通用預算保留／會計介面（無 domain type）。"""
from __future__ import annotations
from typing import Protocol, runtime_checkable


@runtime_checkable
class BudgetGuard(Protocol):
    """預算保留與結算（金額以最小單位整數表示，無幣別 domain 假設）。"""

    def reserve(self, amount_micros: int) -> str: ...  # 回傳 reservation_id
    def settle(self, reservation_id: str, actual_micros: int) -> None: ...
