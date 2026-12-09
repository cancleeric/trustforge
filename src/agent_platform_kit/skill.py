"""通用 skill 註冊介面（無 domain type）。"""
from __future__ import annotations
from typing import Protocol, runtime_checkable


@runtime_checkable
class SkillRegistry(Protocol):
    """查詢 skill 是否存在／是否需核准（generic，不含具體 skill 定義）。"""

    def is_known(self, skill_id: str) -> bool: ...
    def requires_approval(self, skill_id: str) -> bool: ...
