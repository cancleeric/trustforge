"""Extraction Gate 4 (#1442): exclusive run_kernel() entry + golden vectors.

Covers:
1. App → core boundary: orchestrator / pipeline / analysis_flow / manual_service /
   claim_adapter never bypass ``run_kernel()`` or re-export scoring internals.
2. Resolved + compatibility golden vectors (strict JSON, exact byte equality)
   that genuinely exercise every claimed branch (real stance contradictions,
   multi-window heterogeneous Dawid-Skene consensus, static vs dynamic priors,
   and explicit isotonic calibration).
3. Old (``trust.scoring.score`` + ``aggregate``) vs new (``run_kernel`` /
   ``run_authoritative_judgment``) bit-for-bit regression across all branches.
4. Independent ``trustforge_core`` execution in a clean subprocess with no app,
   kit, provider SDK, or pytest installed/importable.

Regenerate committed golden fixtures explicitly with:
    GENERATE_KERNEL_VECTORS=1 PYTHONPATH=src:. python -m pytest \
        tests/test_kernel_exclusive_entry_1442.py -o addopts="" --no-cov
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import struct
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import pytest

from trustforge.agent import authoritative_kernel_mapper as kernel_mapper
from trustforge.agent.authoritative_kernel_mapper import (
    run_authoritative_judgment,
    to_kernel_input as to_resolved_kernel_input,
)
from trustforge.agent.kernel_mapper import to_kernel_claim, to_kernel_input as to_unresolved_kernel_input
from trustforge.agent.kernel_projection import project
from trustforge.direction_resolution import DIRECTION_POLICY_VERSION, ResolvedDirection
from trustforge.ingestion.base import Document
from trustforge.manual_service import score_run
from trustforge.trust import scoring as legacy_scoring
from trustforge.trust.scoring import Claim, aggregate, resolve_kernel_run_resolution, score
from trustforge_core import (
    DEFAULT_HALF_LIVES,
    DEFAULT_SCORE_WEIGHTS,
    DEFAULT_SOURCE_REPUTATIONS,
    FIXED_HEURISTIC_VERSION,
    ISOTONIC_VERSION,
    KERNEL_CONTRACT_VERSION,
    KernelClaim,
    KernelDocument,
    KernelInput,
    KernelRunResolution,
    canonical_source,
    run_kernel,
)
from trustforge_core.golden import (
    kernel_input_from_dict,
    kernel_input_to_dict,
    kernel_output_to_dict,
    run_golden_vector,
)
from trustforge_core.scoring import score_claim

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = ROOT / "tests" / "fixtures" / "kernel"

REQUIRED_CASE_IDS = frozenset(
    {
        "support",
        "contradiction",
        "abstain",
        "low_confidence",
        "sparse_empty",
        "manipulation",
        "pit_boundary",
        "dynamic_reputation_entailment",
        "ds_em_offline",
        "isotonic_calibration",
        "coordination_info_flags",
        "unresolved_compat",
    }
)


@dataclass(frozen=True)
class KernelCase:
    case_id: str
    description: str
    claims: list[Claim]
    pit_epoch: float = 1000.0
    coin: str = "BTC"
    query: str = "BTC outlook"
    resolved_direction: str = "bullish"
    stance_fn: Callable[[str, str], str] | None = None
    offline: bool = False
    dynamic_reputation: bool = True
    calibration_model_version: str = FIXED_HEURISTIC_VERSION
    calibration_table: tuple[tuple[float, float], ...] = ()
    unresolved: bool = False


def _doc(doc_id: str, kind: str, source: str, text: str, ts: float) -> Document:
    return Document(doc_id, kind, source, text, ts=ts, meta={"coin": "BTC"})


def _claim(
    claim_id: str,
    text: str,
    doc: Document,
    *,
    ctype: str = "fact",
    direction: str = "bullish",
) -> Claim:
    return Claim(claim_id, text, doc, ctype, direction)


def _direction(value: str) -> ResolvedDirection:
    return ResolvedDirection(
        value=value,
        policy_version=DIRECTION_POLICY_VERSION,
        method="no-signal",
        input_ids=(),
        reason="golden vector fixed direction",
    )


def _entailment(_a: str, _b: str) -> str:
    return "entailment"


def _neutral(_a: str, _b: str) -> str:
    return "neutral"


def _contradiction_guard(a: str, b: str) -> str:
    if any(token in a or token in b for token in ("stalled", "dump")):
        return "contradiction"
    return "entailment"


def _support_claims() -> list[Claim]:
    docs = [
        _doc("d1", "news", "Reuters", "BTC ETF inflows expanded demand improved", 900.0),
        _doc("d2", "onchain", "Glassnode", "BTC exchange reserves fell demand improved", 910.0),
        _doc("d3", "price", "CoinGecko", "BTC price broke resistance demand improved", 920.0),
        _doc("d4", "regulatory", "SEC", "BTC institutional accumulation demand improved", 930.0),
    ]
    return [_claim(f"{doc.id}#0", doc.text, doc) for doc in docs]


def _ds_em_claims() -> list[Claim]:
    """4 day-windows × 4 heterogeneous-prior sources with majority consensus.

    Majority covers bullish / bearish / neutral across windows so Dawid-Skene
    estimates r=1.0 for consensus sources (lifting the 0.35 social prior) and
    r=0.0 for the persistent dissenter (clamped back to its prior).
    """
    specs = (
        ("social", "social-alice"),
        ("news", "news-bob"),
        ("onchain", "chain-carol"),
        ("regulatory", "reg-dave"),
    )
    pattern = (
        ("bullish", "bullish", "bullish", "bearish"),
        ("bearish", "bearish", "bearish", "bullish"),
        ("neutral", "neutral", "neutral", "bullish"),
        ("bullish", "bullish", "bullish", "bullish"),
    )
    claims: list[Claim] = []
    for window, labels in enumerate(pattern):
        for idx, ((kind, source), label) in enumerate(zip(specs, labels, strict=True)):
            ts = 86400.0 * (10 + window) + 60.0 * idx
            doc = _doc(f"ds-w{window}-s{idx}", kind, source, f"BTC day {window} observation {idx}", ts)
            claims.append(_claim(f"{doc.id}#0", doc.text, doc, direction=label))
    return claims


def _cases() -> list[KernelCase]:
    support_claims = _support_claims()
    contra_docs = [
        _doc("d1", "news", "Reuters", "BTC ETF inflows expanded demand improved", 900.0),
        _doc("d2", "onchain", "Glassnode", "BTC exchange reserves fell demand improved", 910.0),
        _doc("d3", "regulatory", "SEC", "BTC ETF inflows stalled demand weakened", 920.0),
        _doc("d4", "social", "anon", "BTC ETF demand dump incoming sell pressure", 930.0),
    ]
    manip_docs = [
        _doc("m1", "social", "shill_acct", "BTC to the moon shill pump now", 950.0),
        _doc("m2", "social", "zh_acct", "BTC 暴漲 翻倍 穩賺 快上車", 960.0),
        _doc("m3", "news", "Reuters", "分析師指出 BTC 不會暴漲", 970.0),
    ]
    pit_now = 100_000.0
    pit_docs = [
        _doc("p0", "news", "src-fresh", "BTC fresh observation", pit_now),
        _doc("p1", "news", "src-half", "BTC one half-life old", pit_now - 12.0 * 3600.0),
        _doc("p2", "news", "src-two-half", "BTC two half-lives old", pit_now - 24.0 * 3600.0),
        _doc("p3", "news", "src-future", "BTC future timestamp", pit_now + 3600.0),
        _doc("p4", "news", "src-unknown", "BTC unknown timestamp", 0.0),
    ]
    iso_docs = [
        _doc("i1", "news", "iso-news", "BTC ETF inflows expanded", 950.0),
        _doc("i2", "onchain", "iso-chain", "BTC reserves declined", 960.0),
    ]
    coord_docs = [
        _doc(
            f"c{i}",
            "social",
            f"coord-{i}",
            "BTC breakout imminent buy now heavy accumulation",
            990.0 + i,
        )
        for i in range(3)
    ]
    return [
        KernelCase(
            "support",
            "Four diverse high-trust sources with static priors (dynamic_reputation=False)",
            support_claims,
            stance_fn=_entailment,
            dynamic_reputation=False,
        ),
        KernelCase(
            "contradiction",
            "Neutral-direction opposing claims pass overlap/direction gates into stance contradiction",
            [
                _claim("c1", contra_docs[0].text, contra_docs[0], direction="bullish"),
                _claim("c2", contra_docs[1].text, contra_docs[1], direction="bullish"),
                _claim("c3", contra_docs[2].text, contra_docs[2], direction="neutral"),
                _claim("c4", contra_docs[3].text, contra_docs[3], ctype="opinion", direction="neutral"),
            ],
            resolved_direction="bearish",
            stance_fn=_contradiction_guard,
        ),
        KernelCase(
            "abstain",
            "Single low-reputation manipulated social claim → abstain",
            [
                _claim(
                    "a1",
                    "BTC pump shill",
                    _doc("a1", "social", "anon", "BTC pump shill", 900.0),
                    ctype="opinion",
                )
            ],
            stance_fn=_neutral,
        ),
        KernelCase(
            "low_confidence",
            "Two corroborating news sources at 12h half-life → calibrated in [0.35, 0.5)",
            [
                _claim(
                    "lc1",
                    "BTC signal 0",
                    _doc("lc1", "news", "src0", "BTC signal 0", 100_000.0 - 12.0 * 3600.0),
                ),
                _claim(
                    "lc2",
                    "BTC signal 1",
                    _doc("lc2", "news", "src1", "BTC signal 1", 100_000.0 - 12.0 * 3600.0),
                ),
            ],
            pit_epoch=100_000.0,
            query="BTC",
            stance_fn=_neutral,
        ),
        KernelCase(
            "sparse_empty",
            "Empty claim set → zero confidence, abstain",
            [],
            stance_fn=_neutral,
        ),
        KernelCase(
            "manipulation",
            "Manipulation keyword penalties, negation guard, and trust floor clamp",
            [
                _claim("m1#0", manip_docs[0].text, manip_docs[0], ctype="opinion"),
                _claim("m2#0", manip_docs[1].text, manip_docs[1], ctype="opinion"),
                _claim("m3#0", manip_docs[2].text, manip_docs[2], direction="neutral"),
            ],
            stance_fn=_neutral,
        ),
        KernelCase(
            "pit_boundary",
            "PIT recency: fresh=1.0, 12h=0.5, 24h=0.25, future=0.5, ts=0 → 0.5",
            [_claim(f"{doc.id}#0", doc.text, doc) for doc in pit_docs],
            pit_epoch=pit_now,
            query="BTC",
            stance_fn=_neutral,
        ),
        KernelCase(
            "dynamic_reputation_entailment",
            "Entailment-verified cross-source agreement boosts dynamic reputation",
            support_claims,
            stance_fn=_entailment,
            dynamic_reputation=True,
        ),
        KernelCase(
            "ds_em_offline",
            "Offline 4-window heterogeneous-prior consensus lifts social prior via Dawid-Skene EM",
            _ds_em_claims(),
            pit_epoch=86400.0 * 14,
            query="BTC",
            stance_fn=_neutral,
            offline=True,
        ),
        KernelCase(
            "isotonic_calibration",
            "Explicit isotonic-v1 calibration table resolved before run_kernel()",
            [_claim(f"{doc.id}#0", doc.text, doc) for doc in iso_docs],
            query="BTC",
            stance_fn=_entailment,
            calibration_model_version=ISOTONIC_VERSION,
            calibration_table=((0.0, 0.05), (0.5, 0.4), (1.0, 0.95)),
        ),
        KernelCase(
            "coordination_info_flags",
            "≥3 social sources with Jaccard ≥ 0.8 emit informational flags without penalty",
            [
                _claim(f"{doc.id}#0", doc.text, doc, ctype="opinion")
                for doc in coord_docs
            ],
            query="BTC",
            stance_fn=_neutral,
        ),
        KernelCase(
            "unresolved_compat",
            "Resolution-absent compatibility path uses static priors and infers direction",
            support_claims[:3],
            unresolved=True,
        ),
    ]


def _build_input(case: KernelCase) -> KernelInput:
    if case.unresolved:
        return to_unresolved_kernel_input(
            case.claims,
            pit_epoch=case.pit_epoch,
            coin=case.coin,
            query=case.query,
        )
    if case.dynamic_reputation:
        inp = to_resolved_kernel_input(
            case.claims,
            pit_epoch=case.pit_epoch,
            coin=case.coin,
            query=case.query,
            direction=_direction(case.resolved_direction),
            stance_fn=case.stance_fn,
            offline=case.offline,
        )
    else:
        resolution = resolve_kernel_run_resolution(
            case.claims,
            case.pit_epoch,
            resolved_direction=case.resolved_direction,
            stance_fn=case.stance_fn,
            dynamic_reputation=False,
            offline=case.offline,
        )
        inp = KernelInput(
            claims=tuple(to_kernel_claim(claim) for claim in case.claims),
            pit_epoch=float(case.pit_epoch),
            coin=case.coin,
            query=case.query,
            resolution=resolution,
        )
    if case.calibration_model_version == FIXED_HEURISTIC_VERSION:
        return inp
    assert inp.resolution is not None
    resolution = KernelRunResolution(
        claim_resolutions=inp.resolution.claim_resolutions,
        score_weights=inp.resolution.score_weights,
        reputations=inp.resolution.reputations,
        half_lives=inp.resolution.half_lives,
        calibration_model_version=case.calibration_model_version,
        calibration_table=case.calibration_table,
        resolved_direction=inp.resolution.resolved_direction,
    )
    return KernelInput(
        claims=inp.claims,
        pit_epoch=inp.pit_epoch,
        coin=inp.coin,
        query=inp.query,
        resolution=resolution,
    )


def _enable_app_isotonic_cache(monkeypatch: pytest.MonkeyPatch, case: KernelCase) -> None:
    """Configure the app calibration cache so legacy aggregate & run_authoritative_judgment
    resolve the exact same isotonic table as the explicit golden vector."""
    monkeypatch.setenv("TRUSTFORGE_ENABLE_CALIBRATION_MODEL", "1")
    monkeypatch.setitem(
        legacy_scoring._CALIBRATION_MODEL_CACHE,
        "model",
        [{"confidence": x, "calibrated": y} for x, y in case.calibration_table],
    )


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _float_bytes(value: float) -> bytes:
    return struct.pack("!d", value)


def _generate_fixtures() -> None:
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    expected_names = {f"{case.case_id}.json" for case in _cases()}
    for stale in FIXTURE_DIR.glob("*.json"):
        if stale.name not in expected_names:
            stale.unlink()
    for case in _cases():
        kernel_input = _build_input(case)
        output = run_kernel(kernel_input)
        payload = {
            "case_id": case.case_id,
            "description": case.description,
            "input": kernel_input_to_dict(kernel_input),
            "expected_output": kernel_output_to_dict(output),
        }
        path = FIXTURE_DIR / f"{case.case_id}.json"
        # Canonical single-line strict JSON (same convention as
        # tests/fixtures/release_evidence_action_v4_golden.json).
        path.write_text(
            json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n",
            encoding="utf-8",
        )


def _load_vectors() -> list[dict[str, Any]]:
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(FIXTURE_DIR.glob("*.json"))
    ]


# ---------------------------------------------------------------------------
# 1. Exclusive app → core entry boundary (AST guard)
# ---------------------------------------------------------------------------


_CORE_INTERNAL_MODULES = frozenset(
    {
        "trustforge_core.scoring",
        "trustforge_core.aggregation",
        "trustforge_core.corroboration",
        "trustforge_core.pure_scoring",
    }
)
_TRUST_PACKAGE = "trustforge.trust"
_LEGACY_FACADE_MODULE = "trustforge.trust.kernel"
_APP_SCORING_MODULE = "trustforge.trust.scoring"
_CORE_FORBIDDEN_SYMBOLS = frozenset(
    {
        "score",
        "aggregate",
        "score_claim",
        "aggregate_scored_claims",
        "resolve_kernel_run_resolution",
        "corroborate",
        "evidence_strength",
        "manipulation_penalty",
        "manipulation_hits",
        "manipulation_flags",
        "recency_decay",
        "source_reputation",
        "reputation_floor",
        "corroboration_score",
        "stable_sigmoid",
        "interpolate_calibration",
        "classify_decision_state",
    }
)
_APP_FORBIDDEN_CALLS = _CORE_FORBIDDEN_SYMBOLS | {
    "_corroboration",
    "_corroboration_detail",
    "_iterate_source_reputation",
}
_FORBIDDEN_DYNAMIC_NAMES = _APP_FORBIDDEN_CALLS | {"scoring", "kernel"}
# claim_adapter is the sole app seam allowed to re-export Step 1 / stance / DTOs.
_CLAIM_ADAPTER_ALLOWED_SCORING_EXPORTS = frozenset(
    {
        "Claim",
        "ScoredClaim",
        "TrustedBrief",
        "KIND_REPUTATION",
        "DEFAULT_STANCE_PAIR_BUDGET",
        "build_stance_fn",
        "extract_claims",
    }
)
_MODULE_LIKE_PARAM_NAMES = frozenset({"module", "mod", "pkg", "package", "scoring", "kernel"})


def _resolve_from_module(module_name: str, node: ast.ImportFrom) -> str:
    if node.level == 0:
        return node.module or ""
    parts = module_name.split(".")[:-1]
    if node.level > len(parts):
        return ""
    base = parts[: len(parts) - node.level + 1]
    if node.module:
        base.extend(node.module.split("."))
    return ".".join(base)


def _is_within(module: str, root: str) -> bool:
    return module == root or module.startswith(root + ".")


def _is_forbidden_module_target(module: str) -> bool:
    if module == _TRUST_PACKAGE or _is_within(module, _APP_SCORING_MODULE):
        return True
    if _is_within(module, _LEGACY_FACADE_MODULE):
        return True
    if any(_is_within(module, internal) for internal in _CORE_INTERNAL_MODULES):
        return True
    return (
        module.startswith("trustforge_core.")
        and module.removeprefix("trustforge_core.") in _CORE_FORBIDDEN_SYMBOLS
    )


def _static_string(node: ast.AST) -> str | None:
    """Evaluate exact string constants and constant ``+`` concatenations."""
    if isinstance(node, ast.Constant) and type(node.value) is str:
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _static_string(node.left)
        right = _static_string(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _string_fragments(node: ast.AST) -> list[str]:
    """Collect constant string fragments from dynamic concat / f-string paths."""
    if isinstance(node, ast.Constant) and type(node.value) is str:
        return [node.value]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _string_fragments(node.left) + _string_fragments(node.right)
    if isinstance(node, ast.JoinedStr):
        return [
            part.value
            for part in node.values
            if isinstance(part, ast.Constant) and type(part.value) is str
        ]
    return []


def _is_sys_modules(expr: ast.AST) -> bool:
    return (
        isinstance(expr, ast.Attribute)
        and expr.attr == "modules"
        and isinstance(expr.value, ast.Name)
        and expr.value.id == "sys"
    )


def _find_boundary_violations(
    source: str, *, module_name: str, allow_claim_adapter_seam: bool = False
) -> list[str]:
    tree = ast.parse(source, filename=module_name)
    violations: list[str] = []
    module_bindings: dict[str, str] = {}
    import_module_names = {"import_module"}
    importlib_names = {"importlib"}

    for stmt in ast.walk(tree):
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound = alias.asname or alias.name.split(".")[0]
                module_bindings[bound] = alias.name if alias.asname else alias.name.split(".")[0]
                if alias.name == "importlib":
                    importlib_names.add(bound)
        elif isinstance(stmt, ast.ImportFrom):
            resolved = _resolve_from_module(module_name, stmt)
            if resolved == "importlib":
                for alias in stmt.names:
                    if alias.name == "import_module":
                        import_module_names.add(alias.asname or alias.name)
            for alias in stmt.names:
                if alias.name in {
                    "trust",
                    "trustforge",
                    "trustforge_core",
                    "scoring",
                    "kernel",
                    "claim_adapter",
                    "orchestrator",
                }:
                    bound = alias.asname or alias.name
                    module_bindings[bound] = f"{resolved}.{alias.name}" if resolved else alias.name
        elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            value = stmt.value
            if (
                isinstance(value, ast.Subscript)
                and _is_sys_modules(value.value)
                and isinstance(value.slice, ast.Constant)
                and type(value.slice.value) is str
            ):
                module_bindings[stmt.targets[0].id] = value.slice.value
            elif isinstance(value, ast.Call) and (
                (isinstance(value.func, ast.Name) and value.func.id in {"__import__", *import_module_names})
                or (isinstance(value.func, ast.Attribute) and value.func.attr == "import_module")
            ):
                module_bindings[stmt.targets[0].id] = (
                    _static_string(value.args[0]) if value.args else None
                ) or "<dynamic_module>"

    def dotted_name(expr: ast.AST) -> str | None:
        if isinstance(expr, ast.Name):
            return module_bindings.get(expr.id)
        if isinstance(expr, ast.Attribute):
            base = dotted_name(expr.value)
            return f"{base}.{expr.attr}" if base else None
        if isinstance(expr, ast.Call) and expr.args:
            if isinstance(expr.func, ast.Name) and (
                expr.func.id == "__import__" or expr.func.id in import_module_names
            ):
                return _static_string(expr.args[0])
            if isinstance(expr.func, ast.Attribute) and expr.func.attr == "import_module":
                return _static_string(expr.args[0])
        return None

    def is_module_like(expr: ast.AST) -> bool:
        if dotted_name(expr) is not None:
            return True
        if isinstance(expr, ast.Name):
            return expr.id in _MODULE_LIKE_PARAM_NAMES or expr.id.endswith(
                ("_mod", "_module", "_pkg")
            )
        if isinstance(expr, ast.Subscript) and _is_sys_modules(expr.value):
            return True
        if isinstance(expr, ast.Call):
            if isinstance(expr.func, ast.Name) and (
                expr.func.id == "__import__" or expr.func.id in import_module_names
            ):
                return True
            if isinstance(expr.func, ast.Attribute) and expr.func.attr == "import_module":
                return True
        return False

    def check_module(module: str, lineno: int, *, symbol: str | None = None) -> None:
        if module == _TRUST_PACKAGE and symbol in {None, "trust"}:
            violations.append(f"line {lineno}: forbidden ancestor package import {module}")
        elif _is_within(module, _APP_SCORING_MODULE):
            if (
                allow_claim_adapter_seam
                and symbol is not None
                and module == f"{_APP_SCORING_MODULE}.{symbol}"
                and symbol in _CLAIM_ADAPTER_ALLOWED_SCORING_EXPORTS
            ):
                return
            violations.append(f"line {lineno}: forbidden app scoring import {module}")
        elif _is_within(module, _LEGACY_FACADE_MODULE):
            violations.append(f"line {lineno}: legacy v1 facade import {module}")
        elif any(_is_within(module, internal) for internal in _CORE_INTERNAL_MODULES):
            violations.append(f"line {lineno}: core internal import {module}")
        elif (
            module.startswith("trustforge_core.")
            and module.removeprefix("trustforge_core.") in _CORE_FORBIDDEN_SYMBOLS
        ):
            violations.append(f"line {lineno}: core scoring symbol import {module}")

    def check_dynamic_import(lineno: int, name_arg: ast.AST | None) -> None:
        if name_arg is None:
            return
        static_target = _static_string(name_arg)
        if static_target is not None:
            if static_target.startswith("."):
                level = len(static_target) - len(static_target.lstrip("."))
                parts = module_name.split(".")[:-1]
                if level <= len(parts):
                    base = parts[: len(parts) - level + 1]
                    rest = static_target[level:]
                    if rest:
                        base.extend(rest.split("."))
                    static_target = ".".join(base)
            if _is_forbidden_module_target(static_target):
                violations.append(f"line {lineno}: forbidden dynamic import {static_target}")
            return
        joined = "".join(_string_fragments(name_arg))
        if any(
            marker in joined
            for marker in (
                "trustforge.trust",
                "trustforge.",
                "trustforge_core.",
            )
        ):
            violations.append(f"line {lineno}: forbidden dynamic import expression")

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            resolved = _resolve_from_module(module_name, node)
            if resolved != _TRUST_PACKAGE and not (
                allow_claim_adapter_seam and resolved == _APP_SCORING_MODULE
            ):
                check_module(resolved, node.lineno)
            for alias in node.names:
                if alias.name == "*":
                    violations.append(f"line {node.lineno}: forbidden wildcard import from {resolved}")
                else:
                    check_module(f"{resolved}.{alias.name}", node.lineno, symbol=alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                check_module(alias.name, node.lineno)
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                name = func.id
                if name in _APP_FORBIDDEN_CALLS or name.startswith("_core_"):
                    violations.append(f"line {node.lineno}: forbidden call {name}()")
                elif name == "getattr" and len(node.args) >= 2:
                    target, name_arg = node.args[0], node.args[1]
                    static_attr = _static_string(name_arg)
                    target_module = dotted_name(target)
                    if static_attr is not None:
                        if static_attr in _FORBIDDEN_DYNAMIC_NAMES or static_attr.startswith("_core_"):
                            violations.append(
                                f"line {node.lineno}: forbidden getattr symbol {static_attr!r}"
                            )
                        elif static_attr == "__dict__" and is_module_like(target):
                            violations.append(
                                f"line {node.lineno}: forbidden module __dict__ access via getattr"
                            )
                        elif target_module and _is_forbidden_module_target(
                            f"{target_module}.{static_attr}"
                        ):
                            violations.append(
                                f"line {node.lineno}: forbidden getattr module {target_module}.{static_attr}"
                            )
                    elif is_module_like(target):
                        violations.append(
                            f"line {node.lineno}: forbidden dynamic getattr on module/package"
                        )
                elif name == "vars" and len(node.args) == 1 and is_module_like(node.args[0]):
                    violations.append(f"line {node.lineno}: forbidden vars() on module/package")
                elif name == "__import__" or name in import_module_names:
                    check_dynamic_import(node.lineno, node.args[0] if node.args else None)
            elif isinstance(func, ast.Attribute):
                attr = func.attr
                if attr in _APP_FORBIDDEN_CALLS or attr.startswith("_core_"):
                    violations.append(f"line {node.lineno}: forbidden call .{attr}()")
                elif (
                    attr == "import_module"
                    and isinstance(func.value, ast.Name)
                    and func.value.id in importlib_names
                ):
                    check_dynamic_import(node.lineno, node.args[0] if node.args else None)
        elif isinstance(node, ast.Attribute):
            if node.attr in _APP_FORBIDDEN_CALLS or node.attr.startswith("_core_"):
                violations.append(f"line {node.lineno}: forbidden attribute .{node.attr}")
            elif node.attr == "__dict__" and is_module_like(node.value):
                violations.append(f"line {node.lineno}: forbidden module __dict__ access")
    return violations


@pytest.mark.parametrize(
    ("relative", "module_name", "allow_seam"),
    (
        ("src/trustforge/agent/orchestrator.py", "trustforge.agent.orchestrator", False),
        ("src/trustforge/pipeline.py", "trustforge.pipeline", False),
        ("src/trustforge/analysis_flow.py", "trustforge.analysis_flow", False),
        ("src/trustforge/manual_service.py", "trustforge.manual_service", False),
        ("src/trustforge/agent/claim_adapter.py", "trustforge.agent.claim_adapter", True),
    ),
)
def test_app_entrypoints_never_import_trust_scoring_or_core_internals(
    relative: str, module_name: str, allow_seam: bool
) -> None:
    violations = _find_boundary_violations(
        (ROOT / relative).read_text(encoding="utf-8"),
        module_name=module_name,
        allow_claim_adapter_seam=allow_seam,
    )
    assert violations == [], f"{relative} bypasses exclusive run_kernel() entry:\n" + "\n".join(
        violations
    )


@pytest.mark.parametrize(
    "snippet",
    (
        "from trustforge.trust import scoring\n",
        "from trustforge.trust import scoring as s\n",
        "from ..trust import scoring\n",
        "from ..trust.scoring import score as s\n",
        "from trustforge.trust.kernel import run_kernel\n",
        "from trustforge.trust import kernel as legacy_kernel\n",
        "from trustforge_core import score_claim\n",
        "from trustforge_core import aggregate_scored_claims as agg\n",
        "import trustforge_core.scoring as cs\n",
        "import trustforge_core.aggregation\n",
        "import trustforge_core.corroboration\n",
        "import trustforge_core.pure_scoring as ps\n",
        "from trustforge_core.pure_scoring import compute_consensus_weight\n",
        "def f(_core_score):\n    return _core_score()\n",
        "def f(core):\n    return core._core_aggregate([])\n",
        "def f(scoring):\n    return scoring.score([], 0.0)\n",
        # Ancestor package & wildcard imports
        "from trustforge import trust\n",
        "import trustforge.trust\n",
        "import trustforge.trust as t\n",
        "from ..trust import *\n",
        "from trustforge.trust.scoring import *\n",
        "from trustforge_core import *\n",
        # getattr static / concatenated / dynamic module access
        "import trustforge_core as tc\ngetattr(tc, 'score_claim')\n",
        "import trustforge.trust as t\ngetattr(t, 'scoring')\n",
        "import trustforge as tf\ngetattr(tf, 'trust')\n",
        "import trustforge_core as tc\ngetattr(tc, 'score_' + 'claim')\n",
        "import trustforge_core as tc\nattr = 'score_claim'\ngetattr(tc, attr)\n",
        "def f(module, attr):\n    return getattr(module, attr)\n",
        "import sys\nmod = sys.modules['trustforge.trust.scoring']\ngetattr(mod, 'run')\n",
        # Dynamic imports / reflection over module namespaces
        "__import__('trustforge.trust.kernel')\n",
        "__import__('trustforge.' + 'trust.' + suffix)\n",
        "import importlib\nimportlib.import_module('trustforge.trust.scoring')\n",
        "from importlib import import_module as im\nim('trustforge.trust.' + part)\n",
        "import importlib as il\nil.import_module(f'trustforge_core.{name}')\n",
        "import trustforge_core as tc\nvars(tc)\n",
        "import trustforge_core as tc\ntc.__dict__\n",
        "import trustforge_core as tc\ngetattr(tc, '__dict__')\n",
    ),
)
def test_ast_guard_catches_bypass_variants(snippet: str) -> None:
    assert _find_boundary_violations(snippet, module_name="trustforge.agent.orchestrator")
    assert _find_boundary_violations(
        snippet,
        module_name="trustforge.agent.claim_adapter",
        allow_claim_adapter_seam=True,
    )


def test_ast_guard_allows_public_kernel_and_claim_adapter_seam() -> None:
    clean_orchestrator = (
        "from trustforge_core import KernelInput, run_kernel\n"
        "from trustforge_core.source_identity import canonical_source\n"
        "from .claim_adapter import extract_claims, build_stance_fn\n"
        "from .authoritative_kernel_mapper import run_authoritative_judgment\n"
    )
    assert _find_boundary_violations(clean_orchestrator, module_name="trustforge.agent.orchestrator") == []
    clean_adapter = (
        "from ..trust.scoring import Claim, ScoredClaim, TrustedBrief, KIND_REPUTATION\n"
        "from ..trust.scoring import build_stance_fn as _build_stance_fn\n"
        "from ..trust.scoring import extract_claims as _extract_claims\n"
    )
    assert (
        _find_boundary_violations(
            clean_adapter,
            module_name="trustforge.agent.claim_adapter",
            allow_claim_adapter_seam=True,
        )
        == []
    )
    # The adapter seam must still reject re-exporting core scoring functions.
    assert _find_boundary_violations(
        "from ..trust.scoring import score\n",
        module_name="trustforge.agent.claim_adapter",
        allow_claim_adapter_seam=True,
    )
    clean_reflection = (
        "import importlib\n"
        "from trustforge import schema\n"
        "from ..trust.insights import detect_insights\n"
        "importlib.import_module('.claim_adapter', package=__package__)\n"
        "def f(client, attr):\n"
        "    return getattr(client, attr)\n"
        "def g(self, stage, policy):\n"
        "    return getattr(self, f'_stage_{stage}'), getattr(policy, '__dict__', {})\n"
    )
    assert _find_boundary_violations(clean_reflection, module_name="trustforge.agent.orchestrator") == []


def test_orchestrator_delegates_to_single_authoritative_kernel_call(monkeypatch) -> None:
    calls: list[KernelInput] = []
    real_run_kernel = kernel_mapper.run_kernel

    def spy(inp: KernelInput):
        calls.append(inp)
        return real_run_kernel(inp)

    monkeypatch.setattr(kernel_mapper, "run_kernel", spy)
    claims = _support_claims()
    output, scored, brief, judgment = run_authoritative_judgment(
        claims,
        pit_epoch=1000.0,
        coin="BTC",
        query="BTC outlook",
        direction=_direction("bullish"),
        stance_fn=_entailment,
    )
    assert len(calls) == 1
    assert calls[0].resolution is not None
    assert calls[0].contract_version == KERNEL_CONTRACT_VERSION
    assert judgment.confidence == output.confidence
    assert brief.calibrated_confidence == output.confidence
    assert len(scored) == len(claims)


def test_claim_adapter_preserves_step1_and_stance_seams() -> None:
    from trustforge.agent import claim_adapter

    docs = [_doc("d1", "news", "Reuters", "BTC rises 3%. Demand improves.", 100.0)]
    assert claim_adapter.extract_claims(docs) == legacy_scoring.extract_claims(docs)
    assert claim_adapter.build_stance_fn(None) is not None
    assert claim_adapter.KIND_REPUTATION is legacy_scoring.KIND_REPUTATION


# ---------------------------------------------------------------------------
# 2. Golden vectors: genuine branch coverage + exact byte equality
# ---------------------------------------------------------------------------


def test_golden_vectors_cover_all_required_branches() -> None:
    vectors = _load_vectors()
    assert {v["case_id"] for v in vectors} == REQUIRED_CASE_IDS
    by_id = {v["case_id"]: v["expected_output"] for v in vectors}

    # Static-prior baseline vs dynamic-reputation boost must be distinct.
    assert by_id["support"]["decision_state"] == "normal"
    assert by_id["support"]["abstain"] is False
    assert by_id["support"]["independent_sources"] == 4
    assert all(c["reputation_trace"] is None for c in by_id["support"]["scored_claims"])
    dyn_traces = [c["reputation_trace"] for c in by_id["dynamic_reputation_entailment"]["scored_claims"]]
    assert all(t is not None and t["mode"] == "entailment" and t["final"] != t["prior"] for t in dyn_traces)
    assert any(t["final"] > t["prior"] for t in dyn_traces)
    assert by_id["support"] != by_id["dynamic_reputation_entailment"]

    # Contradiction: opposing neutral-direction claims really reach stance_fn and
    # are excluded from corroboration while recorded in contradict_n.
    contra = by_id["contradiction"]
    assert contra["contrarian"]
    assert contra["direction"] == "bearish"
    contra_traces = [c["reputation_trace"] for c in contra["scored_claims"]]
    assert any(t["contradict_n"] >= 1 for t in contra_traces)
    contra_by_id = {c["claim"]["id"]: c for c in contra["scored_claims"]}
    assert dict(contra_by_id["c3"]["components"])["corroboration"] == 0.0
    assert contra_by_id["c1"]["reputation_trace"]["contradict_n"] >= 1

    assert by_id["abstain"]["decision_state"] == "abstain"
    assert by_id["abstain"]["abstain"] is True
    assert "low_calibrated_confidence" in by_id["abstain"]["reason_codes"]

    assert by_id["low_confidence"]["decision_state"] == "low_confidence"
    assert by_id["low_confidence"]["abstain"] is False
    assert by_id["low_confidence"]["reason_codes"] == ["below_normal_confidence"]
    assert 0.35 <= by_id["low_confidence"]["confidence"] < 0.5

    assert by_id["sparse_empty"]["supporting_count"] == 0
    assert by_id["sparse_empty"]["trust_score"] == 0.0
    assert by_id["sparse_empty"]["abstain"] is True

    manip_claims = {c["claim"]["id"]: c for c in by_id["manipulation"]["scored_claims"]}
    assert manip_claims["m1#0"]["manip_flags"] == ["to the moon", "shill", "pump"]
    assert manip_claims["m2#0"]["manip_flags"] == ["暴漲", "翻倍", "穩賺", "快上車"]
    assert manip_claims["m3#0"]["manip_flags"] == []  # negated 「不會暴漲」 guard
    assert manip_claims["m1#0"]["trust"] == 0.0

    pit_recency = {
        c["claim"]["id"]: dict(c["components"])["recency"]
        for c in by_id["pit_boundary"]["scored_claims"]
    }
    assert pit_recency["p0#0"] == 1.0
    assert pit_recency["p1#0"] == 0.5
    assert pit_recency["p2#0"] == 0.25
    assert pit_recency["p3#0"] == 0.5  # future timestamp → neutral, never full score
    assert pit_recency["p4#0"] == 0.5  # unknown ts=0 → neutral

    # Dawid-Skene offline: multi-window heterogeneous priors, consensus uplift,
    # and >1 bounded reputation iteration.
    ds_traces = [c["reputation_trace"] for c in by_id["ds_em_offline"]["scored_claims"]]
    assert all(t["mode"] == "ds_em" for t in ds_traces)
    assert len({t["prior"] for t in ds_traces}) >= 3  # heterogeneous priors
    assert any(t["final"] > t["prior"] for t in ds_traces)
    assert any(t["iterations_run"] > 1 for t in ds_traces)

    assert by_id["coordination_info_flags"]["scored_claims"][0]["info_flags"]
    assert all(
        dict(c["components"])["manipulation"] == 0.0
        for c in by_id["coordination_info_flags"]["scored_claims"]
    )

    assert by_id["unresolved_compat"]["direction"] == "偏多"


def test_contradiction_vector_invokes_stance_and_records_contradicting_sources() -> None:
    case = next(c for c in _cases() if c.case_id == "contradiction")
    labels: list[str] = []

    def recording_stance(a: str, b: str) -> str:
        label = case.stance_fn(a, b)  # type: ignore[misc]
        labels.append(label)
        return label

    kernel_input = to_resolved_kernel_input(
        case.claims,
        pit_epoch=case.pit_epoch,
        coin=case.coin,
        query=case.query,
        direction=_direction(case.resolved_direction),
        stance_fn=recording_stance,
    )
    assert labels.count("contradiction") >= 2, "stance_fn must actually classify contradictions"
    assert kernel_input.resolution is not None
    c1_resolution = kernel_input.resolution.claim_resolutions[0]
    assert "sec-gov" not in c1_resolution.independent_sources
    assert "anon" not in c1_resolution.independent_sources
    assert c1_resolution.reputation_trace is not None
    assert c1_resolution.reputation_trace.contradict_n >= 1


def test_isotonic_calibration_matches_independent_interpolation_and_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = next(c for c in _cases() if c.case_id == "isotonic_calibration")
    kernel_input = _build_input(case)
    assert kernel_input.resolution is not None
    assert kernel_input.resolution.calibration_model_version == "isotonic-v1"
    assert kernel_input.resolution.calibration_table == ((0.0, 0.05), (0.5, 0.4), (1.0, 0.95))

    output = run_kernel(kernel_input)
    # Independent semantic calculation (no core aggregation/interpolation calls):
    # strength = 0.35*trust + 0.30*indep + 0.15*diversity + 0.20*dominance.
    n_indep = len({canonical_source(sc.claim.document.source) for sc in output.supporting})
    n_kinds = len({sc.claim.document.kind for sc in output.supporting})
    n_contra = len({canonical_source(sc.claim.document.source) for sc in output.contrarian})
    indep_factor = max(0.0, min((n_indep - 1) / 3.0, 1.0))
    diversity_factor = max(0.0, min((n_kinds - 1) / 2.0, 1.0))
    dominance = n_indep / (n_indep + n_contra) if (n_indep + n_contra) else 0.0
    strength = (
        0.35 * output.trust_score
        + 0.30 * indep_factor
        + 0.15 * diversity_factor
        + 0.20 * dominance
    )
    if strength <= 0.5:
        expected_confidence = round(0.05 + (strength / 0.5) * (0.40 - 0.05), 4)
    else:
        expected_confidence = round(0.40 + ((strength - 0.5) / 0.5) * (0.95 - 0.40), 4)
    assert output.confidence == expected_confidence

    # Fixed heuristic on the same claims yields a different calibrated value.
    fixed_confidence = aggregate(score(case.claims, now=case.pit_epoch, stance_fn=_entailment), case.query, coin=case.coin).calibrated_confidence
    assert output.confidence != fixed_confidence

    # End-to-end app facade + KernelJudgment projection with the same isotonic table.
    _enable_app_isotonic_cache(monkeypatch, case)
    _, _, projected_brief, judgment = run_authoritative_judgment(
        case.claims,
        pit_epoch=case.pit_epoch,
        coin=case.coin,
        query=case.query,
        direction=_direction(case.resolved_direction),
        stance_fn=case.stance_fn,
    )
    assert _float_bytes(judgment.confidence) == _float_bytes(output.confidence)
    assert _float_bytes(projected_brief.calibrated_confidence) == _float_bytes(output.confidence)
    assert judgment.decision_state == output.decision_state
    assert judgment.abstain == output.abstain
    direct_projection = project(output, coin=case.coin)
    assert _float_bytes(direct_projection.confidence) == _float_bytes(expected_confidence)


@pytest.mark.parametrize("vector", _load_vectors(), ids=lambda v: v["case_id"])
def test_golden_vector_matches_exact_bytes_and_roundtrips(vector: dict[str, Any]) -> None:
    kernel_input = kernel_input_from_dict(vector["input"])
    assert _canonical_bytes(kernel_input_to_dict(kernel_input)) == _canonical_bytes(
        vector["input"]
    )
    output = run_kernel(kernel_input)
    actual_bytes = _canonical_bytes(kernel_output_to_dict(output))
    expected_bytes = _canonical_bytes(vector["expected_output"])
    assert actual_bytes == expected_bytes
    assert run_golden_vector(vector) == vector["expected_output"]


# ---------------------------------------------------------------------------
# 3. Old vs new scoring path: zero behaviour drift
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "case",
    [case for case in _cases() if not case.unresolved],
    ids=lambda c: c.case_id,
)
def test_old_vs_new_scoring_path_produces_identical_results(
    case: KernelCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    if case.calibration_model_version == ISOTONIC_VERSION:
        _enable_app_isotonic_cache(monkeypatch, case)

    # Old path: app scoring facade (score + aggregate).
    legacy_scored = score(
        case.claims,
        now=case.pit_epoch,
        stance_fn=case.stance_fn,
        dynamic_reputation=case.dynamic_reputation,
        offline=case.offline,
    )
    legacy_brief = aggregate(
        legacy_scored,
        case.query,
        coin=case.coin,
    )

    # New path: app normalization → trustforge_core.run_kernel().
    kernel_input = _build_input(case)
    output = run_kernel(kernel_input)

    assert _float_bytes(output.trust_score) == _float_bytes(legacy_brief.confidence)
    assert _float_bytes(output.confidence) == _float_bytes(legacy_brief.calibrated_confidence)
    assert [sc.claim.id for sc in output.supporting] == [
        sc.claim.id for sc in legacy_brief.supporting
    ]
    assert [sc.claim.id for sc in output.contrarian] == [
        sc.claim.id for sc in legacy_brief.contrarian
    ]
    assert len(output.scored_claims) == len(legacy_scored)
    for core_sc, legacy_sc in zip(output.scored_claims, legacy_scored, strict=True):
        assert core_sc.claim.id == legacy_sc.claim.id
        assert _float_bytes(core_sc.trust) == _float_bytes(legacy_sc.trust)
        assert dict(core_sc.components) == legacy_sc.components
        assert list(core_sc.manip_flags) == legacy_sc.manip_flags
        assert list(core_sc.info_flags) == legacy_sc.info_flags
        if legacy_sc.reputation_trace is None:
            assert core_sc.reputation_trace is None
        else:
            assert core_sc.reputation_trace is not None
            assert core_sc.reputation_trace.source == legacy_sc.reputation_trace["source"]
            assert core_sc.reputation_trace.mode == legacy_sc.reputation_trace["mode"]
            assert core_sc.reputation_trace.agree_n == legacy_sc.reputation_trace["agree_n"]
            assert (
                core_sc.reputation_trace.contradict_n
                == legacy_sc.reputation_trace["contradict_n"]
            )
            assert (
                core_sc.reputation_trace.iterations_run
                == legacy_sc.reputation_trace["iterations_run"]
            )
            # Legacy score() rounds trace prior/final to 4 decimals for display;
            # resolved core keeps full precision while scoring with identical SR.
            assert round(core_sc.reputation_trace.prior, 4) == legacy_sc.reputation_trace["prior"]
            assert round(core_sc.reputation_trace.final, 4) == legacy_sc.reputation_trace["final"]

    # KernelJudgment projection consistency for every resolved vector.
    judgment = project(output, coin=case.coin)
    assert judgment.direction == output.direction
    assert judgment.abstain == output.abstain
    assert judgment.decision_state == output.decision_state
    assert _float_bytes(judgment.confidence) == _float_bytes(output.confidence)
    assert _float_bytes(judgment.raw_confidence) == _float_bytes(output.trust_score)

    if case.dynamic_reputation:
        _, projected_scored, projected_brief, facade_judgment = run_authoritative_judgment(
            case.claims,
            pit_epoch=case.pit_epoch,
            coin=case.coin,
            query=case.query,
            direction=_direction(case.resolved_direction),
            stance_fn=case.stance_fn,
            offline=case.offline,
        )
        assert facade_judgment.direction == output.direction
        assert facade_judgment.abstain == output.abstain
        assert facade_judgment.decision_state == output.decision_state
        assert _float_bytes(facade_judgment.confidence) == _float_bytes(output.confidence)
        assert _float_bytes(projected_brief.confidence) == _float_bytes(legacy_brief.confidence)
        assert _float_bytes(projected_brief.calibrated_confidence) == _float_bytes(
            legacy_brief.calibrated_confidence
        )
        assert {sc.claim.id for sc in projected_brief.supporting} == {
            sc.claim.id for sc in legacy_brief.supporting
        }
        assert {sc.claim.id for sc in projected_brief.contrarian} == {
            sc.claim.id for sc in legacy_brief.contrarian
        }
        for new_sc, old_sc in zip(projected_scored, legacy_scored, strict=True):
            assert _float_bytes(new_sc.trust) == _float_bytes(old_sc.trust)
            assert new_sc.components == old_sc.components
            assert new_sc.manip_flags == old_sc.manip_flags
            assert new_sc.info_flags == old_sc.info_flags


def test_manual_service_uses_run_kernel_with_identical_score_claim_results(monkeypatch) -> None:
    fixed_uuid = uuid.UUID("12345678-1234-5678-1234-567812345678")
    monkeypatch.setattr("trustforge.manual_service.uuid4", lambda: fixed_uuid)
    now = 1_700_000_000.0
    payload = {
        "coin": "BTC",
        "query": "manual parity",
        "claims": [
            {
                "text": "BTC development activity increased",
                "document": {
                    "kind": "news",
                    "source": "Publisher One",
                    "text": "Observed activity data",
                    "timestamp": "2023-11-14T21:00:00Z",
                    "url": "https://example.com/a",
                },
                "independent_sources": ["Publisher Two", "Publisher Three"],
            }
        ],
    }
    result = score_run(payload, now=now)
    from datetime import datetime, timezone

    doc_epoch = datetime(2023, 11, 14, 21, 0, tzinfo=timezone.utc).timestamp()
    claim = KernelClaim(
        f"{fixed_uuid}-c0",
        "BTC development activity increased",
        KernelDocument(
            f"{fixed_uuid}-d0",
            "news",
            "Publisher One",
            "Observed activity data",
            doc_epoch,
            "https://example.com/a",
        ),
    )
    expected = score_claim(
        claim,
        now=now,
        independent_sources=("publisher two", "publisher three"),
    )
    assert result["claims"] == [
        {
            "text": expected.claim.text,
            "trust": expected.trust,
            "components": dict(expected.components),
            "manip_flags": list(expected.manip_flags),
        }
    ]
    assert result["scoring_policy"] == {
        "version": "manual-fixed-v1",
        "weights": dict(DEFAULT_SCORE_WEIGHTS),
        "source_reputations": dict(DEFAULT_SOURCE_REPUTATIONS),
        "half_lives_hours": dict(DEFAULT_HALF_LIVES),
    }


# ---------------------------------------------------------------------------
# 4. Codec fail-closed contract + independent clean-subprocess execution
# ---------------------------------------------------------------------------


def _nested_list(depth: int) -> list[Any]:
    value: list[Any] = ["leaf"]
    for _ in range(depth):
        value = [value]
    return value


def _nested_tuple(depth: int) -> tuple[Any, ...]:
    value: tuple[Any, ...] = ("leaf",)
    for _ in range(depth):
        value = (value,)
    return value


def test_golden_codec_fails_closed_on_malformed_inputs() -> None:
    valid = _load_vectors()[0]["input"]
    for bad_epoch in (float("nan"), float("inf"), True, "1000", 10**100):
        bad = json.loads(json.dumps(valid))
        bad["pit_epoch"] = bad_epoch
        with pytest.raises(ValueError):
            kernel_input_from_dict(bad)

    extra_key = json.loads(json.dumps(valid))
    extra_key["unexpected"] = 1
    with pytest.raises(ValueError, match="unknown keys"):
        kernel_input_from_dict(extra_key)

    bad_version = json.loads(json.dumps(valid))
    bad_version["contract_version"] = "1.0.0"
    with pytest.raises(ValueError, match="contract version"):
        kernel_input_from_dict(bad_version)

    bad_tuple = json.loads(json.dumps(valid))
    bad_tuple["claims"] = tuple(bad_tuple["claims"])
    with pytest.raises(ValueError, match="exact list"):
        kernel_input_from_dict(bad_tuple)

    class EvilFloat(float):
        pass

    hostile = json.loads(json.dumps(valid))
    hostile["pit_epoch"] = EvilFloat(1000.0)
    with pytest.raises(ValueError):
        kernel_input_from_dict(hostile)

    stale_output = run_kernel(kernel_input_from_dict(valid))
    object.__setattr__(stale_output, "supporting_count", stale_output.supporting_count + 1)
    with pytest.raises(ValueError, match="supporting_count"):
        kernel_output_to_dict(stale_output)

    vector = _load_vectors()[0]
    tampered = json.loads(json.dumps(vector))
    tampered["expected_output"]["trust_score"] = 0.123456
    with pytest.raises(ValueError, match="golden vector output mismatch"):
        run_golden_vector(tampered)

    # int 1 must not silently compare equal to float 1.0 in strict JSON goldens.
    coerced = json.loads(json.dumps(vector))
    coerced["expected_output"]["scored_claims"][0]["components"][0][1] = 1
    with pytest.raises(ValueError, match="golden vector output mismatch"):
        run_golden_vector(coerced)


def test_golden_codec_enforces_depth_limit_without_recursion_error() -> None:
    valid = _load_vectors()[0]["input"]
    too_deep = json.loads(json.dumps(valid))
    too_deep["claims"][0]["document"]["metadata"] = [["nested", _nested_list(40)]]
    with pytest.raises(ValueError, match="nesting depth"):
        kernel_input_from_dict(too_deep)

    # Depth 40 tuple passes contracts.py validation (< Python recursion limit)
    # but must be rejected by kernel_input_to_dict's bounded serializer.
    clean_input = kernel_input_from_dict(valid)
    tampered_doc = clean_input.claims[0].document
    object.__setattr__(tampered_doc, "metadata", (("nested", _nested_tuple(40)),))
    with pytest.raises(ValueError, match="nesting depth"):
        kernel_input_to_dict(clean_input)

    deep_vector = _load_vectors()[0]
    deep_vector["expected_output"]["extra"] = _nested_list(40)
    with pytest.raises(ValueError, match="nesting depth"):
        run_golden_vector(deep_vector)


@pytest.mark.parametrize("case_id", ("abstain", "low_confidence"))
@pytest.mark.parametrize(
    ("levels", "accepted"),
    ((25, True), (26, False), (31, False), (32, False)),
)
def test_metadata_value_depth_alignment_between_codec_and_golden_runner(
    case_id: str, levels: int, accepted: bool
) -> None:
    """Metadata value starts at depth 7 in KernelOutput, so 32 - 7 = 25 nested
    list levels is the exact boundary shared by both codecs and run_golden_vector."""
    base = next(v for v in _load_vectors() if v["case_id"] == case_id)
    inp = json.loads(json.dumps(base["input"]))
    nested: Any = "leaf"
    for _ in range(levels):
        nested = [nested]
    for claim in inp["claims"]:
        claim["document"]["metadata"] = [["nested", nested]]

    if not accepted:
        with pytest.raises(ValueError, match="nesting depth"):
            kernel_input_from_dict(inp)
        with pytest.raises(ValueError, match="nesting depth"):
            run_golden_vector({"case_id": case_id, "input": inp, "expected_output": {}})
        return

    kernel_input = kernel_input_from_dict(inp)
    assert kernel_input_to_dict(kernel_input) == inp
    output = run_kernel(kernel_input)
    out_dict = kernel_output_to_dict(output)
    vector = {
        "case_id": case_id,
        "description": f"metadata depth {levels}",
        "input": inp,
        "expected_output": out_dict,
    }
    assert run_golden_vector(vector) == out_dict

    # Tampered output graph carrying one level deeper must fail in the codec too.
    bad_output = run_kernel(kernel_input_from_dict(base["input"]))
    deeper: Any = ("leaf",)
    for _ in range(levels + 1):
        deeper = (deeper,)
    object.__setattr__(bad_output.scored_claims[0].claim.document, "metadata", (("nested", deeper),))
    with pytest.raises(ValueError, match="nesting depth"):
        kernel_output_to_dict(bad_output)


def test_golden_vector_rejects_non_strict_json_and_bad_labels_with_value_error() -> None:
    base = _load_vectors()[0]
    for bad_value in (
        {1: "mixed-key", "a": "b"},
        {True: "bool-key"},
        {"s": {1, 2}},
        {"b": b"bytes"},
        {"t": (1, 2)},
        {"nan": float("nan")},
        {"inf": float("inf")},
        {"big": 10**100},
    ):
        vector = json.loads(json.dumps(base))
        vector["expected_output"]["bad"] = bad_value
        with pytest.raises(ValueError):
            run_golden_vector(vector)

    for field in ("case_id", "description"):
        vector = json.loads(json.dumps(base))
        vector[field] = 123
        with pytest.raises(ValueError, match=field):
            run_golden_vector(vector)


def test_codec_enforces_claim_ids_metadata_keys_and_exact_trace_ints() -> None:
    valid = next(v for v in _load_vectors() if v["case_id"] == "support")["input"]

    empty_id = json.loads(json.dumps(valid))
    empty_id["claims"][0]["id"] = ""
    with pytest.raises(ValueError, match="nonempty"):
        kernel_input_from_dict(empty_id)

    dup_id = json.loads(json.dumps(valid))
    dup_id["resolution"] = None  # exercise codec-level uniqueness (no order check)
    dup_id["claims"][1]["id"] = dup_id["claims"][0]["id"]
    with pytest.raises(ValueError, match="unique"):
        kernel_input_from_dict(dup_id)

    dup_meta = json.loads(json.dumps(valid))
    dup_meta["claims"][0]["document"]["metadata"] = [["coin", "BTC"], ["coin", "ETH"]]
    with pytest.raises(ValueError, match="metadata keys must be unique"):
        kernel_input_from_dict(dup_meta)

    clean_input = kernel_input_from_dict(valid)
    dup_meta_input = kernel_input_from_dict(valid)
    object.__setattr__(
        dup_meta_input.claims[0].document,
        "metadata",
        (("coin", "BTC"), ("coin", "ETH")),
    )
    with pytest.raises(ValueError, match="metadata keys must be unique"):
        kernel_input_to_dict(dup_meta_input)

    no_res_input = KernelInput(
        claims=clean_input.claims,
        pit_epoch=clean_input.pit_epoch,
        coin=clean_input.coin,
        query=clean_input.query,
    )
    object.__setattr__(no_res_input.claims[1], "id", no_res_input.claims[0].id)
    with pytest.raises(ValueError, match="unique"):
        kernel_input_to_dict(no_res_input)

    # Exact-int trace counters: reject float, bool, negative, and unsafe ints.
    trace_vector = next(v for v in _load_vectors() if v["case_id"] == "dynamic_reputation_entailment")
    for bad_count in (1.0, True, -1, 10**100):
        bad_trace = json.loads(json.dumps(trace_vector["input"]))
        bad_trace["resolution"]["claim_resolutions"][0]["reputation_trace"]["agree_n"] = bad_count
        with pytest.raises(ValueError):
            kernel_input_from_dict(bad_trace)


def test_core_golden_vectors_pass_in_clean_subprocess_without_app(tmp_path: Path) -> None:
    """Only trustforge_core is importable: no app, kit, boto3, or pytest."""
    site_dir = tmp_path / "isolated-site"
    shutil.copytree(
        ROOT / "src" / "trustforge_core",
        site_dir / "trustforge_core",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    fixture_dir = tmp_path / "vectors"
    shutil.copytree(FIXTURE_DIR, fixture_dir)

    script = r"""
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

for forbidden in ("trustforge", "agent_platform_kit", "boto3", "botocore", "pytest"):
    assert importlib.util.find_spec(forbidden) is None, f"unexpected importable: {forbidden}"

from trustforge_core import run_kernel
from trustforge_core.golden import kernel_input_from_dict, kernel_output_to_dict, run_golden_vector

digests = {}
for path in sorted(Path(sys.argv[1]).glob("*.json")):
    vector = json.loads(path.read_text(encoding="utf-8"))
    output = run_golden_vector(vector)
    output_again = kernel_output_to_dict(run_kernel(kernel_input_from_dict(vector["input"])))
    assert output == output_again
    canonical = json.dumps(output, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    digests[vector["case_id"]] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
assert len(digests) == 12, digests
print(json.dumps(digests, sort_keys=True))
"""
    outputs: list[str] = []
    for seed in ("1", "987654"):
        env = {
            "PYTHONHASHSEED": seed,
            "PYTHONPATH": str(site_dir),
            "PATH": os.environ.get("PATH", ""),
        }
        completed = subprocess.run(
            [sys.executable, "-P", "-S", "-c", script, str(fixture_dir)],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
            cwd=tmp_path,
        )
        assert completed.returncode == 0, completed.stderr
        outputs.append(completed.stdout)
    assert outputs[0] == outputs[1]


if __name__ == "__main__" or os.environ.get("GENERATE_KERNEL_VECTORS") == "1":
    _generate_fixtures()
