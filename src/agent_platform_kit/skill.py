"""通用 skill 註冊與 family catalog 介面（無 domain type，無固定 families）。"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, Protocol, runtime_checkable


@dataclass(frozen=True)
class SkillFamilySpec:
    """Application-supplied descriptor for one skill family.

    ``validator`` receives the raw artifact mapping and raises ``ValueError``
    (or a domain-specific error) when the artifact is invalid.
    """

    name: str
    schema: type | None = None
    validator: Callable[[Mapping[str, Any]], None] | None = None
    requires_approval: bool = True


class SkillCatalog:
    """Immutable family catalog injected by the consuming application."""

    def __init__(self, families: Iterable[SkillFamilySpec] = ()) -> None:
        specs: dict[str, SkillFamilySpec] = {}
        for spec in families:
            if not spec.name or spec.name in specs:
                raise ValueError(f"duplicate or empty skill family: {spec.name!r}")
            specs[spec.name] = spec
        self._specs: Mapping[str, SkillFamilySpec] = MappingProxyType(specs)

    def families(self) -> frozenset[str]:
        return frozenset(self._specs)

    def has_family(self, family: str) -> bool:
        return family in self._specs

    def spec(self, family: str) -> SkillFamilySpec:
        try:
            return self._specs[family]
        except KeyError as exc:
            raise ValueError(f"unsupported skill family: {family!r}") from exc

    def validate_artifact(self, artifact: Mapping[str, Any]) -> None:
        spec = self.spec(artifact.get("family"))  # type: ignore[arg-type]
        if spec.validator is not None:
            spec.validator(artifact)


@runtime_checkable
class SkillRegistry(Protocol):
    """查詢 skill 是否存在／是否需核准（generic，不含具體 skill 定義）。"""

    def is_known(self, skill_id: str) -> bool: ...
    def requires_approval(self, skill_id: str) -> bool: ...


class CatalogSkillRegistry:
    """Generic in-memory ``SkillRegistry`` backed by an injected ``SkillCatalog``."""

    def __init__(
        self,
        catalog: SkillCatalog,
        skill_families: Mapping[str, str] | None = None,
    ) -> None:
        self._catalog = catalog
        self._skill_families = dict(skill_families or {})

    def is_known(self, skill_id: str) -> bool:
        family = self._skill_families.get(skill_id)
        return family is not None and self._catalog.has_family(family)

    def requires_approval(self, skill_id: str) -> bool:
        if not self.is_known(skill_id):
            return True
        return self._catalog.spec(self._skill_families[skill_id]).requires_approval
