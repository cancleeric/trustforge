"""Extraction Gate 4 (#1442): exclusive run_kernel() entry + golden vectors.

Covers:
1. App → core boundary: orchestrator / pipeline / analysis_flow / manual_service
   never import ``trust.scoring`` or call core scoring internals directly.
2. Resolved + compatibility golden vectors (strict JSON, exact byte equality).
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
import math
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
from trustforge.agent.kernel_mapper import to_kernel_input as to_unresolved_kernel_input
from trustforge.direction_resolution import DIRECTION_POLICY_VERSION, ResolvedDirection
from trustforge.ingestion.base import Document
from trustforge.manual_service import score_run
from trustforge.trust.scoring import Claim, aggregate, score
from trustforge_core import (
    DEFAULT_HALF_LIVES,
    DEFAULT_SCORE_WEIGHTS,
    DEFAULT_SOURCE_REPUTATIONS,
    FIXED_HEURISTIC_VERSION,
    ISOTONIC_VERSION,
    KERNEL_CONTRACT_VERSION,
    KernelInput,
    KernelRunResolution,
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


def _cases() -> list[KernelCase]:
    support_docs = [
        _doc("d1", "news", "Reuters", "BTC ETF inflows expanded demand improved", 900.0),
        _doc("d2", "onchain", "Glassnode", "BTC exchange reserves fell demand improved", 910.0),
        _doc("d3", "price", "CoinGecko", "BTC price broke resistance demand improved", 920.0),
        _doc("d4", "regulatory", "SEC", "BTC institutional accumulation demand improved", 930.0),
    ]
    support_claims = [
        _claim(f"{doc.id}#0", doc.text, doc) for doc in support_docs
    ]
    contra_docs = [
        _doc("d1", "news", "Reuters", "BTC ETF inflows expanded demand improved", 900.0),
        _doc("d2", "onchain", "Glassnode", "BTC exchange reserves fell demand improved", 910.0),
        _doc("d3", "regulatory", "SEC", "BTC ETF inflows stalled demand weakened", 920.0),
        _doc("d4", "social", "anon", "BTC dump incoming sell pressure", 930.0),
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
    ds_docs = [
        _doc(f"s{i}", kind, f"consensus-{i}", f"BTC signal variant {i}", 980.0 + i)
        for i, kind in enumerate(("news", "onchain", "price", "regulatory"))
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
            "Four diverse high-trust sources with corroboration → normal bullish",
            support_claims,
            stance_fn=_entailment,
        ),
        KernelCase(
            "contradiction",
            "Stance-resolved contradiction excludes opposing sources from corroboration",
            [
                _claim("c1", contra_docs[0].text, contra_docs[0], direction="bullish"),
                _claim("c2", contra_docs[1].text, contra_docs[1], direction="bullish"),
                _claim("c3", contra_docs[2].text, contra_docs[2], direction="bearish"),
                _claim("c4", contra_docs[3].text, contra_docs[3], ctype="opinion", direction="bearish"),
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
        ),
        KernelCase(
            "ds_em_offline",
            "Offline run without entailment falls back to deterministic Dawid-Skene EM",
            [_claim(f"{doc.id}#0", doc.text, doc) for doc in ds_docs],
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
    inp = to_resolved_kernel_input(
        case.claims,
        pit_epoch=case.pit_epoch,
        coin=case.coin,
        query=case.query,
        direction=_direction(case.resolved_direction),
        stance_fn=case.stance_fn,
        offline=case.offline,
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
# 1. Exclusive app → core entry boundary
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "relative",
    (
        "src/trustforge/agent/orchestrator.py",
        "src/trustforge/pipeline.py",
        "src/trustforge/analysis_flow.py",
        "src/trustforge/manual_service.py",
    ),
)
def test_app_entrypoints_never_import_trust_scoring_or_core_internals(relative: str) -> None:
    tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"), filename=relative)
    forbidden_calls = {
        "score",
        "aggregate",
        "score_claim",
        "aggregate_scored_claims",
        "resolve_kernel_run_resolution",
        "_corroboration",
        "_corroboration_detail",
        "_iterate_source_reputation",
    }
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "trust.scoring" or module.endswith(".trust.scoring"):
                violations.append(f"line {node.lineno}: from {module} import ...")
            if module in {
                "trustforge_core.scoring",
                "trustforge_core.aggregation",
                "trustforge_core.corroboration",
            }:
                violations.append(f"line {node.lineno}: core internal import {module}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "trustforge.trust.scoring" or alias.name.startswith(
                    "trustforge.trust.scoring."
                ):
                    violations.append(f"line {node.lineno}: import {alias.name}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in forbidden_calls:
                violations.append(f"line {node.lineno}: call {node.func.id}()")
            elif isinstance(node.func, ast.Attribute) and node.func.attr in forbidden_calls:
                violations.append(f"line {node.lineno}: call .{node.func.attr}()")
    assert violations == [], f"{relative} bypasses exclusive run_kernel() entry:\n" + "\n".join(
        violations
    )


def test_orchestrator_delegates_to_single_authoritative_kernel_call(monkeypatch) -> None:
    calls: list[KernelInput] = []
    real_run_kernel = kernel_mapper.run_kernel

    def spy(inp: KernelInput):
        calls.append(inp)
        return real_run_kernel(inp)

    monkeypatch.setattr(kernel_mapper, "run_kernel", spy)
    claims = _cases()[0].claims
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
    from trustforge.trust import scoring as legacy_scoring

    docs = [_doc("d1", "news", "Reuters", "BTC rises 3%. Demand improves.", 100.0)]
    assert claim_adapter.extract_claims(docs) == legacy_scoring.extract_claims(docs)
    assert claim_adapter.build_stance_fn(None) is not None
    assert claim_adapter.KIND_REPUTATION is legacy_scoring.KIND_REPUTATION


# ---------------------------------------------------------------------------
# 2. Golden vectors: branch coverage + exact byte equality
# ---------------------------------------------------------------------------


def test_golden_vectors_cover_all_required_branches() -> None:
    vectors = _load_vectors()
    assert {v["case_id"] for v in vectors} == REQUIRED_CASE_IDS
    by_id = {v["case_id"]: v["expected_output"] for v in vectors}

    assert by_id["support"]["decision_state"] == "normal"
    assert by_id["support"]["abstain"] is False
    assert by_id["support"]["independent_sources"] == 4

    assert by_id["contradiction"]["contrarian"]
    assert by_id["contradiction"]["direction"] == "bearish"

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
    assert manip_claims["m3#0"]["manip_flags"] == []  # negated 「不會/不...暴漲」 guard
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

    dyn = by_id["dynamic_reputation_entailment"]["scored_claims"][0]["reputation_trace"]
    assert dyn["mode"] == "entailment"
    assert dyn["final"] > dyn["prior"]

    ds = by_id["ds_em_offline"]["scored_claims"][0]["reputation_trace"]
    assert ds["mode"] == "ds_em"

    assert by_id["coordination_info_flags"]["scored_claims"][0]["info_flags"]
    assert all(
        dict(c["components"])["manipulation"] == 0.0
        for c in by_id["coordination_info_flags"]["scored_claims"]
    )

    assert by_id["unresolved_compat"]["direction"] == "偏多"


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
def test_old_vs_new_scoring_path_produces_identical_results(case: KernelCase) -> None:
    # Old path: app scoring facade (score + aggregate).
    legacy_scored = score(
        case.claims,
        now=case.pit_epoch,
        stance_fn=case.stance_fn,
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
    if case.calibration_model_version == FIXED_HEURISTIC_VERSION:
        assert _float_bytes(output.confidence) == _float_bytes(
            legacy_brief.calibrated_confidence
        )
    else:
        # Legacy aggregate() reads calibration from app env; explicit isotonic
        # vectors pass the table through KernelRunResolution into core instead.
        from trustforge_core import aggregate_scored_claims

        expected_iso = aggregate_scored_claims(
            output.scored_claims,
            query=case.query,
            coin=case.coin,
            calibration_model_version=case.calibration_model_version,
            calibration_table=case.calibration_table,
            resolved_direction=case.resolved_direction,
        )
        assert _float_bytes(output.confidence) == _float_bytes(expected_iso.confidence)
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

    if case.calibration_model_version == FIXED_HEURISTIC_VERSION:
        _, projected_scored, projected_brief, judgment = run_authoritative_judgment(
            case.claims,
            pit_epoch=case.pit_epoch,
            coin=case.coin,
            query=case.query,
            direction=_direction(case.resolved_direction),
            stance_fn=case.stance_fn,
            offline=case.offline,
        )
        assert judgment.direction == output.direction
        assert judgment.abstain == output.abstain
        assert judgment.decision_state == output.decision_state
        assert _float_bytes(judgment.confidence) == _float_bytes(output.confidence)
        assert _float_bytes(judgment.raw_confidence) == _float_bytes(output.trust_score)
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

    from trustforge_core import KernelClaim, KernelDocument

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
# 4. Independent core testability in a clean subprocess
# ---------------------------------------------------------------------------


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
