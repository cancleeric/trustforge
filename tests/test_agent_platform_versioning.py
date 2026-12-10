"""Extraction Gate 6 (#1444): kit versioning, compatibility matrix, and rollback contract.

Covers:
1. Independent SemVer scheme + compatibility window (`agent_platform_kit._version`).
2. Locked public API surface (`tests/fixtures/agent_platform/kit_contract_surface_v1.json`)
   plus executable breaking/additive change classification.
3. App re-export shim object identity + signature parity across all TrustForge shims.
4. Second-consumer minimal contract executed in an isolated subprocess with
   `trustforge` and `trustforge_core` imports hard-blocked.
5. Executable rollback contract: composition-root switch, flat JSONL event parity,
   quota/security fail-closed reconciliation, and upgrade rollback transition.
"""
from __future__ import annotations

import copy
import dataclasses
import inspect
import json
import os
import subprocess
import sys
import textwrap
import typing
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

try:  # Python 3.14+ PEP 649 lazy annotations
    import annotationlib
except ImportError:  # pragma: no cover - Python 3.11-3.13
    annotationlib = None  # type: ignore[assignment]

import agent_platform_kit as kit
from agent_platform_kit import _version
from agent_platform_kit import budget as kit_budget
from agent_platform_kit import events as kit_events
from agent_platform_kit import policy as kit_policy
from agent_platform_kit import ports as kit_ports
from agent_platform_kit import security as kit_security
from agent_platform_kit import skill as kit_skill
from agent_platform_kit import upgrade as kit_upgrade
from trustforge import __version__ as app_version
from trustforge import backend_registry, budget_guard, execution_event_log, ports, quota
from trustforge import skills as app_skills
from trustforge import upgrade_control, upgrade_state_machine
from trustforge.composition_root import AppContext
from trustforge.policy import compiler as policy_compiler
from trustforge_core import contracts as core_contracts

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = ROOT / "tests" / "fixtures" / "agent_platform" / "kit_contract_surface_v1.json"
RUNBOOK_PATH = ROOT / "docs" / "architecture" / "AGENT-PLATFORM-VERSIONING-AND-ROLLBACK.md"
KIT_SRC = ROOT / "src" / "agent_platform_kit"


# ═══════════════════════════════════════════════════════════════════════════════
# Public contract surface extraction & change classification
# ═══════════════════════════════════════════════════════════════════════════════


_PUBLIC_PROTOCOL_DUNDERS = frozenset({
    "__call__",
    "__enter__",
    "__exit__",
    "__aenter__",
    "__aexit__",
    "__aiter__",
    "__anext__",
    "__iter__",
    "__next__",
    "__getitem__",
    "__setitem__",
    "__contains__",
    "__len__",
})


def _annotation_str(annotation: Any) -> str | None:
    if annotation is inspect.Parameter.empty or annotation is inspect.Signature.empty:
        return None
    if isinstance(annotation, str):
        return annotation
    if annotation is type(None):
        return "None"
    if isinstance(annotation, type):
        if annotation.__module__ == "builtins":
            return annotation.__name__
        return f"{annotation.__module__}.{annotation.__qualname__}"
    # GenericAlias, UnionType, Literal, ForwardRef, etc. must not collapse to __name__.
    return str(annotation)


def _get_signature(fn: Any) -> inspect.Signature:
    if annotationlib is not None:
        return inspect.signature(fn, annotation_format=annotationlib.Format.FORWARDREF)
    return inspect.signature(fn, eval_str=False)


def _json_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Mapping):
        return {
            str(key): _json_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, tuple):
        return [_json_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_json_value(item) for item in value)
    return repr(value)


def _describe_signature(fn: Any) -> dict[str, Any]:
    sig = _get_signature(fn)
    params: list[dict[str, Any]] = []
    for param in sig.parameters.values():
        item: dict[str, Any] = {
            "name": param.name,
            "kind": param.kind.name,
            "type": _annotation_str(param.annotation),
            "required": (
                param.default is inspect.Parameter.empty
                and param.kind
                not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
            ),
        }
        if param.default is not inspect.Parameter.empty:
            item["default"] = _json_value(param.default)
        params.append(item)
    return {"params": params, "return": _annotation_str(sig.return_annotation)}


def _describe_field(field: dataclasses.Field) -> dict[str, Any]:
    item: dict[str, Any] = {
        "name": field.name,
        "type": _annotation_str(field.type),
        "required": (
            field.default is dataclasses.MISSING
            and field.default_factory is dataclasses.MISSING
        ),
        "init": field.init,
        "kw_only": bool(field.kw_only),
    }
    if field.default is not dataclasses.MISSING:
        item["default"] = _json_value(field.default)
    if field.default_factory is not dataclasses.MISSING:
        factory = field.default_factory
        qualname = getattr(factory, "__qualname__", None)
        if qualname is not None:
            module = getattr(factory, "__module__", "")
            item["default_factory"] = f"{module}.{qualname}" if module else qualname
        else:
            item["default_factory"] = repr(factory)
    return item


def _describe_class(obj: type) -> dict[str, Any]:
    if issubclass(obj, BaseException):
        kind = "exception"
    elif dataclasses.is_dataclass(obj):
        kind = "dataclass"
    else:
        kind = "class"

    entry: dict[str, Any] = {
        "kind": kind,
        "module": obj.__module__,
        "bases": [f"{b.__module__}.{b.__qualname__}" for b in obj.__bases__],
        "own_init": "__init__" in obj.__dict__,
    }
    if getattr(obj, "_is_protocol", False):
        entry["protocol"] = True
        entry["runtime_checkable"] = bool(getattr(obj, "_is_runtime_protocol", False))
    if kind == "dataclass":
        entry["frozen"] = bool(obj.__dataclass_params__.frozen)
        entry["fields"] = [_describe_field(f) for f in dataclasses.fields(obj)]

    if annotationlib is not None:
        annotations = inspect.get_annotations(obj, format=annotationlib.Format.FORWARDREF)
    else:
        annotations = inspect.get_annotations(obj, eval_str=False)
    if annotations:
        entry["annotations"] = {
            key: _annotation_str(value) for key, value in sorted(annotations.items())
        }

    attributes: dict[str, Any] = {}
    members: dict[str, Any] = {}
    for name, raw in sorted(obj.__dict__.items()):
        if name == "__init__":
            members[name] = {
                "kind": "method",
                "signature": _describe_signature(raw),
            }
            continue
        if name.startswith("_") and name not in _PUBLIC_PROTOCOL_DUNDERS:
            continue
        if isinstance(raw, property):
            members[name] = {
                "kind": "property",
                "type": _annotation_str(_get_signature(raw.fget).return_annotation),
                "writable": raw.fset is not None,
            }
        elif isinstance(raw, (staticmethod, classmethod)):
            members[name] = {
                "kind": "method",
                "signature": _describe_signature(raw.__func__),
            }
        elif inspect.isfunction(raw):
            members[name] = {
                "kind": "method",
                "signature": _describe_signature(raw),
            }
        elif not callable(raw):
            attributes[name] = _json_value(raw)

    if attributes:
        entry["attributes"] = attributes
    if members:
        entry["members"] = members
    return entry


def _describe_symbol(obj: Any) -> dict[str, Any]:
    if typing.get_origin(obj) is typing.Literal:
        return {"kind": "literal", "values": list(typing.get_args(obj))}
    if isinstance(obj, type):
        return _describe_class(obj)
    if callable(obj):
        return {
            "kind": "function",
            "module": obj.__module__,
            "signature": _describe_signature(obj),
        }
    return {"kind": "constant", "value": _json_value(obj)}


def extract_public_surface(module: Any = kit) -> dict[str, Any]:
    """Extract a deterministic, JSON-serializable description of ``module.__all__``."""
    exports = sorted(module.__all__)
    return {
        "exports": exports,
        "symbols": {name: _describe_symbol(getattr(module, name)) for name in exports},
    }


def render_contract_surface_fixture(surface: dict[str, Any], *, baseline_version: str) -> str:
    """Render canonical one-line-per-symbol JSON so review diffs stay compact."""
    major = _version.parse_semver(baseline_version)[0]
    lines = [
        "{",
        f'  "schema": "agent-platform-kit/contract-surface/v{major}",',
        f'  "contract_major": {major},',
        f'  "baseline_version": {json.dumps(baseline_version)},',
        f'  "exports": {json.dumps(surface["exports"], ensure_ascii=False)},',
        '  "symbols": {',
    ]
    symbols = surface["symbols"]
    names = sorted(symbols)
    for idx, name in enumerate(names):
        comma = "," if idx + 1 < len(names) else ""
        payload = json.dumps(symbols[name], sort_keys=True, ensure_ascii=False)
        lines.append(f"    {json.dumps(name)}: {payload}{comma}")
    lines.extend(["  }", "}", ""])
    return "\n".join(lines)


_POSITIONAL_KINDS = {"POSITIONAL_ONLY", "POSITIONAL_OR_KEYWORD"}


def _is_signature_breaking(old: dict[str, Any], new: dict[str, Any]) -> bool:
    if old["return"] != new["return"]:
        return True
    old_params = {p["name"]: p for p in old["params"]}
    new_params = {p["name"]: p for p in new["params"]}
    if set(old_params) - set(new_params):
        return True
    for name, old_param in old_params.items():
        new_param = new_params[name]
        if (
            old_param["kind"] != new_param["kind"]
            or old_param["type"] != new_param["type"]
            or old_param["required"] != new_param["required"]
            or old_param.get("default") != new_param.get("default")
        ):
            return True
    old_pos = [p["name"] for p in old["params"] if p["kind"] in _POSITIONAL_KINDS]
    new_pos = [p["name"] for p in new["params"] if p["kind"] in _POSITIONAL_KINDS]
    if new_pos[: len(old_pos)] != old_pos:
        return True
    old_has_var_pos = any(p["kind"] == "VAR_POSITIONAL" for p in old["params"])
    if old_has_var_pos and len(new_pos) > len(old_pos):
        # Inserting before *args silently rebinds existing *args values.
        return True
    for param in new["params"]:
        if param["name"] in old_params:
            continue
        if param["required"] or param["kind"] == "POSITIONAL_ONLY":
            return True
    for variadic in ("VAR_POSITIONAL", "VAR_KEYWORD"):
        had = any(p["kind"] == variadic for p in old["params"])
        has = any(p["kind"] == variadic for p in new["params"])
        if had and not has:
            return True
    return False


def _is_symbol_breaking(old: dict[str, Any], new: dict[str, Any]) -> bool:
    if old["kind"] != new["kind"] or old.get("module") != new.get("module"):
        return True
    kind = old["kind"]
    if kind == "constant":
        return old["value"] != new["value"]
    if kind == "literal":
        return bool(set(old["values"]) - set(new["values"]))
    if kind == "function":
        return _is_signature_breaking(old["signature"], new["signature"])

    if old["bases"] != new["bases"]:
        return True
    if old.get("protocol") != new.get("protocol"):
        return True
    if old.get("runtime_checkable") != new.get("runtime_checkable"):
        return True
    old_ann = old.get("annotations", {})
    new_ann = new.get("annotations", {})
    if any(new_ann.get(k) != v for k, v in old_ann.items()):
        return True
    if old.get("protocol") and (set(new_ann) - set(old_ann)):
        # New Protocol attribute annotations break existing structural implementers.
        return True
    if not old.get("own_init", True) and new.get("own_init", True):
        new_init = new.get("members", {}).get("__init__")
        if new_init is not None and any(
            p["required"]
            for p in new_init["signature"]["params"]
            if p["name"] != "self"
        ):
            # Adding a required __init__ arg breaks zero-arg construction.
            return True
    old_attrs = old.get("attributes", {})
    new_attrs = new.get("attributes", {})
    if any(new_attrs.get(k, object()) != v for k, v in old_attrs.items()):
        return True

    if kind == "dataclass":
        if old["frozen"] != new["frozen"]:
            return True
        old_fields = old["fields"]
        new_fields = new["fields"]
        old_names = [f["name"] for f in old_fields]
        new_names = [f["name"] for f in new_fields]
        if set(old_names) - set(new_names):
            return True
        if [n for n in new_names if n in old_names] != old_names:
            return True
        old_pos = [
            f["name"] for f in old_fields if f["init"] and not f["kw_only"]
        ]
        new_pos = [
            f["name"] for f in new_fields if f["init"] and not f["kw_only"]
        ]
        if new_pos[: len(old_pos)] != old_pos:
            return True
        new_by_name = {f["name"]: f for f in new_fields}
        for field in old_fields:
            nf = new_by_name[field["name"]]
            if (
                nf["type"] != field["type"]
                or (field["init"] and not nf["init"])
                or (not field["kw_only"] and nf["kw_only"])
                or (nf["required"] and not field["required"])
                or nf.get("default") != field.get("default")
                or nf.get("default_factory") != field.get("default_factory")
            ):
                return True
        if any(f["required"] for f in new_fields if f["name"] not in old_names):
            return True

    old_members = old.get("members", {})
    new_members = new.get("members", {})
    if set(old_members) - set(new_members):
        return True
    for name, member in old_members.items():
        nm = new_members[name]
        if member["kind"] != nm["kind"]:
            return True
        if member["kind"] == "property":
            if member["type"] != nm["type"]:
                return True
            was_writable = member.get("writable", False)
            is_writable = nm.get("writable", False)
            if (was_writable and not is_writable) or (
                old.get("protocol") and not was_writable and is_writable
            ):
                return True
        if member["kind"] == "method":
            if old.get("protocol"):
                old_pnames = {p["name"] for p in member["signature"]["params"]}
                new_pnames = {p["name"] for p in nm["signature"]["params"]}
                if new_pnames - old_pnames:
                    # New callers may pass the added arg to old implementations.
                    return True
            if _is_signature_breaking(member["signature"], nm["signature"]):
                return True
    added = set(new_members) - set(old_members)
    if added and old.get("protocol"):
        # Adding a method to a structural Protocol breaks existing implementers.
        return True
    return False


def classify_surface_change(old: dict[str, Any], new: dict[str, Any]) -> str:
    """Classify a public-surface delta as ``none``, ``minor``, or ``major``."""
    if old == new:
        return "none"
    old_exports = set(old["exports"])
    new_exports = set(new["exports"])
    if old_exports - new_exports:
        return "major"
    for name in sorted(old_exports & new_exports):
        if _is_symbol_breaking(old["symbols"][name], new["symbols"][name]):
            return "major"
    return "minor"


# ═══════════════════════════════════════════════════════════════════════════════
# 1. Versioning scheme & compatibility window
# ═══════════════════════════════════════════════════════════════════════════════


def test_kit_version_is_independent_strict_semver_and_matches_contract_major():
    assert kit.VERSION == kit.__version__ == _version.VERSION
    major, minor, patch = _version.parse_semver(kit.VERSION)
    assert (major, minor, patch) == (1, 0, 0)
    assert major == kit.CONTRACT_MAJOR == 1
    assert _version.CONTRACT_SURFACE_SCHEMA == f"agent-platform-kit/contract-surface/v{major}"
    assert kit.parse_semver is _version.parse_semver
    assert kit.is_version_compatible is _version.is_version_compatible
    assert kit.is_contract_compatible is _version.is_contract_compatible
    # The kit version module must not read or import any application version source.
    tree = (KIT_SRC / "_version.py").read_text(encoding="utf-8")
    assert "trustforge" not in tree
    assert app_version != ""  # app release version remains independently managed


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0.0.0", (0, 0, 0)),
        ("1.0.0", (1, 0, 0)),
        ("1.2.3", (1, 2, 3)),
        (" 10.20.30 ", (10, 20, 30)),
    ],
)
def test_parse_semver_valid(raw: str, expected: tuple[int, int, int]):
    assert _version.parse_semver(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "1",
        "1.0",
        "01.0.0",
        "1.00.0",
        "v1.0.0",
        "1.0.0-alpha",
        "1.0.0+build",
        "1.0.0.0",
        "1. 0.0",
        "1\u0660.0.0",  # Arabic-Indic zero
        "1.0.\uff10",  # fullwidth zero
        "\uff11.0.0",  # fullwidth one
        None,
        1.0,
    ],
)
def test_parse_semver_rejects_malformed(raw: Any):
    with pytest.raises(ValueError, match="semantic version"):
        _version.parse_semver(raw)


@pytest.mark.parametrize(
    ("required", "actual", "expected"),
    [
        # Current v1 line: patch and forward-minor within window are compatible.
        ("1.0.0", "1.0.0", True),
        ("1.0.0", "1.0.1", True),
        ("1.0.0", "1.1.0", True),
        ("1.0.1", "1.1.0", True),
        # Window = current minor N + prior minor N-1 (COMPATIBILITY_WINDOW_MINORS = 1).
        ("1.1.0", "1.2.0", True),
        ("1.0.0", "1.2.0", False),
        # Never satisfy a newer requirement than the installed kit.
        ("1.1.0", "1.0.0", False),
        ("1.0.1", "1.0.0", False),
        ("1.3.0", "1.2.9", False),
        # Major mismatch is never compatible.
        ("1.0.0", "2.0.0", False),
        ("2.0.0", "1.9.9", False),
        # 0.x initial development: exact version only.
        ("0.1.0", "0.1.0", True),
        ("0.1.0", "0.1.1", False),
        ("0.1.0", "0.2.0", False),
    ],
)
def test_compatibility_window_matrix(required: str, actual: str, expected: bool):
    assert _version.is_version_compatible(required, actual) is expected


def test_compatibility_window_defaults_to_installed_kit_version():
    assert _version.COMPATIBILITY_WINDOW_MINORS == 1
    assert _version.is_version_compatible(kit.VERSION) is True
    with pytest.raises(ValueError):
        _version.is_version_compatible(">=1.0.0")


@pytest.mark.parametrize(
    ("consumer_major", "kit_major", "expected"),
    [
        (1, 1, True),
        (1, 2, False),
        (2, 1, False),
        (0, 1, False),
        (-1, 1, False),
        (True, 1, False),
        ("1", 1, False),
    ],
)
def test_contract_major_compatibility(consumer_major: Any, kit_major: Any, expected: bool):
    assert _version.is_contract_compatible(consumer_major, kit_major) is expected


# ═══════════════════════════════════════════════════════════════════════════════
# 2. Locked public API surface
# ═══════════════════════════════════════════════════════════════════════════════


def test_public_contract_surface_matches_locked_v1_fixture():
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert fixture["schema"] == _version.CONTRACT_SURFACE_SCHEMA
    assert fixture["contract_major"] == kit.CONTRACT_MAJOR
    assert _version.parse_semver(fixture["baseline_version"])[0] == kit.CONTRACT_MAJOR

    live = extract_public_surface()
    locked = {"exports": fixture["exports"], "symbols": fixture["symbols"]}
    if live != locked:
        delta = classify_surface_change(locked, live)
        changed = sorted(
            name
            for name in set(live["symbols"]) | set(locked["symbols"])
            if live["symbols"].get(name) != locked["symbols"].get(name)
        )
        pytest.fail(
            f"agent_platform_kit public surface changed ({delta}): {changed}.\n"
            "Breaking changes require a MAJOR bump + new surface fixture; "
            "additive changes require a MINOR bump and fixture regeneration."
        )
    assert fixture["baseline_version"] == kit.VERSION
    assert FIXTURE_PATH.read_text(encoding="utf-8") == render_contract_surface_fixture(
        live, baseline_version=kit.VERSION
    ), "fixture formatting/metadata is not canonical (regenerate via render_contract_surface_fixture)"


def test_classify_surface_change_distinguishes_none_minor_and_major():
    base = extract_public_surface()
    assert classify_surface_change(base, copy.deepcopy(base)) == "none"

    # New export is additive (minor).
    added_export = copy.deepcopy(base)
    added_export["exports"].append("NewProtocol")
    added_export["symbols"]["NewProtocol"] = copy.deepcopy(base["symbols"]["CacheStore"])
    assert classify_surface_change(base, added_export) == "minor"

    # Removed export is breaking (major).
    removed_export = copy.deepcopy(base)
    removed_export["exports"].remove("CacheStore")
    del removed_export["symbols"]["CacheStore"]
    assert classify_surface_change(base, removed_export) == "major"

    # New optional dataclass field is additive; new required field is breaking.
    optional_field = copy.deepcopy(base)
    optional_field["symbols"]["ModelRequest"]["fields"].append(
        {"name": "trace_hint", "type": "str | None", "required": False, "init": True, "kw_only": False, "default": None}
    )
    assert classify_surface_change(base, optional_field) == "minor"

    required_field = copy.deepcopy(optional_field)
    required_field["symbols"]["ModelRequest"]["fields"][-1]["required"] = True
    del required_field["symbols"]["ModelRequest"]["fields"][-1]["default"]
    assert classify_surface_change(base, required_field) == "major"

    # Removed dataclass field is breaking.
    removed_field = copy.deepcopy(base)
    removed_field["symbols"]["ModelUsage"]["fields"].pop()
    assert classify_surface_change(base, removed_field) == "major"

    # Inserting a positional parameter before existing ones is breaking even with a default.
    inserted_param = copy.deepcopy(base)
    params = inserted_param["symbols"]["parse_json_text"]["signature"]["params"]
    params.insert(0, {"name": "strict", "kind": "POSITIONAL_OR_KEYWORD", "type": "bool", "required": False, "default": False})
    assert classify_surface_change(base, inserted_param) == "major"

    # New Protocol method breaks structural implementers (major).
    proto_method = copy.deepcopy(base)
    proto_method["symbols"]["ModelProvider"]["members"]["stream"] = copy.deepcopy(
        base["symbols"]["ModelProvider"]["members"]["complete"]
    )
    assert classify_surface_change(base, proto_method) == "major"

    # Literal member removal is breaking.
    literal_removed = copy.deepcopy(base)
    literal_removed["symbols"]["RunStatus"]["values"].remove("queued")
    assert classify_surface_change(base, literal_removed) == "major"

    # Constant change is breaking.
    constant_changed = copy.deepcopy(base)
    constant_changed["symbols"]["REDACTED"]["value"] = "***"
    assert classify_surface_change(base, constant_changed) == "major"


def _mini_surface(**symbols: Any) -> dict[str, Any]:
    return {
        "exports": sorted(symbols),
        "symbols": {name: _describe_symbol(obj) for name, obj in symbols.items()},
    }


def test_classify_surface_change_protocol_annotation_and_param_additions():
    from typing import Protocol, runtime_checkable

    @runtime_checkable
    class ProviderV1(Protocol):
        provider_id: str
        def complete(self, prompt: str) -> str: ...

    @runtime_checkable
    class ProviderNewAttr(Protocol):
        provider_id: str
        timeout_sec: float
        def complete(self, prompt: str) -> str: ...

    @runtime_checkable
    class ProviderNewKwarg(Protocol):
        provider_id: str
        def complete(self, prompt: str, *, trace_id: str | None = None) -> str: ...

    assert classify_surface_change(_mini_surface(P=ProviderV1), _mini_surface(P=ProviderNewAttr)) == "major"
    assert classify_surface_change(_mini_surface(P=ProviderV1), _mini_surface(P=ProviderNewKwarg)) == "major"

    # Contrast: adding an optional kw-only arg to a concrete function is additive.
    def fn_v1(prompt: str) -> str: return prompt
    def fn_v2(prompt: str, *, trace_id: str | None = None) -> str: return prompt
    assert classify_surface_change(_mini_surface(f=fn_v1), _mini_surface(f=fn_v2)) == "minor"

    # Inserting a positional arg before *args silently rebinds existing *args values.
    def var_v1(head: int, *rest: int) -> int: return head
    def var_v2(head: int, extra: int = 0, *rest: int) -> int: return head
    assert classify_surface_change(_mini_surface(f=var_v1), _mini_surface(f=var_v2)) == "major"


def test_classify_surface_change_init_property_and_snapshot_robustness():
    import functools

    class RuntimeV1:
        pass

    class RuntimeRequiredInit:
        def __init__(self, endpoint: str) -> None:
            self.endpoint = endpoint

    class RuntimeOptionalInit:
        def __init__(self, endpoint: str = "") -> None:
            self.endpoint = endpoint

    assert classify_surface_change(_mini_surface(R=RuntimeV1), _mini_surface(R=RuntimeRequiredInit)) == "major"
    assert classify_surface_change(_mini_surface(R=RuntimeV1), _mini_surface(R=RuntimeOptionalInit)) == "minor"

    class BoxWritable:
        @property
        def value(self) -> int: return 1
        @value.setter
        def value(self, item: int) -> None: pass

    class BoxReadOnly:
        @property
        def value(self) -> int: return 1

    assert classify_surface_change(_mini_surface(B=BoxWritable), _mini_surface(B=BoxReadOnly)) == "major"
    assert classify_surface_change(_mini_surface(B=BoxReadOnly), _mini_surface(B=BoxWritable)) == "minor"

    # Classes without `from __future__ import annotations` (PEP 649 / plain) keep annotations.
    # dont_inherit=True prevents this test module's future-annotations flag leaking into exec.
    namespace: dict[str, Any] = {}
    plain_code = compile(
        "class Plain:\n    count: int\n    label: 'str'\n",
        "<pep649-test>",
        "exec",
        dont_inherit=True,
    )
    exec(plain_code, namespace)
    assert _describe_class(namespace["Plain"])["annotations"] == {"count": "int", "label": "str"}

    # Mapping defaults are sorted recursively; partial default_factory never crashes.
    assert _json_value({"b": 1, "a": {"d": 2, "c": 3}}) == {"a": {"c": 3, "d": 2}, "b": 1}
    assert list(_json_value({"b": 1, "a": 2})) == ["a", "b"]

    @dataclasses.dataclass
    class WithPartial:
        items: list = dataclasses.field(default_factory=functools.partial(list))

    described = _describe_class(WithPartial)
    assert described["fields"][0]["default_factory"] == "functools.partial(<class 'list'>)"


def test_classify_surface_change_non_future_generic_union_and_literal_annotations():
    def _compile_fn(signature: str) -> Any:
        code = compile(
            f"from typing import Literal\n\ndef f({signature}):\n    return None\n",
            "<pep649-fn>",
            "exec",
            dont_inherit=True,
        )
        ns: dict[str, Any] = {}
        exec(code, ns)
        return ns["f"]

    base_fn = _compile_fn(
        "items: list[int], mode: Literal['text', 'json'] = 'text', "
        "count: int | None = None"
    )
    params = _describe_signature(base_fn)["params"]
    assert params[0]["type"] == "list[int]"
    assert "Literal" in params[1]["type"] and "text" in params[1]["type"] and "json" in params[1]["type"]
    assert params[2]["type"] == "int | None"

    variants = [
        _compile_fn(
            "items: list[str], mode: Literal['text', 'json'] = 'text', "
            "count: int | None = None"
        ),
        _compile_fn(
            "items: list[int], mode: Literal['text'] = 'text', "
            "count: int | None = None"
        ),
        _compile_fn(
            "items: list[int], mode: Literal['text', 'json'] = 'text', "
            "count: str | None = None"
        ),
    ]
    for variant in variants:
        assert classify_surface_change(_mini_surface(f=base_fn), _mini_surface(f=variant)) == "major"

    def _compile_box(item_type: str) -> type:
        code = compile(
            f"class Box:\n    items: list[{item_type}]\n",
            "<pep649-box>",
            "exec",
            dont_inherit=True,
        )
        ns: dict[str, Any] = {}
        exec(code, ns)
        return ns["Box"]

    assert _describe_class(_compile_box("int"))["annotations"] == {"items": "list[int]"}
    assert classify_surface_change(
        _mini_surface(Box=_compile_box("int")), _mini_surface(Box=_compile_box("str"))
    ) == "major"


def test_classify_surface_change_public_protocol_dunders():
    from typing import Protocol, runtime_checkable

    @runtime_checkable
    class CallableV1(Protocol):
        def run(self) -> str: ...

    @runtime_checkable
    class CallableV2(Protocol):
        def run(self) -> str: ...
        def __call__(self) -> str: ...

    assert "__call__" in _describe_class(CallableV2)["members"]
    assert classify_surface_change(_mini_surface(P=CallableV1), _mini_surface(P=CallableV2)) == "major"

    class CtxV1:
        def __enter__(self) -> "CtxV1": return self
        def __exit__(self, exc_type: object, exc: object, tb: object) -> None: pass

    class CtxV2:
        def __exit__(self, exc_type: object, exc: object, tb: object) -> None: pass

    assert "__enter__" in _describe_class(CtxV1)["members"]
    assert classify_surface_change(_mini_surface(C=CtxV1), _mini_surface(C=CtxV2)) == "major"

    # Existing kit contracts define none of these dunders directly: snapshot stays identical.
    locked = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert extract_public_surface() == {
        "exports": locked["exports"],
        "symbols": locked["symbols"],
    }


# ═══════════════════════════════════════════════════════════════════════════════
# 3. Compatibility matrix: app re-export shims & runtime protocol parity
# ═══════════════════════════════════════════════════════════════════════════════

# (app module, kit submodule, re-exported symbol names)
SHIM_MATRIX: tuple[tuple[Any, Any, tuple[str, ...]], ...] = (
    (
        ports,
        kit_ports,
        (
            "AgentRuntime",
            "BaseAgentRuntime",
            "BaseModelProvider",
            "ModelErrorCategory",
            "ModelProvider",
            "ModelProviderError",
            "ModelRequest",
            "ModelResponse",
            "ModelUsage",
            "NullAgentRuntime",
            "ProviderResolution",
            "RunStatus",
            "RuntimeCapability",
            "RuntimeRun",
            "RuntimeSession",
            "RuntimeToolCall",
            "RuntimeTraceEvent",
            "SourceConnector",
            "SourceRequest",
            "SourceResult",
            "TraceLevel",
            "parse_json_text",
        ),
    ),
    (
        ports,
        kit_security,
        (
            "DecisionAction",
            "PolicyDecision",
            "PolicyRequest",
            "SecurityDecisionProvider",
            "evaluate_security_decision",
            "redact_policy_context",
        ),
    ),
    (
        execution_event_log,
        kit_events,
        (
            "REDACTED",
            "SECRET_KEY_MARKERS",
            "EventProjector",
            "ExecutionEventLog",
            "ExecutionEventRecord",
            "ExecutionRunRecord",
            "ExecutionStepRecord",
            "record_to_dict",
            "redact_secrets",
            "serialize_legacy_jsonl",
        ),
    ),
    (
        quota,
        kit_budget,
        (
            "FakeQuotaReservationProvider",
            "PricingQuote",
            "PricingRequest",
            "ProviderPricing",
            "QuotaDecision",
            "QuotaRequest",
            "QuotaReservation",
            "QuotaReservationProvider",
            "QuotaReservationResult",
            "StaticProviderPricing",
        ),
    ),
    (
        budget_guard,
        kit_budget,
        (
            "PricingAdapter",
            "PricingQuote",
            "PricingRequest",
            "ProviderPricing",
            "UnpricedModelError",
        ),
    ),
    (
        upgrade_state_machine,
        kit_upgrade,
        (
            "AUTOMATED_REVIEW_VERDICTS",
            "TERMINAL_PROPOSAL_STATES",
            "UpgradeTransition",
            "activation_transition",
            "decision_transition",
            "review_transition",
            "rollback_transition",
            "sandbox_transition",
        ),
    ),
    (
        upgrade_control,
        kit_upgrade,
        ("ModuleCatalog", "ModuleDescriptor", "StaticModuleCatalog"),
    ),
    (
        app_skills,
        kit_skill,
        ("SkillCatalog", "SkillFamilySpec"),
    ),
    (
        policy_compiler,
        kit_policy,
        ("compile_typed_policy",),
    ),
)


@pytest.mark.parametrize(
    ("app_module", "kit_module", "symbols"),
    SHIM_MATRIX,
    ids=[f"{m[0].__name__}:{m[1].__name__}" for m in SHIM_MATRIX],
)
def test_app_reexport_shims_preserve_identity_and_signatures(
    app_module: Any, kit_module: Any, symbols: tuple[str, ...]
):
    for name in symbols:
        app_obj = getattr(app_module, name)
        kit_obj = getattr(kit_module, name)
        assert app_obj is kit_obj, f"{app_module.__name__}.{name} is not {kit_module.__name__}.{name}"
        if hasattr(kit, name):
            assert kit_obj is getattr(kit, name)
        assert _describe_symbol(app_obj) == _describe_symbol(kit_obj)


def test_app_shim_all_declarations_do_not_shadow_kit_exports():
    for app_module, kit_module in (
        (quota, kit_budget),
        (upgrade_state_machine, kit_upgrade),
        (execution_event_log, kit_events),
    ):
        assert app_module.__all__
        for name in app_module.__all__:
            assert hasattr(app_module, name)
            if hasattr(kit_module, name):
                assert getattr(app_module, name) is getattr(kit_module, name), (
                    f"{app_module.__name__}.{name} shadows {kit_module.__name__}.{name}"
                )
    assert ports.AgentRuntimeProvider is kit.AgentRuntime
    # Legacy app LLMProvider (complete(system, prompt) + classify_stance) intentionally
    # stays app-owned and distinct from the kit's Phase 1 text-only LLMProvider.
    assert ports.LLMProvider is not kit.LLMProvider
    assert not hasattr(kit.LLMProvider, "classify_stance")


def test_app_adapters_and_catalogs_satisfy_kit_runtime_protocols():
    assert isinstance(ports.NullModelProvider(), kit.ModelProvider)
    assert isinstance(ports.FakeModelProvider(), kit.ModelProvider)
    assert isinstance(ports.FakeAgentRuntimeProvider(), kit.AgentRuntime)
    assert isinstance(execution_event_log.HermesEventProjector(), kit.EventProjector)
    assert isinstance(ports.FakeSecurityDecisionProvider(), kit.SecurityDecisionProvider)
    assert isinstance(ports.as_source_connector(ports.FakeSourceProvider()), kit.SourceConnector)
    assert isinstance(quota.FakeQuotaReservationProvider(10), kit.QuotaReservationProvider)
    assert isinstance(quota.StaticProviderPricing({}), kit.ProviderPricing)
    assert isinstance(budget_guard.default_pricing_adapter(), kit.PricingAdapter)
    assert isinstance(upgrade_control.TRUSTFORGE_MODULE_CATALOG, kit.ModuleCatalog)
    registry = kit.CatalogSkillRegistry(app_skills.TRUSTFORGE_SKILL_CATALOG)
    assert isinstance(registry, kit.SkillRegistry)
    assert registry.requires_approval("unknown-skill") is True  # fail-closed


def test_compatibility_matrix_documented_in_runbook_matches_code():
    doc = RUNBOOK_PATH.read_text(encoding="utf-8")
    assert f'VERSION = "{kit.VERSION}"' in doc
    assert f"CONTRACT_MAJOR = {kit.CONTRACT_MAJOR}" in doc
    assert f"COMPATIBILITY_WINDOW_MINORS = {_version.COMPATIBILITY_WINDOW_MINORS}" in doc
    # Every cell of the documented kit compatibility matrix must match the executable rule.
    matrix = [
        ("1.0.0", "1.0.0", True),
        ("1.0.0", "1.0.5", True),
        ("1.0.0", "1.1.0", True),
        ("1.0.0", "1.2.0", False),
        ("1.1.0", "1.2.0", True),
        ("1.1.0", "1.0.9", False),
        ("1.0.0", "2.0.0", False),
    ]
    for required, actual, expected in matrix:
        assert _version.is_version_compatible(required, actual) is expected
        row = f"| `{required}` | `{actual}` | {'Yes' if expected else 'No'} |"
        assert row in doc, f"runbook matrix missing or disagreeing row: {row}"
    for app_module, kit_module, symbols in SHIM_MATRIX:
        shim_row = f"| `{app_module.__name__}` | `{kit_module.__name__}` | {len(symbols)} |"
        assert shim_row in doc, f"runbook shim count mismatch: {shim_row}"


def test_core_kernel_contract_versions_reconciled_and_fail_closed():
    # Authoritative core entry (trustforge_core.run_kernel) contract versions.
    assert core_contracts.KERNEL_CONTRACT_VERSION == "2.2.0"
    assert core_contracts.KERNEL_RESOLUTION_VERSION == "1.0.0"
    core_contracts.require_supported_contract_version("2.2.0")
    # The legacy trustforge.trust.kernel facade ("1.0.0") is NOT the core contract.
    for bad in ("1.0.0", "2.1.0", "3.0.0", ""):
        with pytest.raises(core_contracts.UnsupportedKernelContractVersion):
            core_contracts.require_supported_contract_version(bad)

    # The core version gate is verifiable in isolation without importing the app.
    probe = textwrap.dedent(
        """
        import json
        import sys

        class _NoApp:
            def find_spec(self, fullname, path=None, target=None):
                if fullname == "trustforge" or fullname.startswith("trustforge."):
                    raise ImportError(fullname)
                return None

        sys.meta_path.insert(0, _NoApp())
        from trustforge_core import contracts

        contracts.require_supported_contract_version(contracts.KERNEL_CONTRACT_VERSION)
        try:
            contracts.require_supported_contract_version("1.0.0")
        except contracts.UnsupportedKernelContractVersion:
            rejected = True
        else:
            rejected = False
        assert rejected
        print(json.dumps({
            "kernel": contracts.KERNEL_CONTRACT_VERSION,
            "resolution": contracts.KERNEL_RESOLUTION_VERSION,
            "app_loaded": "trustforge" in sys.modules,
        }))
        """
    )
    result = subprocess.run(
        [sys.executable, "-P", "-c", probe],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(result.stdout) == {
        "kernel": "2.2.0",
        "resolution": "1.0.0",
        "app_loaded": False,
    }

    doc = RUNBOOK_PATH.read_text(encoding="utf-8")
    assert 'KERNEL_CONTRACT_VERSION = "2.2.0"' in doc
    assert 'KERNEL_RESOLUTION_VERSION = "1.0.0"' in doc


# ═══════════════════════════════════════════════════════════════════════════════
# 4. Second-consumer minimal contract proof (no app / core imports)
# ═══════════════════════════════════════════════════════════════════════════════


def test_second_consumer_minimal_contract_runs_without_trustforge_or_core():
    """A non-TrustForge consumer exercises all kit contract areas in isolation."""
    consumer_script = textwrap.dedent(
        """
        import json
        import sys

        class _BlockTrustForge:
            def find_spec(self, fullname, path=None, target=None):
                if fullname == "trustforge" or fullname.startswith("trustforge."):
                    raise ImportError(f"blocked app import: {fullname}")
                if fullname == "trustforge_core" or fullname.startswith("trustforge_core."):
                    raise ImportError(f"blocked core import: {fullname}")
                return None

        sys.meta_path.insert(0, _BlockTrustForge())

        from dataclasses import dataclass
        import agent_platform_kit as kit

        assert kit.is_version_compatible("1.0.0")
        assert kit.is_contract_compatible(1)

        def _raises(exc_type, fn, *args, **kwargs):
            try:
                fn(*args, **kwargs)
            except exc_type:
                return True
            return False

        @dataclass(frozen=True)
        class OpsPolicy:
            max_items: int = 5
            enabled: bool = True

        # 1. Policy compilation with consumer-owned schema + fail-closed guard.
        def _guard(artifact):
            if not artifact.get("approved"):
                raise ValueError("unapproved")

        compiled = kit.compile_typed_policy(
            {"family": "ops", "approved": True, "policy": {"max_items": 3}},
            schemas={"ops": OpsPolicy},
            guard=_guard,
        )
        assert compiled == OpsPolicy(max_items=3, enabled=True)
        assert _raises(
            ValueError,
            kit.compile_typed_policy,
            {"family": "ops", "approved": False, "policy": {"max_items": 3}},
            schemas={"ops": OpsPolicy},
            guard=_guard,
        )
        assert _raises(
            ValueError,
            kit.compile_typed_policy,
            {"family": "ops", "approved": True, "policy": {"max_items": 3}},
            schemas={"ops": OpsPolicy},
        )

        # 2. Skill catalog validation + known/unknown approval requirements.
        catalog = kit.SkillCatalog([
            kit.SkillFamilySpec(name="ops", schema=OpsPolicy),
            kit.SkillFamilySpec(name="ops_read", schema=OpsPolicy, requires_approval=False),
        ])
        catalog.validate_artifact({"family": "ops", "policy": {"max_items": 2}})
        assert _raises(ValueError, catalog.validate_artifact, {"family": "ops", "policy": {"max_items": "two"}})
        skills = kit.CatalogSkillRegistry(
            catalog, {"channel.publish": "ops", "channel.read": "ops_read"}
        )
        assert isinstance(skills, kit.SkillRegistry)
        assert skills.is_known("channel.publish") is True
        assert skills.requires_approval("channel.publish") is True
        assert skills.requires_approval("channel.read") is False
        assert skills.requires_approval("unknown.tool") is True

        # 3. Security gate (fail-closed on provider exception).
        class AllowOps:
            provider_id = "ops-acl"
            def evaluate(self, request: kit.PolicyRequest) -> kit.PolicyDecision:
                return kit.PolicyDecision(action="allow", reason="operator", details={"token": "secret"})

        decision = kit.evaluate_security_decision(
            AllowOps(), kit.PolicyRequest(subject="ops-bot", action="publish", resource="channel-1", context={"api_key": "k"})
        )
        assert decision.allowed and decision.details == {"token": "<redacted>"}

        class BrokenAcl:
            provider_id = "broken"
            def evaluate(self, request: kit.PolicyRequest) -> kit.PolicyDecision:
                raise RuntimeError("acl backend down")

        assert kit.evaluate_security_decision(BrokenAcl(), kit.PolicyRequest("s", "a", "r")).action == "deny"

        # 4. Quota reservation + deterministic pricing.
        quota = kit.FakeQuotaReservationProvider(capacity_units=10)
        reservation = quota.reserve(kit.QuotaRequest(account_id="tenant-1", units=4, operation="publish"))
        assert reservation.allowed
        pricing = kit.StaticProviderPricing({("ops-model", "text"): (0.001, 0.002)})
        quote = pricing.quote(kit.PricingRequest(provider_id="ops-model", sku="text", input_units=100, output_units=50))
        assert quote.cost_usd == 0.2 and quote.priced

        # 5. Model provider + agent runtime session/run/tool/trace.
        class OpsModel(kit.BaseModelProvider):
            provider_id = "ops-model"
            def complete(self, request: kit.ModelRequest) -> kit.ModelResponse:
                usage = self._track_usage(kit.ModelUsage(input_tokens=10, output_tokens=5, total_tokens=15, cost_usd=quote.cost_usd))
                return kit.ModelResponse(text='{"ok": true}', model="ops-1", provider=self.provider_id, usage=usage)

        model = OpsModel()
        structured = model.structured_output(kit.ModelRequest(system="s", prompt="p"), schema={"type": "object", "required": ["ok"]})
        assert structured.structured == {"ok": True}
        assert model.usage(cumulative=True).total_tokens == 15

        runtime = kit.NullAgentRuntime()
        assert isinstance(runtime, kit.AgentRuntime)
        session = runtime.open_session({"tenant": "tenant-1"})
        run = runtime.invoke_tool(session, kit.RuntimeToolCall(name="channel.publish", arguments={"items": compiled.max_items}))
        runtime.emit_trace(run.run_id, kit.RuntimeTraceEvent(event="tool.completed"))
        assert run.status == "succeeded" and len(runtime.traces) == 1

        # 6. Source connector envelope + generic execution event log + projector.
        class OpsSource:
            def fetch(self, request: kit.SourceRequest) -> kit.SourceResult:
                return kit.SourceResult(
                    records=[{"id": "m1", "q": request.query, "limit": request.limit}],
                    source_id="ops-inbox",
                    metadata={"channel": request.parameters.get("channel", "")},
                )

        source = OpsSource()
        assert isinstance(source, kit.SourceConnector)
        fetched = source.fetch(kit.SourceRequest(query="ops", parameters={"channel": "general"}, limit=1))
        assert fetched.records == [{"id": "m1", "q": "ops", "limit": 1}]
        assert fetched.source_id == "ops-inbox"
        assert fetched.metadata == {"channel": "general"}
        log = kit.ExecutionEventLog(run_id=run.run_id, started_at="2026-12-10T00:00:00Z", budget_sec=30)
        log.append(ts="2026-12-10T00:00:01Z", elapsed_sec=1.0, tool="channel.publish", params={"token": "abc", "count": 3}, summary="ok")
        payload = json.loads(log.to_jsonl())
        assert payload["params"] == {"token": kit.REDACTED, "count": 3}
        assert set(payload) == {"ts", "elapsed_sec", "tool", "params", "summary"}

        # 7. Upgrade lifecycle through activation and rollback + illegal transitions.
        state = "draft"
        state = kit.review_transition("sandbox_ready").state
        assert _raises(ValueError, kit.decision_transition, state, "approve")
        state = kit.sandbox_transition(state, True).state
        state = kit.decision_transition(state, "approve").state
        assert _raises(ValueError, kit.rollback_transition, state)
        state = kit.activation_transition(state, True).state
        assert state == "activated"
        state = kit.rollback_transition(state).state
        assert state == "rolled_back"

        # 8. Idempotency store port (structural Protocol check; no kit base class).
        class MemoryIdempotency:
            def __init__(self): self._seen = set()
            def get(self, key: str): return b"1" if key in self._seen else None
            def put_if_absent(self, key: str, value: bytes) -> bool:
                if key in self._seen: return False
                self._seen.add(key); return True

        idem = MemoryIdempotency()
        assert isinstance(idem, kit.IdempotencyStore)
        assert idem.put_if_absent("evt-1", b"1") is True
        assert idem.put_if_absent("evt-1", b"1") is False

        leaked = [name for name in sys.modules if name == "trustforge" or name.startswith("trustforge.")]
        assert leaked == []
        print(json.dumps({"consumer": "second-consumer", "contract_major": kit.CONTRACT_MAJOR, "status": "ok"}))
        """
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    result = subprocess.run(
        [sys.executable, "-P", "-c", consumer_script],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    report = json.loads(result.stdout.strip())
    assert report == {"consumer": "second-consumer", "contract_major": 1, "status": "ok"}


# ═══════════════════════════════════════════════════════════════════════════════
# 5. Executable rollback contract (Brain Cloud → in-app runtime)
# ═══════════════════════════════════════════════════════════════════════════════


def _resolve_agent_runtime_for_mode(
    *,
    explicit_runtime: kit.AgentRuntime | None = None,
    brain_cloud_runtime: kit.AgentRuntime | None = None,
    brain_cloud_healthy: bool = True,
    kit_contract_major: int = kit.CONTRACT_MAJOR,
    kernel_contract_version: str = core_contracts.KERNEL_CONTRACT_VERSION,
    kernel_resolution_version: str = core_contracts.KERNEL_RESOLUTION_VERSION,
) -> kit.AgentRuntime:
    """Reference composition-root switch implementing runbook §4.2 precedence.

    1. ``TRUSTFORGE_BRAIN_CLOUD_ROLLED_BACK=1`` forces in-app, overriding even
       explicit remote injection.
    2. Explicit runtime injection (``resolve_providers(runtime=...)``).
    3. ``TRUSTFORGE_AGENT_RUNTIME_BACKEND=brain_cloud`` with matching kit
       contract major, matching core kernel contract/resolution versions,
       a configured runtime, and a passing health check.
    4. Fail-closed in-app (offline ``NullAgentRuntime``).
    """
    in_app = ports.resolve_providers(offline=True).runtime
    if os.environ.get("TRUSTFORGE_BRAIN_CLOUD_ROLLED_BACK", "").strip() == "1":
        return in_app
    if explicit_runtime is not None:
        return explicit_runtime
    backend = os.environ.get("TRUSTFORGE_AGENT_RUNTIME_BACKEND", "in_app").strip().lower()
    if (
        backend == "brain_cloud"
        and brain_cloud_runtime is not None
        and brain_cloud_healthy
        and kit.is_contract_compatible(kit_contract_major)
        and kernel_contract_version == core_contracts.KERNEL_CONTRACT_VERSION
        and kernel_resolution_version == core_contracts.KERNEL_RESOLUTION_VERSION
    ):
        return brain_cloud_runtime
    return in_app


class _MemoryIdempotencyStore:
    """Shared structural ``kit.IdempotencyStore`` with a side-effect audit log."""

    def __init__(self) -> None:
        self._values: dict[str, bytes] = {}
        self.side_effects: list[str] = []

    def get(self, key: str) -> bytes | None:
        return self._values.get(key)

    def put_if_absent(self, key: str, value: bytes) -> bool:
        if key in self._values:
            return False
        self._values[key] = value
        return True


@pytest.fixture
def _clean_runtime_env(monkeypatch):
    for key in (
        "TRUSTFORGE_AGENTCORE",
        "BEDROCK_MODEL_ID",
        "TRUSTFORGE_BRAIN_CLOUD_ROLLED_BACK",
        "TRUSTFORGE_AGENT_RUNTIME_BACKEND",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize(
    ("env", "kwargs", "expected"),
    [
        # Kill switch overrides explicit remote injection and env opt-in.
        ({"TRUSTFORGE_BRAIN_CLOUD_ROLLED_BACK": "1"}, {"explicit_runtime": "remote"}, "in_app"),
        (
            {"TRUSTFORGE_BRAIN_CLOUD_ROLLED_BACK": "1", "TRUSTFORGE_AGENT_RUNTIME_BACKEND": "brain_cloud"},
            {"brain_cloud_runtime": "remote"},
            "in_app",
        ),
        # Explicit injection wins when kill switch is off.
        ({}, {"explicit_runtime": "remote"}, "remote"),
        # Env opt-in requires healthy remote + matching kit & kernel versions.
        ({"TRUSTFORGE_AGENT_RUNTIME_BACKEND": "brain_cloud"}, {"brain_cloud_runtime": "remote"}, "remote"),
        (
            {"TRUSTFORGE_AGENT_RUNTIME_BACKEND": "brain_cloud"},
            {"brain_cloud_runtime": "remote", "brain_cloud_healthy": False},
            "in_app",
        ),
        (
            {"TRUSTFORGE_AGENT_RUNTIME_BACKEND": "brain_cloud"},
            {"brain_cloud_runtime": "remote", "kit_contract_major": 2},
            "in_app",
        ),
        (
            {"TRUSTFORGE_AGENT_RUNTIME_BACKEND": "brain_cloud"},
            {"brain_cloud_runtime": "remote", "kernel_contract_version": "1.0.0"},
            "in_app",
        ),
        (
            {"TRUSTFORGE_AGENT_RUNTIME_BACKEND": "brain_cloud"},
            {"brain_cloud_runtime": "remote", "kernel_resolution_version": "2.0.0"},
            "in_app",
        ),
        ({"TRUSTFORGE_AGENT_RUNTIME_BACKEND": "brain_cloud"}, {"brain_cloud_runtime": None}, "in_app"),
        # Unknown backend / default fails closed to in-app.
        ({"TRUSTFORGE_AGENT_RUNTIME_BACKEND": "unexpected-remote"}, {"brain_cloud_runtime": "remote"}, "in_app"),
        ({}, {"brain_cloud_runtime": "remote"}, "in_app"),
    ],
)
def test_runtime_switch_precedence_and_fail_closed(
    monkeypatch, _clean_runtime_env, env: dict[str, str], kwargs: dict[str, Any], expected: str
):
    monkeypatch.setenv("TRUSTFORGE_RUNTIME_MODE", "unexpected-mode")
    assert AppContext.from_env().mode == "offline"
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    remote = ports.FakeAgentRuntimeProvider()
    resolved_kwargs = {
        key: (remote if value == "remote" else value) for key, value in kwargs.items()
    }
    resolved = _resolve_agent_runtime_for_mode(**resolved_kwargs)
    if expected == "remote":
        assert resolved is remote
    else:
        assert isinstance(resolved, kit.NullAgentRuntime)
        assert resolved is not remote


def test_rollback_from_remote_runtime_to_in_app_preserves_state_and_events(
    monkeypatch, _clean_runtime_env
):
    monkeypatch.setenv("TRUSTFORGE_AGENT_RUNTIME_BACKEND", "brain_cloud")
    remote = ports.FakeAgentRuntimeProvider()
    canary = _resolve_agent_runtime_for_mode(brain_cloud_runtime=remote)
    assert canary is remote
    guard = kit.InMemoryQuotaGuard(limit_micros=1_000_000)
    idempotency = _MemoryIdempotencyStore()
    assert isinstance(idempotency, kit.IdempotencyStore)

    # 1. Reserve quota BEFORE start_run; gate side effects on the shared idempotency key.
    settle_res_id = guard.reserve(400_000)
    inflight_res_id = guard.reserve(500_000)
    assert idempotency.put_if_absent("run-key-1", b"remote-started") is True
    session = canary.start_session({"run_scope": "canary-1"})
    run = canary.start_run(session, input={"prompt": "analyze"})
    idempotency.side_effects.append("remote:run-key-1")

    log = kit.ExecutionEventLog(run_id=run.run_id, started_at="2026-12-10T01:00:00Z", budget_sec=60)
    log.append(
        ts="2026-12-10T01:00:01Z",
        elapsed_sec=1.25,
        tool="runtime.step",
        params={"run_id": run.run_id, "step": "collect", "authorization": "Bearer secret"},
        summary="remote canary step",
    )

    # 2. Completed remote call settles within [0, reserved]; in-flight call becomes uncertain.
    guard.mark_uncertain(settle_res_id)
    guard.settle(settle_res_id, 300_000)
    settled = guard.get(settle_res_id)
    assert settled is not None and settled.state == "settled" and settled.settled_micros == 300_000
    with pytest.raises(ValueError, match="invalid quota settlement"):
        guard.settle(settle_res_id, 300_000)
    guard.mark_uncertain(inflight_res_id)

    # 3. Rollback trigger: kill switch overrides remote injection; cancel in-flight run,
    #    release its uncertain reservation, and cut composition root back to in-app.
    monkeypatch.setenv("TRUSTFORGE_BRAIN_CLOUD_ROLLED_BACK", "1")
    assert canary.cancel_run(run.run_id) is True
    assert remote.runs[run.run_id].status == "cancelled"
    uncertain_res = guard.get(inflight_res_id)
    assert uncertain_res is not None and uncertain_res.state == "uncertain"
    assert uncertain_res.can_settle(-1) is False
    assert uncertain_res.can_settle(500_001) is False
    guard.release(inflight_res_id)
    assert guard.get(inflight_res_id).state == "released"
    with pytest.raises(ValueError, match="invalid quota settlement"):
        guard.settle(inflight_res_id, 100)

    rolled_back = _resolve_agent_runtime_for_mode(explicit_runtime=remote)
    assert isinstance(rolled_back, kit.NullAgentRuntime)

    # 4. Replaying the original idempotency key must not duplicate remote side effects.
    assert idempotency.put_if_absent("run-key-1", b"in-app-retry") is False
    assert idempotency.get("run-key-1") == b"remote-started"

    # 5. Resume remaining work on in-app runtime under a new step key with run lineage.
    assert idempotency.put_if_absent("run-key-2", b"in-app-resumed") is True
    local_session = rolled_back.start_session({"run_scope": "canary-1", "resumed_from": run.run_id})
    local_run = rolled_back.start_run(local_session, input={"prompt": "analyze", "resumed_from": run.run_id})
    idempotency.side_effects.append("in-app:run-key-2")
    log.append(
        ts="2026-12-10T01:00:03Z",
        elapsed_sec=3.0,
        tool="runtime.step",
        params={
            "run_id": local_run.run_id,
            "resumed_from": run.run_id,
            "step": "collect",
            "runtime": rolled_back.runtime_id,
        },
        summary="in-app resumed step",
    )

    # 6. Post-rollback invariants: no duplicate effects, no new remote runs, identical JSONL schema.
    assert idempotency.side_effects == ["remote:run-key-1", "in-app:run-key-2"]
    assert len(remote.runs) == 1
    events = [json.loads(line) for line in log.to_jsonl().splitlines()]
    assert len(events) == 2
    for event in events:
        assert set(event) == {"ts", "elapsed_sec", "tool", "params", "summary"}
    assert events[0]["params"]["run_id"] == run.run_id
    assert events[0]["params"]["authorization"] == kit.REDACTED
    assert events[1]["params"]["run_id"] == local_run.run_id
    assert events[1]["params"]["resumed_from"] == run.run_id
    assert events[1]["params"]["runtime"] == "null"

    # 7. Governance + security stay fail-closed across the cutover.
    assert kit.rollback_transition("activated") == kit.UpgradeTransition(
        state="rolled_back", payload={"previous_state": "activated"}
    )
    with pytest.raises(ValueError, match="activated"):
        kit.rollback_transition("sandbox_passed")

    uncertain_quota = kit.FakeQuotaReservationProvider(capacity_units=10, fail_uncertain=True)
    denied = uncertain_quota.reserve(kit.QuotaRequest(account_id="a", units=1, operation="analyze"))
    assert denied.allowed is False and denied.decision == "denied"

    class FailingRemotePolicy:
        provider_id = "remote-policy"
        def evaluate(self, request: kit.PolicyRequest) -> kit.PolicyDecision:
            raise ConnectionError("remote policy unavailable")

    fail_closed = kit.evaluate_security_decision(
        FailingRemotePolicy(), kit.PolicyRequest(subject="u", action="run", resource="pipeline")
    )
    assert fail_closed.allowed is False and fail_closed.action == "deny"
