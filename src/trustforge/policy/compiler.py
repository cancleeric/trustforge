"""Compile raw skill artifact dicts into frozen TypedPolicy dataclasses.

The generic compilation mechanism lives in ``agent_platform_kit.policy``;
TrustForge injects its own ``FAMILY_SCHEMA`` catalog and fail-closed guards
(#1447).

compile_policy() is the public entry point:
    raw artifact dict → TypedPolicy (frozen dataclass)
"""
from __future__ import annotations

import dataclasses
from typing import Any

from agent_platform_kit.policy import compile_typed_policy

from .guards import SecurityError, check_artifact
from .schema import FAMILY_SCHEMA

__all__ = ["SecurityError", "compile_policy"]


def compile_policy(artifact: dict[str, Any]) -> Any:
    """Compile a raw artifact dict into a frozen TypedPolicy instance.

    Args:
        artifact: Raw dict from a skill artifact file.  Must contain at minimum
                  a "family" key matching one of FAMILY_SCHEMA, and optionally
                  a "policy" sub-dict with typed field overrides.

    Returns:
        A frozen dataclass instance corresponding to the family's schema.

    Raises:
        SecurityError: If guards reject the artifact (forbidden family, injection, etc.)
        ValueError: If the family is unknown or field types are invalid.
    """
    return compile_typed_policy(artifact, schemas=FAMILY_SCHEMA, guard=check_artifact)


def _coerce_field(
    key: str, value: Any, field_info: dataclasses.Field, family: str
) -> Any:
    """Backward-compatible wrapper around the kit's schema field coercion."""
    from agent_platform_kit.policy import _coerce_policy_field

    return _coerce_policy_field(key, value, field_info, family)
