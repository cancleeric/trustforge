"""Investigation Mode I5: assemble evidence, contradiction, and conclusion report (#1462).

Pure offline assembly over I1 (:mod:`trustforge.investigation_contract`), optional
I2 fixtures (:mod:`trustforge.investigation_fixtures`), optional I3 recovery
(:mod:`trustforge.investigation_recovery`), and I4 origin groups/roles
(:mod:`trustforge.investigation_relations`).  DTOs and the canonical codec live in
:mod:`trustforge.investigation_report_models` (re-exported here); Markdown lives in
:mod:`trustforge.investigation_report_render`.

Guarantees: every claim has evidence or explicit ``UnknownItem``; supporting /
contradicting / unknown stances preserve relations and E-levels; ``verified``
requires linked E3/E4 + zero contradicting groups; ``corroborated`` requires
linked E2+ + >=2 independent non-contradicting groups (I3 E2 representatives are
star-bridged unless I4 proves same-origin/contradiction, which fails closed);
caller-supplied ``as_of`` (no clock, network, filesystem, or randomness).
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
    SourceSnapshot,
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
    _anchor_tier,
    _select_anchor,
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
    _require,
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


def _check_snapshot_match(
    snap: SourceSnapshot, report_snaps: Mapping[str, SourceSnapshot], *, label: str
) -> None:
    ref = report_snaps.get(snap.snapshot_id)
    _require(
        ref is None or (snap.uri, snap.source_id, snap.content_hash, snap.kind, snap.captured_at)
        == (ref.uri, ref.source_id, ref.content_hash, ref.kind, ref.captured_at),
        f"{label} snapshot {snap.snapshot_id!r} disagrees with report snapshot",
    )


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
        _require(recovery.request == report.request, "recovery batch request does not match report request")
        candidates = {r.claim.claim_id: r for r in recovery.results}
    elif isinstance(recovery, ClaimRecoveryResult):
        _require(recovery.request is None or recovery.request == report.request, "recovery result request does not match report request")
        candidates = {recovery.claim.claim_id: recovery}
    else:
        raise InvestigationReportError("recovery must be a RecoveryBatchResult, ClaimRecoveryResult, or None")

    scoped = {cid: r for cid, r in candidates.items() if cid in claims_by_id}
    for cid, result in scoped.items():
        _require(result.claim == claims_by_id[cid], f"recovery result for claim {cid!r} does not match report claim")
        _require(result.request is None or result.request == report.request, f"recovery result for claim {cid!r} has mismatched request")
        for ev in result.evidences:
            _require(ev_map.get(ev.evidence_id, ev) == ev, f"recovery evidence {ev.evidence_id!r} disagrees with report")
    for snap in recovery.snapshots:
        _require(snap_map.get(snap.snapshot_id, snap) == snap, f"recovery snapshot {snap.snapshot_id!r} disagrees with report")
    for rel in recovery.relations:
        _require(rel_map.get(rel.relation_id, rel) == rel, f"recovery relation {rel.relation_id!r} disagrees with report")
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
    _require(isinstance(report, InvestigationReport), "report must be an InvestigationReport")
    rec_by_claim = _index_recovery(report, recovery)
    snap_map = {s.snapshot_id: s for s in report.snapshots}
    desc_map: dict[str, SourceDescriptor] = {}
    for d in descriptors:
        _require(isinstance(d, SourceDescriptor) and d.snapshot_id not in desc_map, "descriptors must be unique SourceDescriptor entries")
        _check_snapshot_match(d.snapshot, snap_map, label="descriptor")
        desc_map[d.snapshot_id] = _as_cached(d)
    if not rec_by_claim:
        return report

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
            hub = rep_sids[0]
            # Star topology (k-1 edges) connects all k independent groups in I4 BFS.
            for right in rep_sids[1:]:
                cls_ab = classify_relation(_desc(hub), _desc(right), relations=relations)
                cls_ba = classify_relation(_desc(right), _desc(hub), relations=relations)
                for cls in (cls_ab, cls_ba):
                    if cls.kind == "contradiction":
                        raise InvestigationReportError(f"E2 evidence {ev.evidence_id} spans contradicting snapshots {hub}, {right}")
                    if cls.kind in SAME_ORIGIN_KINDS or cls.independence == "same_entity":
                        raise InvestigationReportError(f"E2 evidence {ev.evidence_id} cites same-origin snapshots {hub}, {right} ({cls.kind})")
                if any(c.kind == "original" and c.independence == "independent" for c in (cls_ab, cls_ba)):
                    continue
                digest = hashlib.sha256(f"{hub}\0{right}".encode("utf-8")).hexdigest()[:24]
                rid = f"rel-i5-e2-{digest}"
                if rid in used_ids:
                    raise InvestigationReportError(f"derived E2 relation_id collision {rid!r}")
                used_ids.add(rid)
                added = True
                relations.append(SourceRelation(
                    relation_id=rid, from_snapshot=hub, to_snapshot=right,
                    relation="corroborates", independence="independent",
                    note=f"I5 bridge: I3 {ev.evidence_id} independent E2 origin groups",
                ))
    if not added:
        return report
    return replace(report, relations=tuple(sorted(relations, key=lambda r: r.relation_id)))


# ---------------------------------------------------------------------------
# Assembly helpers
# ---------------------------------------------------------------------------


def _bare_hard_components(
    snaps: Mapping[str, SourceSnapshot], relations: Sequence[SourceRelation]
) -> dict[str, str]:
    """Full-set bare I4 Phase A hard-origin union-find (source_id, URL, hash, explicit lineage)."""
    parent = {sid: sid for sid in snaps}

    def find(node: str) -> str:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(a: str, b: str) -> None:
        if (ra := find(a)) != (rb := find(b)):
            parent[max(ra, rb)] = min(ra, rb)

    buckets: list[dict[str, str]] = [{}, {}, {}]
    for sid in sorted(snaps):
        s = snaps[sid]
        for bucket, key in zip(buckets, (s.source_id, next(iter(_cached_url_keys(s.uri, "")), ""), s.content_hash)):
            if key:
                union(sid, bucket.setdefault(key, sid))
    for r in relations:
        if r.relation in {"same_source_group", "derives_from"} or r.independence == "same_entity":
            union(r.from_snapshot, r.to_snapshot)
    return {sid: find(sid) for sid in snaps}


def _expected_bare_roles(
    groups: Sequence[SourceGroup],
    group_of: Mapping[str, str],
    comp_to_gid: Mapping[str, str],
    hard_comp: Mapping[str, str],
    scoped_relations: Sequence[SourceRelation],
    all_relations: Sequence[SourceRelation],
    anchor_gid: str,
) -> dict[str, str]:
    """Mirror I4 analyze_sources' bare-snapshot BFS and full-set contradiction mapping."""
    adj: dict[str, set[str]] = {g.group_id: set() for g in groups}
    for r in scoped_relations:
        gl, gr = group_of[r.from_snapshot], group_of[r.to_snapshot]
        if gl != gr and r.relation == "corroborates" and r.independence == "independent":
            adj[gl].add(gr)
            adj[gr].add(gl)
    contra: set[frozenset[str]] = set()
    for r in all_relations:
        if r.relation != "contradicts":
            continue
        cl = comp_to_gid.get(hard_comp[r.from_snapshot])
        cr = comp_to_gid.get(hard_comp[r.to_snapshot])
        if cl is not None and cr is not None and cl != cr:
            contra.add(frozenset((cl, cr)))
    reachable, stack = {anchor_gid}, [anchor_gid]
    while stack:
        for nxt in adj[stack.pop()]:
            if nxt not in reachable:
                reachable.add(nxt)
                stack.append(nxt)
    candidates = reachable - {g for g in reachable if frozenset((g, anchor_gid)) in contra}
    tainted = {g for pair in contra if pair <= candidates for g in pair}
    corrob = candidates - tainted
    spillover = {g for pair in contra if pair & corrob for g in pair} - corrob
    return {
        g.group_id: "corroborating" if g.group_id in corrob else "contradicting" if g.group_id in tainted or g.group_id in spillover else "unknown"
        for g in groups
    }


def _report_anchor_gid(
    analysis: RelationAnalysis,
    snaps: Mapping[str, SourceSnapshot],
    relations: tuple[SourceRelation, ...],
) -> str | None:
    def _choice(g: SourceGroup) -> tuple[tuple[int, int, int], str, str, str, str]:
        members: list[SourceDescriptor] = [_CachedDescriptor(snapshot=snaps[sid]) for sid in g.snapshot_ids]
        a = _select_anchor(members, relations).snapshot
        return (_anchor_tier(_CachedDescriptor(snapshot=a)), a.captured_at, a.snapshot_id, a.snapshot_id, g.group_id)

    if not analysis.groups:
        return None
    return min(_choice(g) for g in analysis.groups)[4]


def _validate_analysis_scope(
    analysis: RelationAnalysis,
    expected_sids: frozenset[str],
    *,
    label: str,
    required_relations: Sequence[SourceRelation] = (),
    all_relations: Sequence[SourceRelation] = (),
    report_groups: Sequence[SourceGroup] = (),
    anchor_sid: str | None = None,
    expected: RelationAnalysis | None = None,
    snapshot_map: Mapping[str, SourceSnapshot] | None = None,
) -> None:
    _require(isinstance(analysis, RelationAnalysis), f"{label} must be a RelationAnalysis")
    covered = {sid for group in analysis.groups for sid in group.snapshot_ids}
    _require(
        covered == expected_sids and analysis.article_count == len(expected_sids),
        f"{label} snapshot scope mismatch: covers {len(covered)} snapshots, expected {len(expected_sids)} "
        "(claim-scoped analyses must use analyze_report(report, claim_id=...))",
    )
    group_of = {sid: g.group_id for g in analysis.groups for sid in g.snapshot_ids}
    effective = analysis.effective_relations()
    for rel in effective:
        _require(
            rel.from_snapshot in expected_sids and rel.to_snapshot in expected_sids,
            f"{label} relation {rel.relation_id} has out-of-scope endpoint",
        )
    if report_groups:
        expected_partition = {frozenset(s for s in g.snapshot_ids if s in expected_sids) for g in report_groups} - {frozenset()}
        _require(
            {frozenset(g.snapshot_ids) for g in analysis.groups} == expected_partition,
            f"{label} origin partition does not equal report-wide groups intersected with claim scope",
        )
    if expected is not None:
        _require(
            (tuple(analysis.groups), tuple(analysis.classifications), tuple(effective))
            == (tuple(expected.groups), tuple(expected.classifications), tuple(expected.effective_relations())),
            f"{label} groups/roles, classifications, or relations disagree with I4 analysis",
        )
        return

    req_keys = {(r.from_snapshot, r.to_snapshot, r.relation, r.independence) for r in required_relations}
    edge_keys: set[tuple[str, str, str, str]] = set()
    for rel in effective:
        key = (rel.from_snapshot, rel.to_snapshot, rel.relation, rel.independence)
        edge_keys.add(key)
        if rel.relation_id.startswith("auto-origin-"):
            _require(
                rel.relation == "same_source_group" and rel.independence == "same_entity"
                and group_of[rel.from_snapshot] == group_of[rel.to_snapshot],
                f"{label} invalid auto-origin relation {rel.relation_id}",
            )
        else:
            _require(key in req_keys, f"{label} stale or undeclared explicit relation {rel.relation_id}")
    for req in required_relations:
        _require(
            (req.from_snapshot, req.to_snapshot, req.relation, req.independence) in edge_keys,
            f"{label} missing in-scope report relation {req.relation_id}; recompute over "
            "bridge_recovery_relations(report, recovery) or omit to auto-compute",
        )
    full_rels = tuple(all_relations) if all_relations else tuple(required_relations)
    hard_comp = _bare_hard_components(snapshot_map or {}, full_rels)
    comp_to_gid: dict[str, str] = {}
    for sid, gid in group_of.items():
        comp = hard_comp[sid]
        _require(comp not in comp_to_gid or comp_to_gid[comp] == gid, f"{label} splits hard-origin component of {sid}")
        comp_to_gid[comp] = gid
    for r in full_rels:
        cl, cr = comp_to_gid.get(hard_comp[r.from_snapshot]), comp_to_gid.get(hard_comp[r.to_snapshot])
        _require(
            not (cl is not None and cl == cr and (
                r.relation == "contradicts" or (r.relation == "corroborates" and r.independence == "independent")
            )),
            f"{label} same-origin group carries {r.relation} edge {r.relation_id}",
        )
    if analysis.groups:
        anchor_gid = group_of[anchor_sid] if anchor_sid is not None else _report_anchor_gid(analysis, snapshot_map or {}, full_rels)
        assert anchor_gid is not None
        expected_roles = _expected_bare_roles(analysis.groups, group_of, comp_to_gid, hard_comp, required_relations, full_rels, anchor_gid)
        _require({g.group_id: g.role for g in analysis.groups} == expected_roles, f"{label} group roles disagree with bare-snapshot I4 derivation")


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
            return _conc("Unknown (no captured source)",
                         "Only E0 inference/unresolved markers or unlinked items exist; no captured source backs an affirmative conclusion.")
        return _conc("Unknown (no evidence)", "No evidence has been collected for this claim; no conclusion is drawn.")

    if claim_status == "verified":
        if max_linked_level not in {"E3", "E4"} or contradicting_group_count != 0:
            raise InvestigationReportError("verified conclusion requires linked E3/E4 evidence and zero contradicting groups")
        return _conc("Verified", "Confirmed by linked E3/E4 evidence (primary/authoritative snapshot or independently reproduced artifact) with no contradictory source groups.")
    if claim_status == "corroborated":
        if _LEVEL_RANK.get(max_linked_level, -1) < 2 or independent_group_count < 2 or contradicting_group_count != 0:
            raise InvestigationReportError(
                "corroborated conclusion requires linked E2+, >=2 independent origin groups, "
                f"and zero contradicting groups (got level={max_linked_level!r}, independent={independent_group_count}, contradicting={contradicting_group_count})"
            )
        return _conc("Corroborated", f"Supported by linked {max_linked_level} evidence across {independent_group_count} independent, non-contradicting source groups.")
    if claim_status == "refuted":
        return _conc("Refuted", f"Linked {max_linked_level} sourced evidence refutes the claim; corroborating groups below corroborate that refutation against the anchor.")
    if claim_status == "unresolved":
        return _conc("Unresolved", "No settled conclusion: cited source groups contradict each other or the source could not be recovered.")
    return _conc("Insufficient evidence",
                 f"Highest linked evidence is {max_linked_level or 'none'}; independent multi-source corroboration (E2) or primary/reproduced verification (E3/E4) has not been established.")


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

    def _with_failures(detail: str) -> str:
        return f"{detail} Recovery failures: {failure_text}." if failure_text else detail

    if not evidences:
        items.append(UnknownItem(claim_id, "no_evidence", "No evidence items are attached to this claim."))
    elif not sourced_linked:
        items.append(UnknownItem(
            claim_id, "no_captured_source",
            _with_failures("No linked captured-source evidence (E1+); only E0 inference/markers or unlinked items."),
            all_eids,
        ))

    if status == "unresolved":
        contra_groups = [g.group_id for g in analysis.groups if g.role == "contradicting"]
        contra_rels = sorted({r.relation_id for r in analysis.effective_relations() if r.relation == "contradicts"})
        if contra_groups or contra_rels:
            detail = (
                f"Cited sources contradict each other (contradicting groups: "
                f"{', '.join(contra_groups) or 'none'}; contradicts relations: {', '.join(contra_rels) or 'none'})."
            )
            reason = "unresolved_contradiction"
        else:
            detail, reason = "Source could not be recovered to a verifiable captured original.", "unresolved_source"
        items.append(UnknownItem(claim_id, reason, _with_failures(detail), linked_eids))
    elif status == "unverified" and sourced_linked:
        max_level = max((e.level for e in linked), key=lambda lvl: _LEVEL_RANK[lvl])
        items.append(UnknownItem(
            claim_id, "insufficient_evidence",
            _with_failures(
                f"Only {max_level} linked sourced evidence is available; E2 requires >=2 "
                "independent non-contradicting origin groups and E3/E4 requires a primary "
                "source or reproduced artifact."
            ),
            linked_eids,
        ))

    unknown_groups = [g for g in analysis.groups if g.role == "unknown"]
    if unknown_groups:
        gids = tuple(g.group_id for g in unknown_groups)
        sids = {sid for g in unknown_groups for sid in g.snapshot_ids}
        items.append(UnknownItem(
            claim_id, "unknown_relation",
            f"Origin groups {', '.join(gids)} have unknown independence/lineage "
            "relative to the anchor and are excluded from independent_group_count.",
            tuple(e.evidence_id for e in evidences if sids & set(e.snapshot_ids)),
        ))
    for ev in evidences:
        if len(ev.group_roles) > 1:
            items.append(UnknownItem(
                claim_id, "mixed_stance",
                f"Evidence {ev.evidence_id} spans origin groups with mixed roles "
                f"({', '.join(ev.group_roles)}); treated as unknown stance.",
                (ev.evidence_id,),
            ))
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

    ``report`` (I1) is the source of truth; ``as_of`` is recorded verbatim.
    Optional ``recovery`` (I3 batch or single result) must match overlapping
    report claims/snapshots/evidences and is E2-bridged before I4 analysis.
    Optional ``relations`` / ``claim_relations`` must cover the exact (post-bridge)
    snapshot scope and agree with I4 group roles/classifications.  Optional I2
    ``fixtures`` / I4 ``descriptors`` enrich provenance and timeline availability.
    """
    if not isinstance(report, InvestigationReport):
        raise InvestigationReportError("report must be an InvestigationReport")
    _check_iso("as_of", as_of)

    report_snaps = {s.snapshot_id: s for s in report.snapshots}
    all_sids = frozenset(report_snaps)
    claims_by_id = {c.claim_id: c for c in report.claims}
    rec_by_claim = _index_recovery(report, recovery)

    # -- Fixture & cached descriptor indexes (entry snapshot equality gate) --
    fixture_items = _check_sequence("fixtures", tuple(fixtures), SourceFixture)
    fixture_by_id: dict[str, SourceFixture] = {}
    fixture_by_sid: dict[str, SourceFixture] = {}
    for fx in fixture_items:
        _require(fx.fixture_id not in fixture_by_id, f"duplicate fixture_id {fx.fixture_id!r}")
        fixture_by_id[fx.fixture_id] = fx
        if fx.snapshot is not None:
            sid = fx.snapshot.snapshot_id
            _require(sid not in fixture_by_sid, f"duplicate fixture snapshot_id {sid!r}")
            _check_snapshot_match(fx.snapshot, report_snaps, label=f"fixture {fx.fixture_id}")
            _require(sid not in report_snaps or fx.retrieved_at == report_snaps[sid].captured_at, f"fixture {fx.fixture_id} retrieved_at disagrees with snapshot captured_at")
            fixture_by_sid[sid] = fx

    _require(not isinstance(descriptors, (str, bytes)), "descriptors must be an iterable of SourceDescriptor")
    descriptor_by_sid: dict[str, SourceDescriptor] = {}
    for descriptor in descriptors:
        _require(isinstance(descriptor, SourceDescriptor), "descriptors entries must be SourceDescriptor")
        sid = descriptor.snapshot_id
        _require(sid not in descriptor_by_sid, f"duplicate descriptor {sid!r}")
        _check_snapshot_match(descriptor.snapshot, report_snaps, label="descriptor")
        descriptor_by_sid[sid] = _as_cached(descriptor)
    for sid, fx in fixture_by_sid.items():
        if sid not in all_sids:
            continue
        if sid not in descriptor_by_sid:
            descriptor_by_sid[sid] = _as_cached(SourceDescriptor.from_fixture(fx))
            continue
        existing = descriptor_by_sid[sid]
        for field_name in ("archived_at", "canonical_url", "category"):
            left, right = getattr(existing, field_name), getattr(fx, field_name)
            _require(not (left and right and left != right), f"descriptor and fixture disagree on {field_name} for {sid}")

    # Bridge I3 E2 independent groups before running/validating I4 analyses.
    report = bridge_recovery_relations(report, recovery, descriptors=descriptor_by_sid.values())
    desc_values = tuple(descriptor_by_sid.values())

    # -- I4 report-wide and per-claim analyses ------------------------------
    if relations is None:
        report_analysis = _analyze(report, descriptors=desc_values)
    else:
        _validate_analysis_scope(
            relations, all_sids, label="relations", required_relations=report.relations,
            all_relations=report.relations,
            expected=_analyze(report, descriptors=desc_values) if desc_values else None,
            snapshot_map=report_snaps,
        )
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
        if cid in provided_claim_rels:
            claim_analysis = provided_claim_rels[cid]
            anchor_sid = min(
                (report_snaps[sid] for sid in cited_sids),
                key=lambda s: (_anchor_tier(SourceDescriptor.from_snapshot(s)), s.captured_at, s.snapshot_id),
            ).snapshot_id if cited_sids and not desc_values else None
            _validate_analysis_scope(
                claim_analysis, cited_sids, label=f"claim_relations[{cid!r}]",
                required_relations=tuple(r for r in report.relations if r.from_snapshot in cited_sids and r.to_snapshot in cited_sids),
                all_relations=report.relations, report_groups=report_analysis.groups, anchor_sid=anchor_sid,
                expected=_analyze(report, claim_id=cid, descriptors=desc_values) if desc_values else None,
                snapshot_map=report_snaps,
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
                    a.is_original_source and a.evidence_id == ev.evidence_id and a.snapshot_id in ev.snapshot_ids for a in cr.attempts
                )
            else:
                sid0 = ev.snapshot_ids[0] if len(ev.snapshot_ids) == 1 else ""
                cat0 = fixture_by_sid[sid0].category if sid0 in fixture_by_sid else descriptor_by_sid[sid0].category if sid0 in descriptor_by_sid else ""
                is_original = ev.level == "E3" and cat0 == "live_original"
            evidences.append(EvidenceSummary(
                evidence_id=ev.evidence_id, claim_id=cid, level=ev.level,
                level_description=EVIDENCE_LEVEL_DESCRIPTIONS[ev.level],
                independence=ev.independence, stance=_stance_for_roles(roles),
                is_linked=ev.evidence_id in linked_ids, is_sourced=bool(ev.snapshot_ids),
                is_original_source=is_original, snapshot_ids=ev.snapshot_ids,
                group_ids=tuple(g.group_id for g in ev_groups), group_roles=roles,
                reproduced_from=ev.reproduced_from, note=ev.note,
                attempts=tuple(a for a in attempt_summaries if a.evidence_id == ev.evidence_id),
            ))

        eids_by_gid = _group_eids(claim_analysis.groups, {sid: g.group_id for sid, g in group_by_sid.items()}, evidences)
        groups = tuple(
            GroupSummary(
                group_id=g.group_id, anchor_snapshot_id=g.anchor_snapshot_id, snapshot_ids=g.snapshot_ids,
                canonical_urls=g.canonical_urls, member_kinds=g.member_kinds, role=g.role, evidence_ids=eids_by_gid[g.group_id],
            )
            for g in claim_analysis.groups
        )
        has_evidence = bool(evidences)
        has_sourced = any(e.is_sourced and e.is_linked for e in evidences)
        max_linked = max((e.level for e in evidences if e.is_linked), key=lambda lvl: _LEVEL_RANK[lvl]) if linked_ids else ""
        conclusion = _derive_conclusion(
            claim.status, has_evidence=has_evidence, has_sourced_evidence=has_sourced, max_linked_level=max_linked,
            independent_group_count=claim_analysis.independent_group_count,
            contradicting_group_count=claim_analysis.contradicting_group_count,
        )
        unknowns = _build_unknowns(cid, claim.status, evidences, claim_analysis, recovery_summary)
        claim_reports.append(ClaimReport(
            claim_id=cid, text=claim.text, status=claim.status, conclusion=conclusion,
            has_evidence=has_evidence, has_sourced_evidence=has_sourced,
            evidence_level=max_linked, evidence_ids=tuple(e.evidence_id for e in evidences),
            linked_evidence_ids=tuple(sorted(linked_ids)),
            supporting_evidence_ids=tuple(e.evidence_id for e in evidences if e.stance == "supporting"),
            contradicting_evidence_ids=tuple(e.evidence_id for e in evidences if e.stance == "contradicting"),
            unknown_evidence_ids=tuple(e.evidence_id for e in evidences if e.stance == "unknown"),
            evidences=tuple(evidences), groups=groups,
            group_summary=claim_analysis.to_summary_dict(), snapshot_ids=tuple(sorted(cited_sids)),
            relations=tuple(r for r in claim_analysis.effective_relations() if r.from_snapshot in cited_sids and r.to_snapshot in cited_sids),
            classifications=claim_analysis.classifications, recovery=recovery_summary, unknowns=unknowns,
        ))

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

    def _first(*values: str) -> str:
        return next((v for v in values if v), "")

    recovery_items = tuple(rec_by_claim.items())
    timeline: list[SourceTimelineEntry] = []
    for snap in report.snapshots:
        sid = snap.snapshot_id
        fx, desc = fixture_by_sid.get(sid), descriptor_by_sid.get(sid)
        attempt = _pick_snapshot_attempt(sid, recovery_items)
        attempt_avail = attempt.availability if attempt is not None and attempt.availability != "not_attempted" else ""
        category = _first(
            fx.category if fx else "", desc.category if desc else "",
            RUNG_CATEGORIES.get(attempt.rung, "") if attempt else "",
        ) or "unknown"
        is_original = attempt.is_original_source if attempt is not None else category == "live_original"
        timeline.append(
            SourceTimelineEntry(
                snapshot_id=sid, source_id=snap.source_id, uri=snap.uri, kind=snap.kind,
                captured_at=snap.captured_at,
                retrieved_at=fx.retrieved_at if fx is not None else snap.captured_at,
                content_hash=snap.content_hash, group_id=report_group_of[sid],
                canonical_url=_first(fx.canonical_url if fx else "", desc.canonical_url if desc else ""),
                archived_at=_first(fx.archived_at if fx else "", desc.archived_at if desc else ""),
                category=category,
                availability=_first(fx.availability if fx else "", attempt_avail) or "unknown",
                retrieval_method=_first(fx.retrieval_method if fx else "", attempt.retrieval_method if attempt else ""),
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
            group_id=g.group_id, anchor_snapshot_id=g.anchor_snapshot_id, snapshot_ids=g.snapshot_ids,
            canonical_urls=g.canonical_urls, member_kinds=g.member_kinds, role=g.role,
            evidence_ids=tuple(sorted(report_eids_by_gid.get(g.group_id, ()))),
        )
        for g in report_analysis.groups
    )
    role_counts = {role: sum(1 for g in report_groups if g.role == role) for role in GROUP_ROLES}
    all_unknowns = tuple(u for c in i5_claims for u in c.unknowns)
    summary = ReportSummary(
        total_claims=i1_summary.total_claims, verified=i1_summary.verified, corroborated=i1_summary.corroborated,
        refuted=i1_summary.refuted, unresolved=i1_summary.unresolved, unverified=i1_summary.unverified,
        affirmative_conclusions=i1_summary.verified + i1_summary.corroborated,
        claims_with_unknowns=sum(1 for c in i5_claims if c.unknowns),
        total_unknowns=len(all_unknowns), evidence_count=len(report.evidences),
        snapshot_count=len(timeline), article_count=report_analysis.article_count,
        independent_group_count=role_counts["corroborating"], origin_group_count=len(report_groups),
        same_origin_copy_count=report_analysis.same_origin_copy_count,
        contradicting_group_count=role_counts["contradicting"], unknown_group_count=role_counts["unknown"],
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
