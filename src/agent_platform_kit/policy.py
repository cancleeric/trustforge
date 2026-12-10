"""通用政策編譯／解析介面（無 domain type，family schema 由 app 注入）。"""
from __future__ import annotations

import dataclasses
from typing import Any, Callable, Mapping, Protocol, runtime_checkable


@runtime_checkable
class PolicyResolver(Protocol):
    """解析某 family 的生效政策（回傳 opaque mapping，由消費者詮釋）。"""

    def resolve(self, family: str) -> Mapping[str, Any]: ...


def compile_typed_policy(
    artifact: Mapping[str, Any],
    *,
    schemas: Mapping[str, type],
    guard: Callable[[Mapping[str, Any]], None] | None = None,
) -> Any:
    """Compile a raw artifact mapping into a frozen dataclass from ``schemas``.

    Unknown policy keys are ignored for forward compatibility; known keys are
    type-checked against the injected dataclass schema.  ``guard`` (when given)
    runs first and fails closed by raising.
    """
    if guard is not None:
        guard(artifact)

    family = artifact.get("family")
    if family not in schemas:
        raise ValueError(
            f"unsupported policy family: {family!r}; "
            f"allowed: {sorted(schemas)}"
        )

    schema_cls = schemas[family]
    policy_data = artifact.get("policy", {})

    if type(policy_data) is not dict:
        raise ValueError(
            f"'policy' field must be a dict for family '{family}', "
            f"got {type(policy_data).__name__}"
        )

    fields_by_name = {f.name: f for f in dataclasses.fields(schema_cls)}
    filtered: dict[str, Any] = {}
    for key, value in policy_data.items():
        field_info = fields_by_name.get(key)
        if field_info is None:
            continue
        filtered[key] = _coerce_policy_field(key, value, field_info, str(family))

    return schema_cls(**filtered)


def _coerce_policy_field(
    key: str, value: Any, field_info: dataclasses.Field, family: str
) -> Any:
    expected_type = field_info.type
    if type(expected_type) is str:
        type_map = {"int": int, "float": float, "bool": bool, "str": str}
        if expected_type in type_map:
            expected_type = type_map[expected_type]
        elif expected_type.startswith("list"):
            expected_type = list
        else:
            return value
    elif hasattr(expected_type, "__origin__"):
        expected_type = expected_type.__origin__

    if expected_type is float and type(value) in (int, float):
        return float(value)
    if expected_type is int and type(value) is int:
        return value
    if expected_type is bool and type(value) is bool:
        return value
    if expected_type is str and type(value) is str:
        return value
    if expected_type is list and type(value) is list:
        return value

    if not issubclass(type(value), expected_type):
        raise ValueError(
            f"policy field '{key}' for family '{family}' expects "
            f"{expected_type.__name__}, got {type(value).__name__}: {value!r}"
        )
    return value


class CatalogPolicyResolver:
    """Generic ``PolicyResolver`` projecting mappings via injected family loaders."""

    def __init__(
        self,
        families: frozenset[str],
        loader: Callable[[str], Mapping[str, Any]],
    ) -> None:
        self._families = families
        self._loader = loader

    def resolve(self, family: str) -> Mapping[str, Any]:
        if family not in self._families:
            raise ValueError(f"unsupported policy family: {family!r}")
        return self._loader(family)
