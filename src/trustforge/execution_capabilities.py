"""Read-only public capability projection; never infer execution from settings.

This is response metadata, not part of the stored Report contract. Missing
per-report adoption evidence stays unknown even when a model call was observed.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any


_REFERENCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,199}\Z")


def _reference(value: object) -> str | None:
    # Do not stringify, truncate, or invent lineage identifiers.
    return value if isinstance(value, str) and _REFERENCE_ID.fullmatch(value) else None


def _requested_modes(
    report: Mapping[str, Any], execution: Mapping[str, Any], events: object,
) -> dict[str, str]:
    unknown = {"data_mode": "unknown", "llm_mode": "unknown"}
    run_id = _reference(execution.get("run_id"))
    coin = report.get("coin")
    if run_id is None or not isinstance(coin, str) or not coin:
        return unknown
    if not isinstance(events, (list, tuple)) or not events:
        return unknown
    requests: set[tuple[str, str]] = set()
    for event in events:
        if not isinstance(event, Mapping):
            return unknown
        params = event.get("params")
        hermes = params.get("hermes") if isinstance(params, Mapping) else None
        if not isinstance(hermes, Mapping) or hermes.get("run_id") != run_id:
            return unknown
        if "coin" in params and params["coin"] != coin:
            return unknown
        if event.get("tool") != "ingestion.collect":
            continue
        data_mode, llm_mode = params.get("data_mode"), params.get("llm_mode")
        if (
            params.get("coin") != coin
            or not isinstance(data_mode, str)
            or data_mode not in {"sample", "live"}
            or not isinstance(llm_mode, str)
            or llm_mode not in {"off", "bedrock"}
        ):
            return unknown
        requests.add((data_mode, llm_mode))
    if len(requests) != 1:
        return unknown
    data_mode, llm_mode = next(iter(requests))
    return {"data_mode": data_mode, "llm_mode": llm_mode}


def project_execution_capabilities(
    report: Mapping[str, Any] | None,
    execution: Mapping[str, Any] | None,
    events: object = (),
    *,
    ambiguous: bool = False,
) -> dict[str, Any]:
    """Return an allowlisted projection without touching storage or providers.

    ``execution_run_id`` is distinct from the report job/run reference. A shared
    comparison log cannot establish either report's individual capabilities.
    """
    report = report if isinstance(report, Mapping) else {}
    execution = execution if isinstance(execution, Mapping) else {}
    return {
        "schema_version": 1,
        "references": {
            "execution_run_id": _reference(execution.get("run_id")),
            "report_run_id": _reference(report.get("run_id")),
            "snapshot_id": _reference(report.get("snapshot_id")),
        },
        "requested": (
            {"data_mode": "unknown", "llm_mode": "unknown"}
            if ambiguous else _requested_modes(report, execution, events)
        ),
        "data": {"status": "unknown"},
        "extraction": {"status": "unknown", "model_invoked": None},
        "stance": {"status": "unknown", "model_invoked": None},
        "narration": {"status": "unknown", "model_invoked": None},
        # Existing invocation/context receipts do not prove which output the
        # final report adopted. Do not call them absent or infer model success.
        "reason_codes": (
            ["ambiguous_execution_scope", "result_adoption_unverified"]
            if ambiguous else ["result_adoption_unverified"]
        ),
    }
