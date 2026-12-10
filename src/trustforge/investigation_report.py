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
- Every claim carries an evidence summary or an explicit ``UnknownItem``
  (no evidence, no captured source, insufficient E1-only evidence, unresolved
  source/contradiction, unknown relation, or mixed-stance evidence).
- Supporting (corroborating), contradicting, and unknown-stance evidence are
  projected side by side without discarding source relations or E-levels.
- A claim without linked sourced evidence (E1+) can never emit a settled or
  affirmative conclusion.
- ``as_of`` is supplied by the caller; this module never reads a clock, network,
  filesystem, or randomness.
- Canonical JSON is byte-identical across runs and input orderings; Markdown
  follows a fixed section/table layout suitable for golden comparison.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from trustforge.investigation_contract import (
    EVIDENCE_LEVEL_DESCRIPTIONS,
    Evidence,
    InvestigationReport,
    InvestigationSummary,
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
    RelationAnalysis,
    SourceDescriptor,
    analyze_report,
)
from trustforge.investigation_report_models import (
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
    _check_iso,
    _check_sequence,
    _LEVEL_RANK,
    _stance_for_roles,
)

_RUNG_RANK: Mapping[str, int] = {rung: rank for rank, rung in enumerate(RECOVERY_RUNGS)}
_OUTCOME_RANK: Mapping[str, int] = {
    "selected": 0,
    "partial": 1,
    "failed": 2,
    "error": 3,
    "skipped": 4,
}

# ---------------------------------------------------------------------------
# Assembly helpers
# ---------------------------------------------------------------------------


def _validate_analysis_scope(
    analysis: RelationAnalysis, expected_sids: frozenset[str], *, label: str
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


def _derive_conclusion(
    claim_status: str,
    *,
    has_evidence: bool,
    has_sourced_evidence: bool,
    max_linked_level: str,
    independent_group_count: int,
) -> ClaimConclusion:
    """Pure conclusion text; never affirmative without the required sourced level."""
    if not has_sourced_evidence:
        # Defense-in-depth: even if a caller bypassed I1, E0/empty evidence never settles.
        if claim_status in {"corroborated", "verified", "refuted"}:
            raise InvestigationReportError(
                f"status {claim_status!r} requires linked sourced evidence (E1+)"
            )
        if has_evidence:
            return ClaimConclusion(
                status=claim_status,
                headline="Unknown (no captured source)",
                detail=(
                    "Only E0 inference/unresolved markers or unlinked items exist; "
                    "no captured source backs an affirmative conclusion."
                ),
                is_settled=False,
                is_affirmative=False,
            )
        return ClaimConclusion(
            status=claim_status,
            headline="Unknown (no evidence)",
            detail="No evidence has been collected for this claim; no conclusion is drawn.",
            is_settled=False,
            is_affirmative=False,
        )

    if claim_status == "verified":
        if max_linked_level not in {"E3", "E4"}:
            raise InvestigationReportError("verified conclusion requires linked E3/E4 evidence")
        return ClaimConclusion(
            status="verified",
            headline="Verified",
            detail=(
                "Confirmed by linked E3/E4 evidence (primary/authoritative snapshot "
                "or independently reproduced artifact) with no contradictory source groups."
            ),
            is_settled=True,
            is_affirmative=True,
        )
    if claim_status == "corroborated":
        if _LEVEL_RANK.get(max_linked_level, -1) < 2:
            raise InvestigationReportError("corroborated conclusion requires linked E2+ evidence")
        return ClaimConclusion(
            status="corroborated",
            headline="Corroborated",
            detail=(
                f"Supported by linked {max_linked_level} evidence across "
                f"{independent_group_count} independent, non-contradicting source groups."
            ),
            is_settled=True,
            is_affirmative=True,
        )
    if claim_status == "refuted":
        return ClaimConclusion(
            status="refuted",
            headline="Refuted",
            detail=(
                f"Linked {max_linked_level} sourced evidence refutes the claim; "
                "corroborating groups below corroborate that refutation against the anchor."
            ),
            is_settled=True,
            is_affirmative=False,
        )
    if claim_status == "unresolved":
        return ClaimConclusion(
            status="unresolved",
            headline="Unresolved",
            detail=(
                "No settled conclusion: cited source groups contradict each other "
                "or the source could not be recovered."
            ),
            is_settled=False,
            is_affirmative=False,
        )
    return ClaimConclusion(
        status="unverified",
        headline="Insufficient evidence",
        detail=(
            f"Highest linked evidence is {max_linked_level or 'none'}; independent "
            "multi-source corroboration (E2) or primary/reproduced verification (E3/E4) "
            "has not been established."
        ),
        is_settled=False,
        is_affirmative=False,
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
    all_eids = tuple(sorted(e.evidence_id for e in evidences))
    linked_eids = tuple(sorted(e.evidence_id for e in linked))
    failure_text = _summarize_failures(recovery.failures) if recovery is not None else ""

    if not evidences:
        items.append(
            UnknownItem(
                claim_id=claim_id,
                reason="no_evidence",
                detail="No evidence items are attached to this claim.",
            )
        )
    elif not sourced_linked:
        detail = "No linked captured-source evidence (E1+); only E0 inference/markers or unlinked items."
        if failure_text:
            detail = f"{detail} Recovery failures: {failure_text}."
        items.append(
            UnknownItem(
                claim_id=claim_id,
                reason="no_captured_source",
                detail=detail,
                evidence_ids=all_eids,
            )
        )

    if status == "unresolved":
        contra_groups = [g.group_id for g in analysis.groups if g.role == "contradicting"]
        contra_rels = sorted(
            {
                r.relation_id
                for r in analysis.effective_relations()
                if r.relation == "contradicts"
            }
        )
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
        items.append(
            UnknownItem(claim_id=claim_id, reason=reason, detail=detail, evidence_ids=linked_eids)
        )
    elif status == "unverified" and sourced_linked:
        max_level = max((e.level for e in linked), key=lambda lvl: _LEVEL_RANK[lvl])
        detail = (
            f"Only {max_level} linked sourced evidence is available; E2 requires >=2 "
            "independent non-contradicting origin groups and E3/E4 requires a primary "
            "source or reproduced artifact."
        )
        if failure_text:
            detail = f"{detail} Recovery failures: {failure_text}."
        items.append(
            UnknownItem(
                claim_id=claim_id,
                reason="insufficient_evidence",
                detail=detail,
                evidence_ids=linked_eids,
            )
        )

    unknown_groups = [g for g in analysis.groups if g.role == "unknown"]
    if unknown_groups:
        gids = tuple(g.group_id for g in unknown_groups)
        sids = {sid for g in unknown_groups for sid in g.snapshot_ids}
        items.append(
            UnknownItem(
                claim_id=claim_id,
                reason="unknown_relation",
                detail=(
                    f"Origin groups {', '.join(gids)} have unknown independence/lineage "
                    "relative to the anchor and are excluded from independent_group_count."
                ),
                evidence_ids=tuple(
                    sorted(e.evidence_id for e in evidences if sids & set(e.snapshot_ids))
                ),
            )
        )

    for ev in evidences:
        if len(set(ev.group_roles)) > 1:
            items.append(
                UnknownItem(
                    claim_id=claim_id,
                    reason="mixed_stance",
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
    candidates: list[tuple[int, int, int, str, RecoveryAttempt]] = []
    for claim_id, result in recoveries:
        for attempt in result.attempts:
            if attempt.snapshot_id != snapshot_id:
                continue
            candidates.append(
                (
                    0 if attempt.is_original_source else 1,
                    _OUTCOME_RANK.get(attempt.outcome, 9),
                    _RUNG_RANK.get(attempt.rung, 99),
                    claim_id,
                    attempt,
                )
            )
    if not candidates:
        return None
    return min(candidates, key=lambda item: item[:4])[4]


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
            ``is_original_source``.  Overlapping claims must match ``report``.
        relations: Optional report-wide I4 :class:`RelationAnalysis` covering
            exactly ``report.snapshots``.  Auto-computed via ``analyze_report``
            when omitted.
        claim_relations: Optional mapping ``claim_id -> RelationAnalysis`` where
            each value is scoped to that claim's cited snapshots (as returned by
            ``analyze_report(report, claim_id=...)``).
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

    # -- Recovery index & cross-check ---------------------------------------
    rec_by_claim: dict[str, ClaimRecoveryResult] = {}
    if recovery is not None:
        if isinstance(recovery, RecoveryBatchResult):
            if recovery.request != report.request:
                raise InvestigationReportError("recovery batch request does not match report request")
            rec_by_claim = {r.claim.claim_id: r for r in recovery.results}
        elif isinstance(recovery, ClaimRecoveryResult):
            rec_by_claim = {recovery.claim.claim_id: recovery}
        else:
            raise InvestigationReportError(
                "recovery must be a RecoveryBatchResult, ClaimRecoveryResult, or None"
            )
    for cid, result in rec_by_claim.items():
        if cid in claims_by_id and result.claim != claims_by_id[cid]:
            raise InvestigationReportError(
                f"recovery result for claim {cid!r} does not match report claim"
            )

    # -- Fixture & descriptor indexes ---------------------------------------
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
                raise InvestigationReportError(
                    f"fixture {fx.fixture_id} retrieved_at disagrees with snapshot captured_at"
                )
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
        descriptor_by_sid[sid] = descriptor
    for sid, fx in fixture_by_sid.items():
        if sid not in all_sids:
            continue
        if sid not in descriptor_by_sid:
            descriptor_by_sid[sid] = SourceDescriptor.from_fixture(fx)
        else:
            existing = descriptor_by_sid[sid]
            for field_name, left, right in (
                ("archived_at", existing.archived_at, fx.archived_at),
                ("canonical_url", existing.canonical_url, fx.canonical_url),
                ("category", existing.category, fx.category),
            ):
                if left and right and left != right:
                    raise InvestigationReportError(
                        f"descriptor and fixture disagree on {field_name} for {sid}"
                    )

    # -- I4 report-wide and per-claim analyses ------------------------------
    if relations is None:
        report_analysis = analyze_report(report, descriptors=descriptor_by_sid.values())
    else:
        _validate_analysis_scope(relations, all_sids, label="relations")
        report_analysis = relations

    if claim_relations is not None and not isinstance(claim_relations, Mapping):
        raise InvestigationReportError("claim_relations must be a mapping or None")
    provided_claim_rels = dict(claim_relations or {})
    unknown_rel_keys = set(provided_claim_rels) - set(claims_by_id)
    if unknown_rel_keys:
        raise InvestigationReportError(
            f"claim_relations references unknown claims {sorted(unknown_rel_keys)}"
        )

    owned_by_claim: dict[str, list[Evidence]] = {cid: [] for cid in claims_by_id}
    for ev in report.evidences:
        owned_by_claim[ev.claim_id].append(ev)

    claim_reports: list[ClaimReport] = []
    for claim in sorted(report.claims, key=lambda c: c.claim_id):
        cid = claim.claim_id
        owned = sorted(owned_by_claim[cid], key=lambda e: e.evidence_id)
        cited_sids = frozenset(sid for ev in owned for sid in ev.snapshot_ids)
        if cid in provided_claim_rels:
            claim_analysis = provided_claim_rels[cid]
            _validate_analysis_scope(
                claim_analysis, cited_sids, label=f"claim_relations[{cid!r}]"
            )
        else:
            claim_analysis = analyze_report(
                report, claim_id=cid, descriptors=descriptor_by_sid.values()
            )

        group_by_sid = {
            sid: group for group in claim_analysis.groups for sid in group.snapshot_ids
        }
        cr = rec_by_claim.get(cid)
        recovery_summary = (
            RecoverySummary.from_result(cr, fixture_by_id) if cr is not None else None
        )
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
                    a.is_original_source
                    and a.evidence_id == ev.evidence_id
                    and a.snapshot_id in ev.snapshot_ids
                    for a in cr.attempts
                )
            else:
                is_original = ev.level == "E3" and len(ev.snapshot_ids) == 1 and (
                    (
                        fixture_by_sid[ev.snapshot_ids[0]].category
                        if ev.snapshot_ids[0] in fixture_by_sid
                        else descriptor_by_sid[ev.snapshot_ids[0]].category
                        if ev.snapshot_ids[0] in descriptor_by_sid
                        else ""
                    )
                    == "live_original"
                )
            evidences.append(
                EvidenceSummary(
                    evidence_id=ev.evidence_id,
                    claim_id=cid,
                    level=ev.level,
                    level_description=EVIDENCE_LEVEL_DESCRIPTIONS[ev.level],
                    independence=ev.independence,
                    stance=_stance_for_roles(roles),
                    is_linked=ev.evidence_id in linked_ids,
                    is_sourced=bool(ev.snapshot_ids),
                    is_original_source=is_original,
                    snapshot_ids=tuple(sorted(ev.snapshot_ids)),
                    group_ids=tuple(g.group_id for g in ev_groups),
                    group_roles=roles,
                    reproduced_from=ev.reproduced_from,
                    note=ev.note,
                    attempts=tuple(a for a in attempt_summaries if a.evidence_id == ev.evidence_id),
                )
            )

        groups = tuple(
            GroupSummary(
                group_id=g.group_id,
                anchor_snapshot_id=g.anchor_snapshot_id,
                snapshot_ids=g.snapshot_ids,
                canonical_urls=g.canonical_urls,
                member_kinds=g.member_kinds,
                role=g.role,
                evidence_ids=tuple(
                    sorted(
                        e.evidence_id
                        for e in evidences
                        if set(e.snapshot_ids) & set(g.snapshot_ids)
                    )
                ),
            )
            for g in claim_analysis.groups
        )
        has_evidence = bool(evidences)
        has_sourced = any(e.is_sourced and e.is_linked for e in evidences)
        max_linked = (
            max((e.level for e in evidences if e.is_linked), key=lambda lvl: _LEVEL_RANK[lvl])
            if linked_ids
            else ""
        )
        conclusion = _derive_conclusion(
            claim.status,
            has_evidence=has_evidence,
            has_sourced_evidence=has_sourced,
            max_linked_level=max_linked,
            independent_group_count=claim_analysis.independent_group_count,
        )
        unknowns = _build_unknowns(cid, claim.status, evidences, claim_analysis, recovery_summary)
        cited_sorted = tuple(sorted(cited_sids))
        scoped_relations = tuple(
            r
            for r in claim_analysis.effective_relations()
            if r.from_snapshot in cited_sids and r.to_snapshot in cited_sids
        )
        claim_reports.append(
            ClaimReport(
                claim_id=cid,
                text=claim.text,
                status=claim.status,
                conclusion=conclusion,
                has_evidence=has_evidence,
                has_sourced_evidence=has_sourced,
                evidence_level=max_linked,
                evidence_ids=tuple(e.evidence_id for e in evidences),
                linked_evidence_ids=tuple(sorted(linked_ids)),
                supporting_evidence_ids=tuple(
                    sorted(e.evidence_id for e in evidences if e.stance == "supporting")
                ),
                contradicting_evidence_ids=tuple(
                    sorted(e.evidence_id for e in evidences if e.stance == "contradicting")
                ),
                unknown_evidence_ids=tuple(
                    sorted(e.evidence_id for e in evidences if e.stance == "unknown")
                ),
                evidences=tuple(evidences),
                groups=groups,
                group_summary=claim_analysis.to_summary_dict(),
                snapshot_ids=cited_sorted,
                relations=scoped_relations,
                classifications=claim_analysis.classifications,
                recovery=recovery_summary,
                unknowns=unknowns,
            )
        )

    # -- Source timeline -----------------------------------------------------
    i5_claims = tuple(claim_reports)
    recovery_items = tuple(rec_by_claim.items())
    timeline: list[SourceTimelineEntry] = []
    for snap in report.snapshots:
        sid = snap.snapshot_id
        fx = fixture_by_sid.get(sid)
        desc = descriptor_by_sid.get(sid)
        attempt = _pick_snapshot_attempt(sid, recovery_items)
        attempt_rung_category = (
            RUNG_CATEGORIES.get(attempt.rung, "") if attempt is not None else ""
        )
        category = (
            (fx.category if fx is not None else "")
            or (desc.category if desc is not None else "")
            or attempt_rung_category
            or "unknown"
        )
        availability = (
            (fx.availability if fx is not None else "")
            or (
                attempt.availability
                if attempt is not None and attempt.availability != "not_attempted"
                else ""
            )
            or "unknown"
        )
        if attempt is not None:
            is_original = attempt.is_original_source
        else:
            is_original = category == "live_original"
        archived_at = (fx.archived_at if fx is not None else "") or (
            desc.archived_at if desc is not None else ""
        )
        canonical_url = (fx.canonical_url if fx is not None else "") or (
            desc.canonical_url if desc is not None else ""
        )
        timeline.append(
            SourceTimelineEntry(
                snapshot_id=sid,
                source_id=snap.source_id,
                uri=snap.uri,
                kind=snap.kind,
                captured_at=snap.captured_at,
                retrieved_at=fx.retrieved_at if fx is not None else snap.captured_at,
                content_hash=snap.content_hash,
                group_id=report_analysis.group_for_snapshot(sid).group_id,
                canonical_url=canonical_url,
                archived_at=archived_at,
                category=category,
                availability=availability,
                retrieval_method=(fx.retrieval_method if fx is not None else "")
                or (attempt.retrieval_method if attempt is not None else ""),
                http_status=fx.http_status if fx is not None else (
                    attempt.http_status if attempt is not None else None
                ),
                is_original_source=is_original,
                excerpt=snap.excerpt,
                claim_ids=tuple(sorted(c.claim_id for c in i5_claims if sid in c.snapshot_ids)),
                evidence_ids=tuple(
                    sorted(ev.evidence_id for ev in report.evidences if sid in ev.snapshot_ids)
                ),
            )
        )
    timeline.sort(key=lambda entry: entry.sort_key)

    # -- Report-wide rollup --------------------------------------------------
    i1_summary = InvestigationSummary.from_report(report)
    role_counts = {role: 0 for role in GROUP_ROLES}
    report_groups = tuple(
        GroupSummary(
            group_id=g.group_id,
            anchor_snapshot_id=g.anchor_snapshot_id,
            snapshot_ids=g.snapshot_ids,
            canonical_urls=g.canonical_urls,
            member_kinds=g.member_kinds,
            role=g.role,
            evidence_ids=tuple(
                sorted(ev.evidence_id for ev in report.evidences if set(ev.snapshot_ids) & set(g.snapshot_ids))
            ),
        )
        for g in report_analysis.groups
    )
    for g in report_groups:
        role_counts[g.role] += 1
    all_unknowns = tuple(u for c in i5_claims for u in c.unknowns)
    summary = ReportSummary(
        total_claims=i1_summary.total_claims,
        verified=i1_summary.verified,
        corroborated=i1_summary.corroborated,
        refuted=i1_summary.refuted,
        unresolved=i1_summary.unresolved,
        unverified=i1_summary.unverified,
        affirmative_conclusions=i1_summary.verified + i1_summary.corroborated,
        claims_with_unknowns=sum(1 for c in i5_claims if c.unknowns),
        total_unknowns=len(all_unknowns),
        evidence_count=len(report.evidences),
        snapshot_count=len(timeline),
        article_count=report_analysis.article_count,
        independent_group_count=role_counts["corroborating"],
        origin_group_count=len(report_groups),
        same_origin_copy_count=report_analysis.same_origin_copy_count,
        contradicting_group_count=role_counts["contradicting"],
        unknown_group_count=role_counts["unknown"],
    )
    return InvestigationReportDocument(
        report_id=report.report_id,
        investigation_id=report.investigation_id,
        as_of=as_of,
        generated_at=report.generated_at,
        request=report.request,
        summary=summary,
        claims=i5_claims,
        timeline=tuple(timeline),
        groups=report_groups,
        explicit_relations=tuple(sorted(report.relations, key=lambda r: r.relation_id)),
        effective_relations=tuple(
            sorted(report_analysis.effective_relations(), key=lambda r: r.relation_id)
        ),
        classifications=report_analysis.classifications,
        unknowns=all_unknowns,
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
    :func:`build_investigation_report`.
    """
    if not isinstance(batch, RecoveryBatchResult):
        raise InvestigationReportError("batch must be a RecoveryBatchResult")
    _check_iso("as_of", as_of)
    report = batch.to_report(report_id=report_id, generated_at=as_of)
    return build_investigation_report(
        report,
        as_of=as_of,
        recovery=batch,
        relations=relations,
        claim_relations=claim_relations,
        descriptors=descriptors,
        fixtures=fixtures,
    )


def render_markdown(document: InvestigationReportDocument) -> str:
    """Render ``document`` to deterministic Markdown (lazy import, no cycle)."""
    from trustforge.investigation_report_render import render_markdown as _render

    return _render(document)


__all__ = [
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
    "build_investigation_report",
    "build_report_from_recovery",
    "render_markdown",
]
