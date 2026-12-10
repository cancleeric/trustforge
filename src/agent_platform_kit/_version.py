"""agent-platform-kit contract versioning and compatibility window (Phase 6 / #1444).

The kit version is independent of any consuming application's release version
and follows Semantic Versioning (SemVer ``MAJOR.MINOR.PATCH``):

- **MAJOR**: breaking contract change (removed/renamed export, narrowed method
  or function signature, removed dataclass field, changed constant, or newly
  required field/parameter). Requires a new contract-surface fixture
  (``kit_contract_surface_v{MAJOR}.json``).
- **MINOR**: backward-compatible additive change within the same contract major
  (new export, optional field/parameter with a default, or new Protocol).
- **PATCH**: bug fix or internal change with no public contract surface delta.

Compatibility window: within the same major (``>= 1``), a consumer requiring
``required`` is compatible with ``actual`` when ``actual >= required`` and at
most ``COMPATIBILITY_WINDOW_MINORS`` minor releases separate them (current
minor ``N`` plus ``N-1``). During ``0.x`` (pre-1.0 development) only the exact
same version is compatible.
"""
from __future__ import annotations

import re

VERSION = "1.0.0"
__version__ = VERSION

# Contract major locks the public API surface fixture (v1).
CONTRACT_MAJOR = 1

# Supported minor window: current minor N plus N-1 prior minor releases.
COMPATIBILITY_WINDOW_MINORS = 1

CONTRACT_SURFACE_SCHEMA = "agent-platform-kit/contract-surface/v1"

_SEMVER_PATTERN = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$",
    re.ASCII,
)


def parse_semver(value: str) -> tuple[int, int, int]:
    """Parse a strict ``MAJOR.MINOR.PATCH`` semantic version.

    Surrounding whitespace is stripped (``.strip()``) before matching. Internal
    whitespace, leading zeros, ``v`` prefixes, pre-release suffixes, build
    metadata (``+...``), non-ASCII digits, and non-string inputs are rejected
    with ``ValueError`` so dependency specs fail closed.
    """
    if not isinstance(value, str):
        raise ValueError(
            f"semantic version must be a string, got {type(value).__name__}"
        )
    match = _SEMVER_PATTERN.fullmatch(value.strip())
    if match is None:
        raise ValueError(f"invalid semantic version: {value!r}")
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def is_version_compatible(required: str, actual: str = VERSION) -> bool:
    """Return True when kit ``actual`` satisfies a consumer requiring ``required``.

    Rules:
    - Both versions must be valid strict semver and share the same major.
    - ``0.x`` (initial development): only the exact same version is compatible.
    - ``>= 1.0.0``: ``actual >= required`` and ``actual.minor - required.minor``
      must not exceed ``COMPATIBILITY_WINDOW_MINORS``.
    """
    req_major, req_minor, req_patch = parse_semver(required)
    act_major, act_minor, act_patch = parse_semver(actual)
    if req_major != act_major:
        return False
    if req_major == 0:
        return (req_minor, req_patch) == (act_minor, act_patch)
    if (act_minor, act_patch) < (req_minor, req_patch):
        return False
    return act_minor - req_minor <= COMPATIBILITY_WINDOW_MINORS


def is_contract_compatible(
    consumer_contract_major: int,
    kit_contract_major: int = CONTRACT_MAJOR,
) -> bool:
    """Return True when both sides speak the same positive integer contract major."""
    return (
        type(consumer_contract_major) is int
        and type(kit_contract_major) is int
        and consumer_contract_major >= 1
        and consumer_contract_major == kit_contract_major
    )
