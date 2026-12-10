"""Investigation Mode I5: assemble evidence, contradiction, and conclusion report (#1462).

Platform-owned pure assembly layer over the Investigation Mode chain:

- I1 :mod:`trustforge.investigation_contract` — validated claims, evidence,
  snapshots, explicit relations, and the E0–E4 / status verification gate.
- I2 :mod:`trustforge.investigation_fixtures` — optional fixture provenance
  (``retrieved_at``, ``archived_at``, ``availability``, HTTP status, category).
- I3 :mod:`trustforge.investigation_recovery` — optional recovery ladder trace
  (``settled_rung``, attempts, structured failures, ``is_original_source``).
- I4 :mod:`trustforge.investigation_relations` — origin groups, pairwise
  relation classifications, and ``corroborating`` / ``contradicting`` /
  ``unknown`` group roles (report-wide and claim-scoped).

DTOs, invariants, and the canonical codec live in
:mod:`trustforge.investigation_report_models` and are re-exported here for a
single public import surface.  Markdown rendering lives in
:mod:`trustforge.investigation_report_render`.

Hard guarantees (issue #1462 acceptance criteria):
- Every claim carries an evidence summary or an explicit ``UnknownItem``.
- Supporting (corroborating), contradicting, and unknown-stance evidence are
  projected side by side without discarding source relations or E-levels.
- ``verified`` requires linked E3/E4 and zero contradicting groups;
  ``corroborated`` requires linked E2+, >=2 independent non-contradicting
  origin groups, and zero contradicting groups (I3 E2 representative snapshots
  are bridged to explicit ``corroborates(independent)`` edges unless I4 proves
  them same-origin or contradicting, which fails closed).
- ``as_of`` is caller-supplied; this module never reads a clock, network,
  filesystem, or randomness.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from functools import lru_cache
from typing import Any, Iterable, Mapping, Sequence

from trustforge.investigation_contract import (
    EVIDENCE_LEVEL_DESCRIPTIONS,
    Evidence,
    InvestigationReport,
    InvestigationSummary,
    SourceRelation,
)
from trustforge.investigation_fixtures import SourceFixture
from trustforge.investigation_recovery import (
    RECOVERY_RUNGS,
    RUNG_CATEGORIES,
    ClaimRecoveryResult,
    RecoveryAttempt,
    RecoveryBatchResult,
)
from trustforge.investigation_relations import (
    GROUP_ROLES,
    SAME_ORIGIN_KINDS,
    InvestigationRelationError,
    RelationAnalysis,
    SourceDescriptor,
    SourceGroup,
    analyze_report,
    classify_relation,
)
from trustforge.investigation_report_models import (
    GROUP_SUMMARY_KEYS,
    MAX_REPORT_NODES,
    MAX_REPORT_PAYLOAD_BYTES,
    REPORT_SCHEMA,
    STANCES,
    TIMELINE_AVAILABILITY,
    UNKNOWN_REASONS,
    AttemptSummary,
    ClaimConclusion,
    ClaimReport,
    EvidenceSummary,
    FailureSummary,
    GroupSummary,
    InvestigationReportDocument,
    InvestigationReportError,
    RecoverySummary,
    ReportSummary,
    SourceTimelineEntry,
    UnknownItem,
    _LEVEL_RANK,
    _check_iso,
    _check_sequence,
    _stance_for_roles,
)
from trustforge.investigation_url import try_canonicalize_url

_RUNG_RANK: Mapping[str, int] = {rung: rank for rank, rung in enumerate(RECOVERY_RUNGS)}
_OUTCOME_RANK: Mapping[str, int] = {
    "selected": 0, "partial": 1, "failed": 2, "error": 3, "skipped": 4,
}


@lru_cache(maxsize=8192)
def _cached_url_keys(uri: str, canonical_url: str) -> frozenset[str]:
    return frozenset(
        key for key in (try_canonicalize_url(uri), try_canonicalize_url(canonical_url))
        if key is not None
    )


class _CachedDescriptor(SourceDescriptor):
    """I4 descriptor reusing memoized canonical URL keys across claim analyses."""

    def url_keys(self) -> frozenset[str]:
        return _cached_url_keys(self.snapshot.uri, self.canonical_url)


def _as_cached(descriptor: SourceDescriptor) -> SourceDescriptor:
    if type(descriptor) is _CachedDescriptor:
        return descriptor
    return _CachedDescriptor(
        snapshot=descriptor.snapshot, canonical_url=descriptor.canonical_url,
        category=descriptor.category, archived_at=descriptor.archived_at,
        payload=descriptor.payload, declared_kind=descriptor.declared_kind,
        declared_target=descriptor.declared_target,
        declared_independence=descriptor.declared_independence,
        fixture_id=descriptor.fixture_id,
    )


def _analyze(
    report: InvestigationReport, *, claim_id: str | None = None,
    descriptors: Iterable[SourceDescriptor] = (),
) -> RelationAnalysis:
    try:
        return analyze_report(report, claim_id=claim_id, descriptors=descriptors)
    except InvestigationRelationError as exc:
        raise InvestigationReportError(f"I4 relation analysis rejected report: {exc}") from exc


# ---------------------------------------------------------------------------
# Recovery cross-checks and I3 -> I4 E2 independence bridge
# ---------------------------------------------------------------------------


def _index_recovery(
    report: InvestigationReport, recovery: RecoveryBatchResult | ClaimRecoveryResult | None
) -> dict[str, ClaimRecoveryResult]:
    if recovery is None:
        return {}
    claims_by_id = {c.claim_id: c for c in report.claims}
    snap_map = {s.snapshot_id: s for s in report.snapshots}
    ev_map = {e.evidence_id: e for e in report.evidences}
    rel_map = {r.relation_id: r for r in report.relations}
    if isinstance(recovery, RecoveryBatchResult):
        if recovery.request != report.request:
            raise InvestigationReportError("recovery batch request does not match report request")
        candidates = {r.claim.claim_id: r for r in recovery.results}
        extra_snaps, extra_rels = recovery.snapshots, recovery.relations
    elif isinstance(recovery, ClaimRecoveryResult):
        if recovery.request is not None and recovery.request != report.request:
            raise InvestigationReportError("recovery result request does not match report request")
        candidates = {recovery.claim.claim_id: recovery}
        extra_snaps, extra_rels = recovery.snapshots, recovery.relations
    else:
        raise InvestigationReportError("recovery must be a RecoveryBatchResult, ClaimRecoveryResult, or None")

    scoped = {cid: r for cid, r in candidates.items() if cid in claims_by_id}
    for cid, result in scoped.items():
        if result.claim != claims_by_id[cid]:
            raise InvestigationReportError(f"recovery result for claim {cid!r} does not match report claim")
        if result.request is not None and result.request != report.request:
            raise InvestigationReportError(f"recovery result for claim {cid!r} has mismatched request")
        for ev in result.evidences:
            if ev.evidence_id in ev_map and ev_map[ev.evidence_id] != ev:
                raise InvestigationReportError(f"recovery evidence {ev.evidence_id!r} disagrees with report")
    for snap in extra_snaps:
        if snap.snapshot_id in snap_map and snap_map[snap.snapshot_id] != snap:
            raise InvestigationReportError(f"recovery snapshot {snap.snapshot_id!r} disagrees with report")
    for rel in extra_rels:
        if rel.relation_id in rel_map and rel_map[rel.relation_id] != rel:
            raise InvestigationReportError(f"recovery relation {rel.relation_id!r} disagrees with report")
    return scoped


def bridge_recovery_relations(
    report: InvestigationReport,
    recovery: RecoveryBatchResult | ClaimRecoveryResult | None,
    *,
    descriptors: Iterable[SourceDescriptor] = (),
) -> InvestigationReport:
    """Materialize I3 E2 independent-group judgments as I1 ``corroborates`` edges.

    I3 mints E2 over distinct non-contradicting origin representatives without
    requiring an explicit ``corroborates`` edge; I4 conservatively requires one.
    For every I3 E2 pair lacking an edge, I4 must not classify the pair as
    same-origin or contradicting — otherwise this fails closed.
    """
    if not isinstance(report, InvestigationReport):
        raise InvestigationReportError("report must be an InvestigationReport")
    rec_by_claim = _index_recovery(report, recovery)
    if not rec_by_claim:
        return report
    desc_map = {d.snapshot_id: _as_cached(d) for d in descriptors}
    snap_map = {s.snapshot_id: s for s in report.snapshots}

    def _desc(sid: str) -> SourceDescriptor:
        return desc_map.get(sid) or _CachedDescriptor(snapshot=snap_map[sid])

    relations = list(report.relations)
    used_ids = {r.relation_id for r in relations}
    added = False
    for cid in sorted(rec_by_claim):
        for ev in rec_by_claim[cid].evidences:
            if ev.level != "E2":
                continue
            rep_sids = sorted(set(ev.snapshot_ids))
            for i, left in enumerate(rep_sids):
                for right in rep_sids[i + 1:]:
                    cls_ab = classify_relation(_desc(left), _desc(right), relations=relations)
                    cls_ba = classify_relation(_desc(right), _desc(left), relations=relations)
                    for cls in (cls_ab, cls_ba):
                        if cls.kind == "contradiction":
                            raise InvestigationReportError(
                                f"E2 evidence {ev.evidence_id} spans contradicting snapshots {left}, {right}"
                            )
                        if cls.kind in SAME_ORIGIN_KINDS or cls.independence == "same_entity":
                            raise InvestigationReportError(
                                f"E2 evidence {ev.evidence_id} cites same-origin snapshots {left}, {right} ({cls.kind})"
                            )
                    if any(
                        c.kind == "original" and c.independence == "independent"
                        for c in (cls_ab, cls_ba)
                    ):
                        continue
                    digest = hashlib.sha256(f"{left}\0{right}".encode("utf-8")).hexdigest()[:24]
                    rid = f"rel-i5-e2-{digest}"
                    if rid in used_ids:
                        raise InvestigationReportError(f"derived E2 relation_id collision {rid!r}")
                    used_ids.add(rid)
                    added = True
                    relations.append(
                        SourceRelation(
                            relation_id=rid, from_snapshot=left, to_snapshot=right,
                            relation="corroborates", independence="independent",
                            note=f"I5 bridge: I3 {ev.evidence_id} independent E2 origin groups",
                        )
                    )
    if not added:
        return report
    return replace(report, relations=tuple(sorted(relations, key=lambda r: r.relation_id)))


# ---------------------------------------------------------------------------
# Assembly helpers
# ---------------------------------------------------------------------------


def _validate_analysis_scope(
    analysis: RelationAnalysis,
    expected_sids: frozenset[str],
    *,
    label: str,
    required_relations: Sequence[SourceRelation] = (),
    report_groups: Sequence[SourceGroup] = (),
) -> None:
    if not isinstance(analysis, RelationAnalysis):
        raise InvestigationReportError(f"{label} must be a RelationAnalysis")
    covered = {sid for group in analysis.groups for sid in group.snapshot_ids}
    if covered != expected_sids or analysis.article_count != len(expected_sids):
        raise InvestigationReportError(
            f"{label} snapshot scope mismatch: covers {len(covered)} snapshots, "
            f"expected {len(expected_sids)} (claim-scoped analyses must use "
            "analyze_report(report, claim_id=...))"
        )
    effective = analysis.effective_relations()
    for rel in effective:
        if rel.from_snapshot not in expected_sids or rel.to_snapshot not in expected_sids:
            raise InvestigationReportError(f"{label} relation {rel.relation_id} has out-of-scope endpoint")
    edge_keys = {(r.from_snapshot, r.to_snapshot, r.relation, r.independence) for r in effective}
    for req in required_relations:
        if (req.from_snapshot, req.to_snapshot, req.relation, req.independence) not in edge_keys:
            raise InvestigationReportError(
                f"{label} missing in-scope report relation {req.relation_id}; recompute over "
                "bridge_recovery_relations(report, recovery) or omit to auto-compute"
            )
    if report_groups:
        expected_partition = {
            frozenset(sid for sid in g.snapshot_ids if sid in expected_sids) for g in report_groups
        } - {frozenset()}
        if {frozenset(g.snapshot_ids) for g in analysis.groups} != expected_partition:
            raise InvestigationReportError(
                f"{label} origin partition does not equal report-wide groups intersected with claim scope"
            )


def _derive_conclusion(
    claim_status: str,
    *,
    has_evidence: bool,
    has_sourced_evidence: bool,
    max_linked_level: str,
    independent_group_count: int,
    contradicting_group_count: int,
) -> ClaimConclusion:
    """Pure conclusion text; never affirmative without level + group thresholds."""
    def _conc(headline: str, detail: str) -> ClaimConclusion:
        settled = claim_status in {"corroborated", "verified", "refuted"}
        affirmative = claim_status in {"corroborated", "verified"}
        return ClaimConclusion(claim_status, headline, detail, settled, affirmative)

    if not has_sourced_evidence:
        if claim_status in {"corroborated", "verified", "refuted"}:
            raise InvestigationReportError(f"status {claim_status!r} requires linked sourced evidence (E1+)")
        if has_evidence:
            return _conc(
                "Unknown (no captured source)",
                "Only E0 inference/unresolved markers or unlinked items exist; "
                "no captured source backs an affirmative conclusion.",
            )
        return _conc("Unknown (no evidence)", "No evidence has been collected for this claim; no conclusion is drawn.")

    if claim_status == "verified":
        if max_linked_level not in {"E3", "E4"} or contradicting_group_count != 0:
            raise InvestigationReportError("verified conclusion requires linked E3/E4 evidence and zero contradicting groups")
        return _conc(
            "Verified",
            "Confirmed by linked E3/E4 evidence (primary/authoritative snapshot "
            "or independently reproduced artifact) with no contradictory source groups.",
        )
    if claim_status == "corroborated":
        if _LEVEL_RANK.get(max_linked_level, -1) < 2 or independent_group_count < 2 or contradicting_group_count != 0:
            raise InvestigationReportError(
                "corroborated conclusion requires linked E2+, >=2 independent origin groups, "
                f"and zero contradicting groups (got level={max_linked_level!r}, "
                f"independent={independent_group_count}, contradicting={contradicting_group_count})"
            )
        return _conc(
            "Corroborated",
            f"Supported by linked {max_linked_level} evidence across "
            f"{independent_group_count} independent, non-contradicting source groups.",
        )
    if claim_status == "refuted":
        return _conc(
            "Refuted",
            f"Linked {max_linked_level} sourced evidence refutes the claim; "
            "corroborating groups below corroborate that refutation against the anchor.",
        )
    if claim_status == "unresolved":
        return _conc(
            "Unresolved",
            "No settled conclusion: cited source groups contradict each other or the source could not be recovered.",
        )
    return _conc(
        "Insufficient evidence",
        f"Highest linked evidence is {max_linked_level or 'none'}; independent "
        "multi-source corroboration (E2) or primary/reproduced verification (E3/E4) has not been established.",
    )


def _summarize_failures(failures: Sequence[FailureSummary]) -> str:
    parts: list[str] = []
    for f in failures:
        http = f" HTTP {f.http_status}" if f.http_status is not None else ""
        provider = f" provider={f.provider}" if f.provider else ""
        parts.append(f"{f.rung}:{f.failure_reason} ({f.availability}{http}{provider})")
    return "; ".join(parts)


def _build_unknowns(
    claim_id: str,
    status: str,
    evidences: Sequence[EvidenceSummary],
    analysis: RelationAnalysis,
    recovery: RecoverySummary | None,
) -> tuple[UnknownItem, ...]:
    items: list[UnknownItem] = []
    linked = [e for e in evidences if e.is_linked]
    sourced_linked = [e for e in linked if e.is_sourced]
    all_eids = tuple(e.evidence_id for e in evidences)
    linked_eids = tuple(e.evidence_id for e in linked)
    failure_text = _summarize_failures(recovery.failures) if recovery is not None else ""

    if not evidences:
        items.append(UnknownItem(claim_id=claim_id, reason="no_evidence", detail="No evidence items are attached to this claim."))
    elif not sourced_linked:
        detail = "No linked captured-source evidence (E1+); only E0 inference/markers or unlinked items."
        if failure_text:
            detail = f"{detail} Recovery failures: {failure_text}."
        items.append(UnknownItem(claim_id=claim_id, reason="no_captured_source", detail=detail, evidence_ids=all_eids))

    if status == "unresolved":
        contra_groups = [g.group_id for g in analysis.groups if g.role == "contradicting"]
        contra_rels = sorted({r.relation_id for r in analysis.effective_relations() if r.relation == "contradicts"})
        if contra_groups or contra_rels:
            detail = (
                f"Cited sources contradict each other (contradicting groups: "
                f"{', '.join(contra_groups) or 'none'}; contradicts relations: "
                f"{', '.join(contra_rels) or 'none'})."
            )
            reason = "unresolved_contradiction"
        else:
            detail = "Source could not be recovered to a verifiable captured original."
            reason = "unresolved_source"
        if failure_text:
            detail = f"{detail} Recovery failures: {failure_text}."
        items.append(UnknownItem(claim_id=claim_id, reason=reason, detail=detail, evidence_ids=linked_eids))
    elif status == "unverified" and sourced_linked:
        max_level = max((e.level for e in linked), key=lambda lvl: _LEVEL_RANK[lvl])
        detail = (
            f"Only {max_level} linked sourced evidence is available; E2 requires >=2 "
            "independent non-contradicting origin groups and E3/E4 requires a primary "
            "source or reproduced artifact."
        )
        if failure_text:
            detail = f"{detail} Recovery failures: {failure_text}."
        items.append(UnknownItem(claim_id=claim_id, reason="insufficient_evidence", detail=detail, evidence_ids=linked_eids))

    unknown_groups = [g for g in analysis.groups if g.role == "unknown"]
    if unknown_groups:
        gids = tuple(g.group_id for g in unknown_groups)
        sids = {sid for g in unknown_groups for sid in g.snapshot_ids}
        items.append(
            UnknownItem(
                claim_id=claim_id, reason="unknown_relation",
                detail=(
                    f"Origin groups {', '.join(gids)} have unknown independence/lineage "
                    "relative to the anchor and are excluded from independent_group_count."
                ),
                evidence_ids=tuple(e.evidence_id for e in evidences if sids & set(e.snapshot_ids)),
            )
        )
    for ev in evidences:
        if len(ev.group_roles) > 1:
            items.append(
                UnknownItem(
                    claim_id=claim_id, reason="mixed_stance",
                    detail=(
                        f"Evidence {ev.evidence_id} spans origin groups with mixed roles "
                        f"({', '.join(ev.group_roles)}); treated as unknown stance."
                    ),
                    evidence_ids=(ev.evidence_id,),
                )
            )
    items.sort(key=lambda item: (UNKNOWN_REASONS.index(item.reason), item.detail))
    return tuple(items)


def _pick_snapshot_attempt(
    snapshot_id: str, recoveries: Iterable[tuple[str, ClaimRecoveryResult]]
) -> RecoveryAttempt | None:
    candidates: list[tuple[Any, ...]] = []
    for claim_id, result in recoveries:
        for a in result.attempts:
            if a.snapshot_id == snapshot_id:
                candidates.append((
                    0 if a.is_original_source else 1, _OUTCOME_RANK.get(a.outcome, 9),
                    _RUNG_RANK.get(a.rung, 99), claim_id, a.retrieval_method, a.fixture_id,
                    a.evidence_id, a.http_status or 0, a.failure_reason, a.detail, a,
                ))
    return min(candidates, key=lambda item: item[:-1])[-1] if candidates else None


def _group_eids(
    groups: Sequence[SourceGroup], group_of: Mapping[str, str], evs: Sequence[EvidenceSummary]
) -> dict[str, tuple[str, ...]]:
    by_gid: dict[str, set[str]] = {}
    for ev in evs:
        for gid in {group_of[sid] for sid in ev.snapshot_ids}:
            by_gid.setdefault(gid, set()).add(ev.evidence_id)
    return {g.group_id: tuple(sorted(by_gid.get(g.group_id, ()))) for g in groups}


# ---------------------------------------------------------------------------
# Public builders
# ---------------------------------------------------------------------------


def build_investigation_report(
    report: InvestigationReport,
    *,
    as_of: str,
    recovery: RecoveryBatchResult | ClaimRecoveryResult | None = None,
    relations: RelationAnalysis | None = None,
    claim_relations: Mapping[str, RelationAnalysis] | None = None,
    descriptors: Iterable[SourceDescriptor] = (),
    fixtures: Iterable[SourceFixture] = (),
) -> InvestigationReportDocument:
    """Assemble a deterministic I5 report from I1 + optional I2/I3/I4 inputs.

    Args:
        report: Validated I1 :class:`InvestigationReport` (source of truth for
            claims, evidence levels, snapshots, and explicit relations).
        as_of: Caller-supplied ISO-8601 UTC timestamp recorded verbatim.
        recovery: Optional I3 :class:`RecoveryBatchResult` or single
            :class:`ClaimRecoveryResult` supplying ladder attempts/failures and
            ``is_original_source``.  Overlapping claims/snapshots/evidences must
            match ``report``; I3 E2 representative pairs are bridged to explicit
            ``corroborates(independent)`` edges (see :func:`bridge_recovery_relations`).
        relations: Optional report-wide I4 :class:`RelationAnalysis` covering
            exactly ``report.snapshots`` (post-bridge when ``recovery`` adds edges).
        claim_relations: Optional mapping ``claim_id -> RelationAnalysis`` scoped
            to that claim's cited snapshots (post-bridge when recovery is used).
        descriptors: Optional I4 :class:`SourceDescriptor` provenance/declarations.
        fixtures: Optional I2 :class:`SourceFixture` records enriching timeline
            ``archived_at``/``retrieved_at``/``availability`` and recovery URLs.

    Returns:
        :class:`InvestigationReportDocument` with canonical JSON and Markdown.
    """
    if not isinstance(report, InvestigationReport):
        raise InvestigationReportError("report must be an InvestigationReport")
    _check_iso("as_of", as_of)

    report_snaps = {s.snapshot_id: s for s in report.snapshots}
    all_sids = frozenset(report_snaps)
    claims_by_id = {c.claim_id: c for c in report.claims}
    rec_by_claim = _index_recovery(report, recovery)

    # -- Fixture & cached descriptor indexes --------------------------------
    fixture_items = _check_sequence("fixtures", tuple(fixtures), SourceFixture)
    fixture_by_id: dict[str, SourceFixture] = {}
    fixture_by_sid: dict[str, SourceFixture] = {}
    for fx in fixture_items:
        if fx.fixture_id in fixture_by_id:
            raise InvestigationReportError(f"duplicate fixture_id {fx.fixture_id!r}")
        fixture_by_id[fx.fixture_id] = fx
        if fx.snapshot is not None:
            sid = fx.snapshot.snapshot_id
            if sid in fixture_by_sid:
                raise InvestigationReportError(f"duplicate fixture snapshot_id {sid!r}")
            if sid in report_snaps and fx.retrieved_at != report_snaps[sid].captured_at:
                raise InvestigationReportError(f"fixture {fx.fixture_id} retrieved_at disagrees with snapshot captured_at")
            fixture_by_sid[sid] = fx

    if isinstance(descriptors, (str, bytes)):
        raise InvestigationReportError("descriptors must be an iterable of SourceDescriptor")
    descriptor_by_sid: dict[str, SourceDescriptor] = {}
    for descriptor in descriptors:
        if not isinstance(descriptor, SourceDescriptor):
            raise InvestigationReportError("descriptors entries must be SourceDescriptor")
        sid = descriptor.snapshot_id
        if sid in descriptor_by_sid:
            raise InvestigationReportError(f"duplicate descriptor {sid!r}")
        descriptor_by_sid[sid] = _as_cached(descriptor)
    for sid, fx in fixture_by_sid.items():
        if sid not in all_sids:
            continue
        if sid not in descriptor_by_sid:
            descriptor_by_sid[sid] = _as_cached(SourceDescriptor.from_fixture(fx))
        else:
            existing = descriptor_by_sid[sid]
            for field_name, left, right in (
                ("archived_at", existing.archived_at, fx.archived_at),
                ("canonical_url", existing.canonical_url, fx.canonical_url),
                ("category", existing.category, fx.category),
            ):
                if left and right and left != right:
                    raise InvestigationReportError(f"descriptor and fixture disagree on {field_name} for {sid}")

    # Bridge I3 E2 independent groups before running/validating I4 analyses.
    report = bridge_recovery_relations(
        report, recovery, descriptors=descriptor_by_sid.values()
    )
    desc_values = tuple(descriptor_by_sid.values())

    # -- I4 report-wide and per-claim analyses ------------------------------
    if relations is None:
        report_analysis = _analyze(report, descriptors=desc_values)
    else:
        _validate_analysis_scope(relations, all_sids, label="relations", required_relations=report.relations)
        report_analysis = relations
    report_group_of = {sid: g.group_id for g in report_analysis.groups for sid in g.snapshot_ids}

    if claim_relations is not None and not isinstance(claim_relations, Mapping):
        raise InvestigationReportError("claim_relations must be a mapping or None")
    provided_claim_rels = dict(claim_relations or {})
    unknown_rel_keys = set(provided_claim_rels) - set(claims_by_id)
    if unknown_rel_keys:
        raise InvestigationReportError(f"claim_relations references unknown claims {sorted(unknown_rel_keys)}")

    owned_by_claim: dict[str, list[Evidence]] = {cid: [] for cid in claims_by_id}
    for ev in report.evidences:
        owned_by_claim[ev.claim_id].append(ev)

    claim_reports: list[ClaimReport] = []
    for claim in sorted(report.claims, key=lambda c: c.claim_id):
        cid = claim.claim_id
        owned = sorted(owned_by_claim[cid], key=lambda e: e.evidence_id)
        cited_sids = frozenset(sid for ev in owned for sid in ev.snapshot_ids)
        scoped_req_rels = tuple(
            r for r in report.relations
            if r.from_snapshot in cited_sids and r.to_snapshot in cited_sids
        )
        if cid in provided_claim_rels:
            claim_analysis = provided_claim_rels[cid]
            _validate_analysis_scope(
                claim_analysis, cited_sids, label=f"claim_relations[{cid!r}]",
                required_relations=scoped_req_rels, report_groups=report_analysis.groups,
            )
        else:
            claim_analysis = _analyze(report, claim_id=cid, descriptors=desc_values)

        group_by_sid = {sid: group for group in claim_analysis.groups for sid in group.snapshot_ids}
        cr = rec_by_claim.get(cid)
        recovery_summary = RecoverySummary.from_result(cr, fixture_by_id) if cr is not None else None
        attempt_summaries = recovery_summary.attempts if recovery_summary is not None else ()
        linked_ids = set(claim.evidence_ids)

        evidences: list[EvidenceSummary] = []
        for ev in owned:
            ev_groups = sorted(
                {group_by_sid[sid].group_id: group_by_sid[sid] for sid in ev.snapshot_ids}.values(),
                key=lambda g: g.group_id,
            )
            roles = tuple(sorted({g.role for g in ev_groups}))
            if cr is not None:
                # Only the standalone E3 evidence linked by the live attempt is
                # the original source — never an E2/E4 item citing the same sid.
                is_original = any(
                    a.is_original_source and a.evidence_id == ev.evidence_id
                    and a.snapshot_id in ev.snapshot_ids for a in cr.attempts
                )
            else:
                sid0 = ev.snapshot_ids[0] if len(ev.snapshot_ids) == 1 else ""
                cat0 = (
                    fixture_by_sid[sid0].category if sid0 in fixture_by_sid
                    else descriptor_by_sid[sid0].category if sid0 in descriptor_by_sid else ""
                )
                is_original = ev.level == "E3" and cat0 == "live_original"
            evidences.append(
                EvidenceSummary(
                    evidence_id=ev.evidence_id, claim_id=cid, level=ev.level,
                    level_description=EVIDENCE_LEVEL_DESCRIPTIONS[ev.level],
                    independence=ev.independence, stance=_stance_for_roles(roles),
                    is_linked=ev.evidence_id in linked_ids, is_sourced=bool(ev.snapshot_ids),
                    is_original_source=is_original, snapshot_ids=ev.snapshot_ids,
                    group_ids=tuple(g.group_id for g in ev_groups), group_roles=roles,
                    reproduced_from=ev.reproduced_from, note=ev.note,
                    attempts=tuple(a for a in attempt_summaries if a.evidence_id == ev.evidence_id),
                )
            )

        eids_by_gid = _group_eids(claim_analysis.groups, {sid: g.group_id for sid, g in group_by_sid.items()}, evidences)
        groups = tuple(
            GroupSummary(
                group_id=g.group_id, anchor_snapshot_id=g.anchor_snapshot_id,
                snapshot_ids=g.snapshot_ids, canonical_urls=g.canonical_urls,
                member_kinds=g.member_kinds, role=g.role, evidence_ids=eids_by_gid[g.group_id],
            )
            for g in claim_analysis.groups
        )
        has_evidence = bool(evidences)
        has_sourced = any(e.is_sourced and e.is_linked for e in evidences)
        max_linked = (
            max((e.level for e in evidences if e.is_linked), key=lambda lvl: _LEVEL_RANK[lvl])
            if linked_ids else ""
        )
        conclusion = _derive_conclusion(
            claim.status, has_evidence=has_evidence, has_sourced_evidence=has_sourced,
            max_linked_level=max_linked,
            independent_group_count=claim_analysis.independent_group_count,
            contradicting_group_count=claim_analysis.contradicting_group_count,
        )
        unknowns = _build_unknowns(cid, claim.status, evidences, claim_analysis, recovery_summary)
        claim_reports.append(
            ClaimReport(
                claim_id=cid, text=claim.text, status=claim.status, conclusion=conclusion,
                has_evidence=has_evidence, has_sourced_evidence=has_sourced,
                evidence_level=max_linked, evidence_ids=tuple(e.evidence_id for e in evidences),
                linked_evidence_ids=tuple(sorted(linked_ids)),
                supporting_evidence_ids=tuple(e.evidence_id for e in evidences if e.stance == "supporting"),
                contradicting_evidence_ids=tuple(e.evidence_id for e in evidences if e.stance == "contradicting"),
                unknown_evidence_ids=tuple(e.evidence_id for e in evidences if e.stance == "unknown"),
                evidences=tuple(evidences), groups=groups,
                group_summary=claim_analysis.to_summary_dict(), snapshot_ids=tuple(sorted(cited_sids)),
                relations=scoped_req_rels if cid not in provided_claim_rels else tuple(
                    r for r in claim_analysis.effective_relations()
                    if r.from_snapshot in cited_sids and r.to_snapshot in cited_sids
                ),
                classifications=claim_analysis.classifications,
                recovery=recovery_summary, unknowns=unknowns,
            )
        )

    # -- Source timeline (reverse-indexed claim/evidence lookups) -----------
    i5_claims = tuple(claim_reports)
    claims_by_sid: dict[str, set[str]] = {}
    for c in i5_claims:
        for sid in c.snapshot_ids:
            claims_by_sid.setdefault(sid, set()).add(c.claim_id)
    evs_by_sid: dict[str, set[str]] = {}
    for ev in report.evidences:
        for sid in ev.snapshot_ids:
            evs_by_sid.setdefault(sid, set()).add(ev.evidence_id)

    recovery_items = tuple(rec_by_claim.items())
    timeline: list[SourceTimelineEntry] = []
    for snap in report.snapshots:
        sid = snap.snapshot_id
        fx, desc = fixture_by_sid.get(sid), descriptor_by_sid.get(sid)
        attempt = _pick_snapshot_attempt(sid, recovery_items)
        category = (
            (fx.category if fx is not None else "") or (desc.category if desc is not None else "")
            or (RUNG_CATEGORIES.get(attempt.rung, "") if attempt is not None else "") or "unknown"
        )
        availability = (
            (fx.availability if fx is not None else "")
            or (attempt.availability if attempt is not None and attempt.availability != "not_attempted" else "")
            or "unknown"
        )
        is_original = attempt.is_original_source if attempt is not None else category == "live_original"
        timeline.append(
            SourceTimelineEntry(
                snapshot_id=sid, source_id=snap.source_id, uri=snap.uri, kind=snap.kind,
                captured_at=snap.captured_at,
                retrieved_at=fx.retrieved_at if fx is not None else snap.captured_at,
                content_hash=snap.content_hash, group_id=report_group_of[sid],
                canonical_url=(fx.canonical_url if fx is not None else "") or (desc.canonical_url if desc is not None else ""),
                archived_at=(fx.archived_at if fx is not None else "") or (desc.archived_at if desc is not None else ""),
                category=category, availability=availability,
                retrieval_method=(fx.retrieval_method if fx is not None else "") or (attempt.retrieval_method if attempt is not None else ""),
                http_status=fx.http_status if fx is not None else (attempt.http_status if attempt is not None else None),
                is_original_source=is_original, excerpt=snap.excerpt,
                claim_ids=tuple(sorted(claims_by_sid.get(sid, ()))),
                evidence_ids=tuple(sorted(evs_by_sid.get(sid, ()))),
            )
        )
    timeline.sort(key=lambda entry: entry.sort_key)

    # -- Report-wide rollup --------------------------------------------------
    i1_summary = InvestigationSummary.from_report(report)
    report_eids_by_gid: dict[str, set[str]] = {}
    for ev in report.evidences:
        for gid in {report_group_of[sid] for sid in ev.snapshot_ids}:
            report_eids_by_gid.setdefault(gid, set()).add(ev.evidence_id)
    report_groups = tuple(
        GroupSummary(
            group_id=g.group_id, anchor_snapshot_id=g.anchor_snapshot_id,
            snapshot_ids=g.snapshot_ids, canonical_urls=g.canonical_urls,
            member_kinds=g.member_kinds, role=g.role,
            evidence_ids=tuple(sorted(report_eids_by_gid.get(g.group_id, ()))),
        )
        for g in report_analysis.groups
    )
    role_counts = {role: sum(1 for g in report_groups if g.role == role) for role in GROUP_ROLES}
    all_unknowns = tuple(u for c in i5_claims for u in c.unknowns)
    summary = ReportSummary(
        total_claims=i1_summary.total_claims, verified=i1_summary.verified,
        corroborated=i1_summary.corroborated, refuted=i1_summary.refuted,
        unresolved=i1_summary.unresolved, unverified=i1_summary.unverified,
        affirmative_conclusions=i1_summary.verified + i1_summary.corroborated,
        claims_with_unknowns=sum(1 for c in i5_claims if c.unknowns),
        total_unknowns=len(all_unknowns), evidence_count=len(report.evidences),
        snapshot_count=len(timeline), article_count=report_analysis.article_count,
        independent_group_count=role_counts["corroborating"],
        origin_group_count=len(report_groups),
        same_origin_copy_count=report_analysis.same_origin_copy_count,
        contradicting_group_count=role_counts["contradicting"],
        unknown_group_count=role_counts["unknown"],
    )
    return InvestigationReportDocument(
        report_id=report.report_id, investigation_id=report.investigation_id,
        as_of=as_of, generated_at=report.generated_at, request=report.request,
        summary=summary, claims=i5_claims, timeline=tuple(timeline), groups=report_groups,
        explicit_relations=tuple(sorted(report.relations, key=lambda r: r.relation_id)),
        effective_relations=tuple(sorted(report_analysis.effective_relations(), key=lambda r: r.relation_id)),
        classifications=report_analysis.classifications, unknowns=all_unknowns,
        artifact_digests=tuple(sorted(report.artifact_digests)),
    )


def build_report_from_recovery(
    batch: RecoveryBatchResult,
    *,
    report_id: str,
    as_of: str,
    relations: RelationAnalysis | None = None,
    claim_relations: Mapping[str, RelationAnalysis] | None = None,
    descriptors: Iterable[SourceDescriptor] = (),
    fixtures: Iterable[SourceFixture] = (),
) -> InvestigationReportDocument:
    """One-click I5 assembly from an I3 :class:`RecoveryBatchResult`.

    Converts ``batch`` into its validated I1 report via ``batch.to_report``
    (using ``as_of`` as ``generated_at``) and delegates to
    :func:`build_investigation_report` (which bridges I3 E2 groups for I4).
    """
    if not isinstance(batch, RecoveryBatchResult):
        raise InvestigationReportError("batch must be a RecoveryBatchResult")
    _check_iso("as_of", as_of)
    report = batch.to_report(report_id=report_id, generated_at=as_of)
    return build_investigation_report(
        report, as_of=as_of, recovery=batch, relations=relations,
        claim_relations=claim_relations, descriptors=descriptors, fixtures=fixtures,
    )


def render_markdown(document: InvestigationReportDocument) -> str:
    """Render ``document`` to deterministic Markdown (lazy import, no cycle)."""
    from trustforge.investigation_report_render import render_markdown as _render

    return _render(document)


__all__ = [
    "GROUP_SUMMARY_KEYS",
    "MAX_REPORT_NODES",
    "MAX_REPORT_PAYLOAD_BYTES",
    "REPORT_SCHEMA",
    "STANCES",
    "TIMELINE_AVAILABILITY",
    "UNKNOWN_REASONS",
    "AttemptSummary",
    "ClaimConclusion",
    "ClaimReport",
    "EvidenceSummary",
    "FailureSummary",
    "GroupSummary",
    "InvestigationReportDocument",
    "InvestigationReportError",
    "RecoverySummary",
    "ReportSummary",
    "SourceTimelineEntry",
    "UnknownItem",
    "bridge_recovery_relations",
    "build_investigation_report",
    "build_report_from_recovery",
    "render_markdown",
]
