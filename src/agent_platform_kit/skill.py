"""通用 skill 註冊與 family catalog 介面（無 domain type，無固定 families）。"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, Protocol, runtime_checkable

from .policy import coerce_policy_field


@dataclass(frozen=True)
class SkillFamilySpec:
    """Application-supplied descriptor for one skill family.

    ``validator`` receives the raw artifact mapping and raises ``ValueError``
    (or a domain-specific error) when the artifact is invalid.  When ``schema``
    is a dataclass type, ``artifact['policy']`` fields are type-checked against
    it; an object exposing ``validate(artifact)`` is also accepted.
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
        if spec.schema is not None:
            _validate_against_schema(spec, artifact)


def _validate_against_schema(spec: SkillFamilySpec, artifact: Mapping[str, Any]) -> None:
    schema = spec.schema
    assert schema is not None
    if dataclasses.is_dataclass(schema):
        policy_data = artifact.get("policy", {})
        if not isinstance(policy_data, Mapping):
            raise ValueError(
                f"'policy' field must be a dict for family '{spec.name}', "
                f"got {type(policy_data).__name__}"
            )
        fields_by_name = {f.name: f for f in dataclasses.fields(schema)}
        for key, value in policy_data.items():
            field_info = fields_by_name.get(key)
            if field_info is not None:
                coerce_policy_field(key, value, field_info, spec.name)
        return
    validate = getattr(schema, "validate", None)
    if callable(validate):
        validate(artifact)
        return
    raise ValueError(f"unsupported skill schema for family '{spec.name}'")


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
