"""Commercial report lineage contract (#1426).

A commercial report must be traceable back to the run that produced it, the
immutable snapshot it consumed, the scoring pipeline version that scored it,
and the Evidence ids its conclusions rest on. This module is that contract:

- :func:`attach_report_lineage` stamps lineage onto a serialized report
  payload at the persistence seam (`analysis_flow._stage_report_delivery`).
- :func:`require_report_lineage` is the commercial publication profile: it
  raises unless all four lineage identifiers are present and well-formed, so
  a report whose conclusions cannot be traced never ships as commercial.

Compatibility / migration notes (AC: existing report compatibility preserved):

- The base Report JSON contract keeps every lineage field optional and the
  Report dataclass defaults them to empty, so pre-#1426 payloads and
  constructors are untouched. Old payloads gain lineage the next time they
  are re-published; nothing rewrites previously stored payloads.
- ``scoring_version`` is a *label* composed from the existing scoring
  constants (``FIXED_HEURISTIC_VERSION`` + ``ISOTONIC_VERSION``). Introducing
  the label does not change any scoring semantics; it only names the pipeline
  that already produced the numbers.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping

from trustforge_core import FIXED_HEURISTIC_VERSION, ISOTONIC_VERSION

LINEAGE_FIELDS = ("run_id", "snapshot_id", "scoring_version", "evidence_ids")


class ReportLineageError(ValueError):
    """A report payload is missing traceable lineage identifiers."""


def current_scoring_version() -> str:
    """Label identifying the scoring pipeline that produced report scores."""
    return f"{FIXED_HEURISTIC_VERSION}+{ISOTONIC_VERSION}"


def _field_of(item: Any, name: str) -> str:
    if isinstance(item, Mapping):
        value = item.get(name, "")
    else:
        value = getattr(item, name, "")
    return value if isinstance(value, str) else ""


def extract_evidence_ids(evidence: Iterable[Any]) -> list[str]:
    """Stable identifiers for each Evidence row, in report order.

    Prefers the canonical ``claim_id`` (``clm1:...``) when the orchestrator
    filled it; falls back to ``content_reference`` so lineage never depends on
    a single id scheme.
    """
    ids: list[str] = []
    for item in evidence:
        identifier = _field_of(item, "claim_id") or _field_of(item, "content_reference")
        if identifier:
            ids.append(identifier)
    return ids


def attach_report_lineage(
    report_payload: dict[str, Any],
    *,
    run_id: str,
    snapshot_id: str,
    evidence_ids: list[str],
    scoring_version: str | None = None,
) -> dict[str, Any]:
    """Stamp lineage identifiers onto a serialized report payload, in place."""
    version = scoring_version if scoring_version is not None else current_scoring_version()
    report_payload["run_id"] = run_id
    report_payload["snapshot_id"] = snapshot_id
    report_payload["scoring_version"] = version
    report_payload["evidence_ids"] = list(evidence_ids)
    return report_payload


def require_report_lineage(report_payload: Mapping[str, Any]) -> None:
    """Fail unless the report payload carries full traceable lineage.

    This is the commercial gate: conclusions without run/snapshot/scoring/
    evidence identifiers must not be published as a commercial report.
    """
    if not isinstance(report_payload, Mapping):
        raise ReportLineageError("report payload must be a mapping")

    violations: list[str] = []
    for field in ("run_id", "snapshot_id", "scoring_version"):
        value = report_payload.get(field)
        if not isinstance(value, str) or not value:
            violations.append(f"{field} missing or empty")
    evidence_ids = report_payload.get("evidence_ids")
    if (
        not isinstance(evidence_ids, list)
        or not evidence_ids
        or not all(isinstance(item, str) and item for item in evidence_ids)
    ):
        violations.append("evidence_ids missing, empty, or contains non-strings")

    if violations:
        raise ReportLineageError(
            "report conclusions are not traceable: " + "; ".join(violations)
        )
