"""Strict-JSON golden-vector codecs for the deterministic Trust Kernel (#1442).

Pure, zero-I/O helpers that let any consumer (TrustForge, Gyre, Brain Cloud)
load versioned ``KernelInput`` golden vectors from plain JSON values and compare
``run_kernel()`` results byte-for-byte without importing application schemas,
providers, or runtime packages.

These helpers perform contract normalization and validation only; they contain
no scoring, weighting, or aggregation logic.
"""

from __future__ import annotations

import json
import math
from typing import Any

from .contracts import (
    FIXED_HEURISTIC_VERSION,
    KERNEL_CONTRACT_VERSION,
    KERNEL_RESOLUTION_VERSION,
    STRICT_JSON_MAX_INTEGER,
    KernelClaim,
    KernelClaimResolution,
    KernelDocument,
    KernelInput,
    KernelOutput,
    KernelReputationTrace,
    KernelRunResolution,
    validate_kernel_input_graph,
    validate_kernel_output_graph,
)
from .scoring import run_kernel


def _require_dict(value: object, *, field: str) -> dict[str, Any]:
    if type(value) is not dict:
        raise ValueError(f"{field} must be an exact dict")
    for key in value:
        if type(key) is not str:
            raise ValueError(f"{field} keys must be exact strings")
    return value


def _require_list(value: object, *, field: str) -> list[Any]:
    if type(value) is not list:
        raise ValueError(f"{field} must be an exact list")
    return value


def _require_str(value: object, *, field: str) -> str:
    if type(value) is not str:
        raise ValueError(f"{field} must be an exact string")
    return value


def _require_number(value: object, *, field: str) -> int | float:
    if type(value) not in {int, float}:
        raise ValueError(f"{field} must be an exact int or float")
    if type(value) is int and not -STRICT_JSON_MAX_INTEGER <= value <= STRICT_JSON_MAX_INTEGER:
        raise ValueError(f"{field} integer exceeds strict JSON safe range")
    if not math.isfinite(value):
        raise ValueError(f"{field} must be finite")
    return value


def _check_keys(
    payload: dict[str, Any],
    *,
    field: str,
    required: frozenset[str],
    optional: frozenset[str] = frozenset(),
) -> None:
    keys = set(payload)
    missing = required - keys
    unknown = keys - (required | optional)
    if missing:
        raise ValueError(f"{field} missing required keys: {sorted(missing)}")
    if unknown:
        raise ValueError(f"{field} has unknown keys: {sorted(unknown)}")


def _json_value_from_list(value: object, *, field: str) -> Any:
    """Convert JSON arrays to immutable tuples; scalars pass through strictly."""
    if type(value) is list:
        return tuple(
            _json_value_from_list(item, field=f"{field}[{index}]")
            for index, item in enumerate(value)
        )
    if value is None or type(value) in {bool, str}:
        return value
    if type(value) in {int, float}:
        return _require_number(value, field=field)
    raise ValueError(f"{field} must contain only strict JSON values")


def _string_table_from_list(value: object, *, field: str) -> tuple[tuple[str, float], ...]:
    items = _require_list(value, field=field)
    table: list[tuple[str, float]] = []
    for index, item in enumerate(items):
        pair = _require_list(item, field=f"{field}[{index}]")
        if len(pair) != 2:
            raise ValueError(f"{field}[{index}] must be a [str, number] pair")
        number = _require_number(pair[1], field=f"{field}[{index}][1]")
        table.append((_require_str(pair[0], field=f"{field}[{index}][0]"), float(number)))
    return tuple(table)


def _calibration_table_from_list(value: object, *, field: str) -> tuple[tuple[float, float], ...]:
    items = _require_list(value, field=field)
    table: list[tuple[float, float]] = []
    for index, item in enumerate(items):
        pair = _require_list(item, field=f"{field}[{index}]")
        if len(pair) != 2:
            raise ValueError(f"{field}[{index}] must be an [x, y] pair")
        x = _require_number(pair[0], field=f"{field}[{index}][0]")
        y = _require_number(pair[1], field=f"{field}[{index}][1]")
        table.append((float(x), float(y)))
    return tuple(table)


def _document_from_dict(payload: object, *, field: str) -> KernelDocument:
    data = _require_dict(payload, field=field)
    _check_keys(
        data,
        field=field,
        required=frozenset({"id", "kind", "source", "text", "timestamp"}),
        optional=frozenset({"url", "metadata"}),
    )
    raw_metadata = _require_list(data.get("metadata", []), field=f"{field}.metadata")
    metadata: list[tuple[str, Any]] = []
    for index, item in enumerate(raw_metadata):
        pair = _require_list(item, field=f"{field}.metadata[{index}]")
        if len(pair) != 2:
            raise ValueError(f"{field}.metadata[{index}] must be a [key, value] pair")
        metadata.append(
            (
                _require_str(pair[0], field=f"{field}.metadata[{index}][0]"),
                _json_value_from_list(pair[1], field=f"{field}.metadata[{index}][1]"),
            )
        )
    return KernelDocument(
        id=_require_str(data["id"], field=f"{field}.id"),
        kind=_require_str(data["kind"], field=f"{field}.kind"),
        source=_require_str(data["source"], field=f"{field}.source"),
        text=_require_str(data["text"], field=f"{field}.text"),
        timestamp=float(_require_number(data["timestamp"], field=f"{field}.timestamp")),
        url=_require_str(data.get("url", ""), field=f"{field}.url"),
        metadata=tuple(metadata),
    )


def _claim_from_dict(payload: object, *, field: str) -> KernelClaim:
    data = _require_dict(payload, field=field)
    _check_keys(
        data,
        field=field,
        required=frozenset({"id", "text", "document"}),
        optional=frozenset({"claim_type", "direction"}),
    )
    return KernelClaim(
        id=_require_str(data["id"], field=f"{field}.id"),
        text=_require_str(data["text"], field=f"{field}.text"),
        document=_document_from_dict(data["document"], field=f"{field}.document"),
        claim_type=_require_str(data.get("claim_type", "inference"), field=f"{field}.claim_type"),
        direction=_require_str(data.get("direction", "neutral"), field=f"{field}.direction"),
    )


def _trace_from_dict(payload: object, *, field: str) -> KernelReputationTrace:
    data = _require_dict(payload, field=field)
    _check_keys(
        data,
        field=field,
        required=frozenset({"source", "prior", "final", "agree_n", "contradict_n", "iterations_run"}),
        optional=frozenset({"mode"}),
    )
    return KernelReputationTrace(
        source=_require_str(data["source"], field=f"{field}.source"),
        prior=float(_require_number(data["prior"], field=f"{field}.prior")),
        final=float(_require_number(data["final"], field=f"{field}.final")),
        agree_n=_require_number(data["agree_n"], field=f"{field}.agree_n"),  # type: ignore[arg-type]
        contradict_n=_require_number(data["contradict_n"], field=f"{field}.contradict_n"),  # type: ignore[arg-type]
        iterations_run=_require_number(data["iterations_run"], field=f"{field}.iterations_run"),  # type: ignore[arg-type]
        mode=_require_str(data.get("mode", "entailment"), field=f"{field}.mode"),
    )


def _claim_resolution_from_dict(payload: object, *, field: str) -> KernelClaimResolution:
    data = _require_dict(payload, field=field)
    _check_keys(
        data,
        field=field,
        required=frozenset({"claim_id"}),
        optional=frozenset({"independent_sources", "dynamic_reputation", "reputation_trace", "info_flags"}),
    )
    sources = _require_list(data.get("independent_sources", []), field=f"{field}.independent_sources")
    flags = _require_list(data.get("info_flags", []), field=f"{field}.info_flags")
    raw_dynamic = data.get("dynamic_reputation")
    dynamic = (
        None
        if raw_dynamic is None
        else float(_require_number(raw_dynamic, field=f"{field}.dynamic_reputation"))
    )
    raw_trace = data.get("reputation_trace")
    trace = (
        None
        if raw_trace is None
        else _trace_from_dict(raw_trace, field=f"{field}.reputation_trace")
    )
    return KernelClaimResolution(
        claim_id=_require_str(data["claim_id"], field=f"{field}.claim_id"),
        independent_sources=tuple(
            _require_str(item, field=f"{field}.independent_sources[{index}]")
            for index, item in enumerate(sources)
        ),
        dynamic_reputation=dynamic,
        reputation_trace=trace,
        info_flags=tuple(
            _require_str(item, field=f"{field}.info_flags[{index}]")
            for index, item in enumerate(flags)
        ),
    )


def _resolution_from_dict(payload: object, *, field: str) -> KernelRunResolution:
    data = _require_dict(payload, field=field)
    _check_keys(
        data,
        field=field,
        required=frozenset({"claim_resolutions"}),
        optional=frozenset(
            {
                "score_weights",
                "reputations",
                "half_lives",
                "calibration_model_version",
                "calibration_table",
                "resolved_direction",
                "resolution_version",
            }
        ),
    )
    resolutions = _require_list(data["claim_resolutions"], field=f"{field}.claim_resolutions")
    return KernelRunResolution(
        claim_resolutions=tuple(
            _claim_resolution_from_dict(item, field=f"{field}.claim_resolutions[{index}]")
            for index, item in enumerate(resolutions)
        ),
        score_weights=_string_table_from_list(data.get("score_weights", []), field=f"{field}.score_weights"),
        reputations=_string_table_from_list(data.get("reputations", []), field=f"{field}.reputations"),
        half_lives=_string_table_from_list(data.get("half_lives", []), field=f"{field}.half_lives"),
        calibration_model_version=_require_str(
            data.get("calibration_model_version", FIXED_HEURISTIC_VERSION),
            field=f"{field}.calibration_model_version",
        ),
        calibration_table=_calibration_table_from_list(
            data.get("calibration_table", []), field=f"{field}.calibration_table"
        ),
        resolved_direction=_require_str(
            data.get("resolved_direction", "neutral"), field=f"{field}.resolved_direction"
        ),
        resolution_version=_require_str(
            data.get("resolution_version", KERNEL_RESOLUTION_VERSION),
            field=f"{field}.resolution_version",
        ),
    )


def kernel_input_from_dict(payload: object) -> KernelInput:
    """Build and validate an immutable ``KernelInput`` from strict JSON values."""
    data = _require_dict(payload, field="input")
    _check_keys(
        data,
        field="input",
        required=frozenset({"claims", "pit_epoch", "coin", "query"}),
        optional=frozenset({"contract_version", "resolution"}),
    )
    claims = _require_list(data["claims"], field="input.claims")
    raw_resolution = data.get("resolution")
    resolution = (
        None
        if raw_resolution is None
        else _resolution_from_dict(raw_resolution, field="input.resolution")
    )
    return KernelInput(
        claims=tuple(
            _claim_from_dict(item, field=f"input.claims[{index}]")
            for index, item in enumerate(claims)
        ),
        pit_epoch=float(_require_number(data["pit_epoch"], field="input.pit_epoch")),
        coin=_require_str(data["coin"], field="input.coin"),
        query=_require_str(data["query"], field="input.query"),
        contract_version=_require_str(
            data.get("contract_version", KERNEL_CONTRACT_VERSION),
            field="input.contract_version",
        ),
        resolution=resolution,
    )


def _to_json_value(value: Any) -> Any:
    if type(value) is tuple:
        return [_to_json_value(item) for item in value]
    return value


def _document_to_dict(document: KernelDocument) -> dict[str, Any]:
    return {
        "id": document.id,
        "kind": document.kind,
        "source": document.source,
        "text": document.text,
        "timestamp": document.timestamp,
        "url": document.url,
        "metadata": [[key, _to_json_value(item)] for key, item in document.metadata],
    }


def _claim_to_dict(claim: KernelClaim) -> dict[str, Any]:
    return {
        "id": claim.id,
        "text": claim.text,
        "document": _document_to_dict(claim.document),
        "claim_type": claim.claim_type,
        "direction": claim.direction,
    }


def _trace_to_dict(trace: KernelReputationTrace | None) -> dict[str, Any] | None:
    if trace is None:
        return None
    return {
        "source": trace.source,
        "prior": trace.prior,
        "final": trace.final,
        "agree_n": trace.agree_n,
        "contradict_n": trace.contradict_n,
        "iterations_run": trace.iterations_run,
        "mode": trace.mode,
    }


def _scored_claim_to_dict(item: Any) -> dict[str, Any]:
    return {
        "claim": _claim_to_dict(item.claim),
        "trust": item.trust,
        "components": [[key, value] for key, value in item.components],
        "reputation_trace": _trace_to_dict(item.reputation_trace),
        "manip_flags": list(item.manip_flags),
        "info_flags": list(item.info_flags),
    }


def kernel_input_to_dict(inp: KernelInput) -> dict[str, Any]:
    """Serialize a validated ``KernelInput`` to canonical strict-JSON values."""
    validate_kernel_input_graph(inp)
    resolution = inp.resolution
    return {
        "claims": [_claim_to_dict(claim) for claim in inp.claims],
        "pit_epoch": inp.pit_epoch,
        "coin": inp.coin,
        "query": inp.query,
        "contract_version": inp.contract_version,
        "resolution": (
            None
            if resolution is None
            else {
                "claim_resolutions": [
                    {
                        "claim_id": item.claim_id,
                        "independent_sources": list(item.independent_sources),
                        "dynamic_reputation": item.dynamic_reputation,
                        "reputation_trace": _trace_to_dict(item.reputation_trace),
                        "info_flags": list(item.info_flags),
                    }
                    for item in resolution.claim_resolutions
                ],
                "score_weights": [[key, value] for key, value in resolution.score_weights],
                "reputations": [[key, value] for key, value in resolution.reputations],
                "half_lives": [[key, value] for key, value in resolution.half_lives],
                "calibration_model_version": resolution.calibration_model_version,
                "calibration_table": [list(point) for point in resolution.calibration_table],
                "resolved_direction": resolution.resolved_direction,
                "resolution_version": resolution.resolution_version,
            }
        ),
    }


def kernel_output_to_dict(output: KernelOutput) -> dict[str, Any]:
    """Serialize a validated ``KernelOutput`` to canonical strict-JSON values."""
    validate_kernel_output_graph(output)
    return {
        "trust_score": output.trust_score,
        "confidence": output.confidence,
        "abstain": output.abstain,
        "direction": output.direction,
        "reason_codes": list(output.reason_codes),
        "supporting_count": output.supporting_count,
        "independent_sources": output.independent_sources,
        "contract_version": output.contract_version,
        "query": output.query,
        "scored_claims": [_scored_claim_to_dict(item) for item in output.scored_claims],
        "supporting": [_scored_claim_to_dict(item) for item in output.supporting],
        "contrarian": [_scored_claim_to_dict(item) for item in output.contrarian],
        "decision_state": output.decision_state,
    }


def run_golden_vector(vector: object) -> dict[str, Any]:
    """Execute one ``{"input": ..., "expected_output": ...}`` vector fail-closed."""
    data = _require_dict(vector, field="vector")
    _check_keys(
        data,
        field="vector",
        required=frozenset({"input", "expected_output"}),
        optional=frozenset({"case_id", "description"}),
    )
    actual = kernel_output_to_dict(run_kernel(kernel_input_from_dict(data["input"])))
    expected = _require_dict(data["expected_output"], field="vector.expected_output")
    actual_json = json.dumps(
        actual, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    expected_json = json.dumps(
        expected, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    if actual_json != expected_json:
        raise ValueError("golden vector output mismatch")
    return actual


__all__ = [
    "kernel_input_from_dict",
    "kernel_input_to_dict",
    "kernel_output_to_dict",
    "run_golden_vector",
]
