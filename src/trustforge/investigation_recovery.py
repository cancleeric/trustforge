"""Investigation Mode I3: deterministic source recovery ladder (#1460).

Platform-owned orchestration on top of the I1 investigation contract
(:mod:`trustforge.investigation_contract`) and I2 source fixtures
(:mod:`trustforge.investigation_fixtures`).  DTOs, validators, and canonical
serialization live in :mod:`trustforge.investigation_recovery_models` and are
re-exported here for a single public import surface.

Fixed recovery order:
``live -> official_mirror -> index_cache -> archive -> secondary_quote``
``-> inference -> unresolved``

Evidence-level and provenance rules (issue #1460 acceptance criteria):
- ``live_original`` -> standalone ``E3`` (``verified``), and is the **only**
  rung that may set ``is_original_source=True``.
- ``official_mirror`` and primary ``archive_snapshot`` -> standalone ``E3``
  (``verified``) against an authoritative copy, always with
  ``is_original_source=False`` (mirrors/archives never impersonate the live
  original, even when anchored on a 410 ``unresolved_source``).
- ``index_metadata`` (RSS/search) -> ``metadata_only`` ``E1`` (``partial``):
  a snippet never settles a claim and never stops the ladder from checking
  archives or secondary reports.
- Secondary ``archive_snapshot`` (e.g. toolbar-injected) -> ``E1`` (``partial``).
- ``secondary_quotation`` -> ``E1`` alone, or one ``E2`` (``corroborated``)
  when >=2 distinct, non-contradicting source groups corroborate.  Origin
  groups always come from ``FixtureBundle.effective_relations()`` plus shared
  ``source_id`` so reposts/mirrors cannot inflate corroboration.
- ``inference`` -> ``E0`` (``unverified``) only when no captured source exists.
- ``unresolved`` -> when no captured source and no inference exist, emits
  ``unresolved`` (with an ``E0`` failure record if an ``unresolved_source``
  fixture exists, otherwise no evidence).  Known contradictions among cited
  source groups also force ``unresolved`` — never a settled conclusion.
- Optional ``ReproductionInput`` mints ``E4`` (``verified``) only with a
  ``sha256:`` artifact digest, >=1 hash-verified in-scope snapshot, and a
  reproduction-method note; ``E4`` never marks a source as the live original.

Purity and failure traceability:
- All dataclasses, validators, ladder transitions, and report builders are
  pure functions: no network, filesystem, randomness, or wall-clock reads.
- ``recover_with_providers`` queries every registered provider in ladder order
  (supporting deferred relations and ``ProviderRetrieval`` envelopes) before
  running one pure adjudication pass, so a lower-rung contradicting provider is
  never silently skipped after a higher-rung primary capture.
- Provider exceptions are captured as structured ``provider_exception``
  failures (never silently passed), while contract or hash violations raise
  :class:`InvestigationRecoveryError` immediately.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from trustforge.investigation_contract import (
    Claim,
    Evidence,
    InvestigationContractError,
    InvestigationRequest,
    SourceRelation,
)
from trustforge.investigation_fixtures import (
    FixtureBundle,
    InvestigationFixtureError,
    SourceFixture,
)
from trustforge.investigation_recovery_models import (
    ATTEMPT_AVAILABILITY,
    ATTEMPT_OUTCOMES,
    CATEGORY_RUNG,
    DEFAULT_GENERATED_AT,
    LEVEL_RANK,
    MAX_COLLECTION_ITEMS,
    RECOVERY_FAILURE_REASONS,
    RECOVERY_RUNGS,
    RECOVERY_SCHEMA,
    REPRODUCTION_RUNG,
    RETRIEVAL_RUNGS,
    RUNG_CATEGORIES,
    RUNG_RANK,
    RUNG_RETRIEVAL_METHODS,
    ClaimRecoveryResult,
    InferenceInput,
    InvestigationRecoveryError,
    ProviderRetrieval,
    RecoveryAttempt,
    RecoveryBatchResult,
    RecoveryFailure,
    ReproductionInput,
    bounded_id,
    build_recovery_report,
    check_choice,
    check_iso,
    check_sequence,
    check_urls,
    fixture_url_components,
    origin_groups,
    safe_detail,
)

__all__ = [
    "ATTEMPT_AVAILABILITY",
    "ATTEMPT_OUTCOMES",
    "ClaimRecoveryResult",
    "FixtureRecoveryProvider",
    "InferenceInput",
    "InvestigationRecoveryError",
    "PROVIDER_RUNGS",
    "ProviderRetrieval",
    "RECOVERY_FAILURE_REASONS",
    "RECOVERY_RUNGS",
    "RECOVERY_SCHEMA",
    "REPRODUCTION_RUNG",
    "RETRIEVAL_RUNGS",
    "RUNG_CATEGORIES",
    "RUNG_RETRIEVAL_METHODS",
    "RecoveryAttempt",
    "RecoveryBatchResult",
    "RecoveryFailure",
    "RecoveryProvider",
    "ReproductionInput",
    "recover_claim",
    "recover_request",
    "recover_with_providers",
]


# ---------------------------------------------------------------------------
# Provider port (IO boundary) and offline fixture adapter
# ---------------------------------------------------------------------------

# Providers may serve the five retrieval rungs or the terminal unresolved
# lookup.  ``inference`` is never a provider rung: callers supply it explicitly
# via ``InferenceInput`` so no connector can silently mint E0 assertions.
PROVIDER_RUNGS: tuple[str, ...] = (*RETRIEVAL_RUNGS, "unresolved")


@runtime_checkable
class RecoveryProvider(Protocol):
    """Boundary port wrapping an existing connector, archive, or fixture set.

    ``rung`` must be one of ``PROVIDER_RUNGS`` (``inference`` is rejected;
    pass ``InferenceInput`` instead).  Optional ``retrieval_method`` overrides
    the rung's default method (must belong to that rung, e.g. ``search_index``
    for ``index_cache``).  ``retrieve`` returns either a ``list``/``tuple`` of
    ``SourceFixture`` or a :class:`ProviderRetrieval` bundling fixtures with
    deferred relations.  Transient exceptions are recorded as structured
    ``provider_exception`` failures; ``InvestigationContractError`` subclasses
    always abort recovery.
    """

    rung: str

    def retrieve(
        self, request: InvestigationRequest, claim: Claim
    ) -> Sequence[SourceFixture] | ProviderRetrieval:
        """Return candidate fixtures (and optional relations) for this rung."""
        ...


@dataclass(frozen=True, slots=True)
class FixtureRecoveryProvider:
    """Offline :class:`RecoveryProvider` over an existing fixture collection."""

    rung: str
    fixtures: tuple[SourceFixture, ...]
    target_urls: tuple[str, ...] = ()
    relations: tuple[SourceRelation, ...] = ()
    retrieval_method: str = ""

    def __post_init__(self) -> None:
        check_choice("rung", self.rung, PROVIDER_RUNGS)
        fixtures = check_sequence("fixtures", self.fixtures, SourceFixture)
        object.__setattr__(self, "fixtures", fixtures)
        category = RUNG_CATEGORIES.get(self.rung)
        for fixture in fixtures:
            if category is not None and fixture.category != category:
                raise InvestigationRecoveryError(
                    f"provider rung {self.rung!r} cannot serve category {fixture.category!r}"
                )
        object.__setattr__(self, "target_urls", check_urls("target_urls", self.target_urls))
        object.__setattr__(
            self, "relations", check_sequence("relations", self.relations, SourceRelation)
        )
        if self.retrieval_method:
            check_choice(
                "retrieval_method", self.retrieval_method, RUNG_RETRIEVAL_METHODS[self.rung]
            )

    def retrieve(
        self, request: InvestigationRequest, claim: Claim
    ) -> Sequence[SourceFixture] | ProviderRetrieval:
        """Return in-scope fixtures plus relations not dropped by ``target_urls``.

        Only relations touching fixtures owned by this provider that were
        filtered out by ``target_urls`` are omitted.  External endpoints are
        preserved; when ``target_urls`` is non-empty, relations use union
        semantics (``scoped_to_fixtures=True``) and endpoints missing from all
        providers are pruned in the final pass.  With empty ``target_urls``,
        relations stay strict and unknown endpoints fail closed.
        """
        components = fixture_url_components(self.fixtures)
        targets = set(self.target_urls)
        selected = tuple(
            sorted(
                (f for f in self.fixtures if not targets or (components[f.fixture_id] & targets)),
                key=lambda f: (f.retrieved_at, f.fixture_id),
            )
        )
        owned_sids = {f.snapshot.snapshot_id for f in self.fixtures if f.snapshot is not None}
        selected_sids = {f.snapshot.snapshot_id for f in selected if f.snapshot is not None}
        dropped_sids = owned_sids - selected_sids
        scoped_relations = tuple(
            r for r in self.relations
            if r.from_snapshot not in dropped_sids and r.to_snapshot not in dropped_sids
        )
        if scoped_relations:
            return ProviderRetrieval(
                fixtures=selected, relations=scoped_relations,
                scoped_to_fixtures=bool(self.target_urls),
            )
        return selected


# ---------------------------------------------------------------------------
# Pure recovery ladder orchestration
# ---------------------------------------------------------------------------


def _scope_bundle(
    scope_id: str,
    bundle: FixtureBundle | None,
    fixtures: Sequence[SourceFixture],
    relations: Sequence[SourceRelation],
) -> FixtureBundle:
    fixture_items = check_sequence("fixtures", fixtures, SourceFixture)
    relation_items = check_sequence("relations", relations, SourceRelation)
    if bundle is not None:
        if not isinstance(bundle, FixtureBundle):
            raise InvestigationRecoveryError("bundle must be a FixtureBundle or None")
        if fixture_items or relation_items:
            raise InvestigationRecoveryError("pass either bundle or fixtures/relations, not both")
        return bundle
    created_at = max((f.retrieved_at for f in fixture_items), default=DEFAULT_GENERATED_AT)
    try:
        return FixtureBundle(
            bundle_id=bounded_id("bundle-recovery", scope_id),
            description="Ad-hoc recovery candidate fixtures",
            created_at=created_at,
            fixtures=fixture_items,
            relations=relation_items,
        )
    except InvestigationFixtureError as exc:
        raise InvestigationRecoveryError(f"invalid recovery fixture set: {exc}") from exc


def _earliest_snapshot_key(fixtures: Sequence[SourceFixture]) -> tuple[str, str]:
    """Return ``(retrieved_at, snapshot_id)`` of the earliest captured snapshot."""
    return min(
        (f.retrieved_at, f.snapshot.snapshot_id) for f in fixtures if f.snapshot is not None
    )


def recover_claim(
    claim: Claim,
    *,
    request: InvestigationRequest | None = None,
    bundle: FixtureBundle | None = None,
    fixtures: Sequence[SourceFixture] = (),
    relations: Sequence[SourceRelation] = (),
    target_urls: Sequence[str] = (),
    inference: InferenceInput | None = None,
    reproductions: Sequence[ReproductionInput] = (),
    generated_at: str | None = None,
) -> ClaimRecoveryResult:
    """Pure: run the fixed recovery ladder for one claim over verified fixtures.

    No IO, clock, or network access.  Returns a :class:`ClaimRecoveryResult`
    whose claim status and evidence always satisfy the I1 verification gate.
    """
    if not isinstance(claim, Claim):
        raise InvestigationRecoveryError("claim must be a Claim")
    if request is not None and not isinstance(request, InvestigationRequest):
        raise InvestigationRecoveryError("request must be an InvestigationRequest or None")
    if claim.evidence_ids:
        raise InvestigationRecoveryError(
            f"claim {claim.claim_id} already links evidence_ids; recovery expects an unlinked claim"
        )
    if inference is not None and not isinstance(inference, InferenceInput):
        raise InvestigationRecoveryError("inference must be an InferenceInput or None")
    repro_items = check_sequence("reproductions", reproductions, ReproductionInput)
    explicit_targets = check_urls("target_urls", target_urls)

    active_bundle = _scope_bundle(claim.claim_id, bundle, fixtures, relations)
    effective_relations = active_bundle.effective_relations()
    snapshot_map = active_bundle.snapshot_map
    group_of, forbidden_pairs = origin_groups(
        [s for s in snapshot_map.values()], effective_relations
    )

    components = fixture_url_components(active_bundle.fixtures)
    target_set = set(explicit_targets)
    if explicit_targets:
        scoped = tuple(f for f in active_bundle.fixtures if components[f.fixture_id] & target_set)
        resolved_targets = explicit_targets
    else:
        scoped = active_bundle.fixtures
        resolved_targets = _infer_targets(scoped)

    scoped_snapshots = {f.snapshot.snapshot_id: f for f in scoped if f.snapshot is not None}
    captured_urls: set[str] = set()
    for f in scoped:
        if f.snapshot is not None:
            captured_urls.update(components[f.fixture_id])

    attempts: list[RecoveryAttempt] = []
    evidences: list[Evidence] = []
    artifact_digests: list[str] = []
    selected_sids: set[str] = set()
    primary_rung: str | None = None
    fallback_rung: str | None = None
    has_captured_evidence = False
    inference_used = False

    def _selected_groups() -> set[str]:
        return {group_of[sid] for sid in selected_sids}

    def _groups_conflict(left: str, right: str) -> bool:
        return left != right and frozenset((left, right)) in forbidden_pairs

    def _rung_has_contradiction(rung: str) -> bool:
        chosen_groups = _selected_groups()
        category = RUNG_CATEGORIES[rung]
        return any(
            f.category == category
            and f.snapshot is not None
            and any(_groups_conflict(group_of[f.snapshot.snapshot_id], g) for g in chosen_groups)
            for f in scoped
        )

    def _add_evidence(ev: Evidence, *, sids: Sequence[str] = (), captured: bool = True) -> None:
        nonlocal has_captured_evidence
        evidences.append(ev)
        selected_sids.update(sids)
        if captured:
            has_captured_evidence = True

    def _fixture_evidence(f: SourceFixture, rung: str, note: str) -> Evidence:
        eid = bounded_id("ev", claim.claim_id, rung, f.fixture_id)
        try:
            return f.to_evidence(evidence_id=eid, claim_id=claim.claim_id, note=note)
        except InvestigationFixtureError as exc:
            raise InvestigationRecoveryError(
                f"fixture {f.fixture_id} cannot mint {rung} evidence: {exc}"
            ) from exc

    def _attempt(
        f: SourceFixture, rung: str, outcome: str, *, evidence_id: str = "",
        evidence_level: str = "", failure_reason: str = "", is_original_source: bool = False,
        detail: str = "", failures: tuple[RecoveryFailure, ...] = (),
    ) -> None:
        attempts.append(
            RecoveryAttempt(
                rung=rung, retrieval_method=f.retrieval_method, outcome=outcome,
                availability=f.availability, fixture_id=f.fixture_id,
                snapshot_id=f.snapshot.snapshot_id if f.snapshot is not None else "",
                evidence_id=evidence_id, evidence_level=evidence_level,
                http_status=f.http_status, failure_reason=failure_reason,
                is_original_source=is_original_source,
                detail=safe_detail(detail) if detail else "", failures=failures,
            )
        )

    def _fail(
        rung: str, *, availability: str, reason: str, fixture_id: str = "",
        snapshot_id: str = "", http_status: int | None = None, detail: str = "",
        retrieval_method: str | None = None,
    ) -> None:
        method = retrieval_method or RUNG_RETRIEVAL_METHODS[rung][0]
        failure = RecoveryFailure(
            rung=rung, retrieval_method=method, failure_reason=reason,
            availability=availability, fixture_id=fixture_id,
            http_status=http_status, detail=safe_detail(detail),
        )
        attempts.append(
            RecoveryAttempt(
                rung=rung, retrieval_method=method, outcome="failed",
                availability=availability, fixture_id=fixture_id, snapshot_id=snapshot_id,
                http_status=http_status, failure_reason=reason,
                detail=safe_detail(detail), failures=(failure,),
            )
        )

    def _skip(rung: str, detail: str) -> None:
        attempts.append(
            RecoveryAttempt(
                rung=rung, retrieval_method=RUNG_RETRIEVAL_METHODS[rung][0],
                outcome="skipped", availability="not_attempted", detail=detail,
            )
        )

    def _candidates(rung: str) -> list[SourceFixture]:
        category = RUNG_CATEGORIES[rung]
        return sorted(
            (f for f in scoped if f.category == category),
            key=lambda f: (f.retrieved_at, f.fixture_id),
        )

    def _check_unverified(rung: str, cands: Sequence[SourceFixture]) -> list[SourceFixture]:
        verified: list[SourceFixture] = []
        for f in cands:
            if f.has_verified_payload:
                verified.append(f)
            else:
                assert f.snapshot is not None
                _fail(
                    rung,
                    availability=f.availability,
                    reason="payload_unverified",
                    fixture_id=f.fixture_id,
                    snapshot_id=f.snapshot.snapshot_id,
                    http_status=f.http_status,
                    detail=(
                        f"fixture {f.fixture_id} payload is not loaded/hash-verified; "
                        "load via load_fixture_bundle or with_payload before recovery"
                    ),
                    retrieval_method=f.retrieval_method,
                )
        return verified

    # -- Rung 1: live -------------------------------------------------------
    live_cands = _candidates("live")
    if live_cands:
        verified_live = _check_unverified("live", live_cands)
        for f in verified_live:
            assert f.snapshot is not None
            ev = _fixture_evidence(f, "live", f"live original captured at {f.retrieved_at}")
            _add_evidence(ev, sids=(f.snapshot.snapshot_id,))
            _attempt(
                f, "live", "selected", evidence_id=ev.evidence_id, evidence_level="E3",
                is_original_source=True, detail="live original source recovered",
            )
        if verified_live:
            primary_rung = "live"
    else:
        if explicit_targets:
            anchor_urls = set(explicit_targets)
        elif captured_urls:
            anchor_urls = captured_urls
        else:
            anchor_urls = {f.requested_url for f in scoped if f.category == "unresolved_source"}
        anchors = [
            f for f in _candidates("unresolved")
            if f.requested_url in anchor_urls or (f.canonical_url and f.canonical_url in anchor_urls)
        ]
        if anchors:
            for anchor in anchors:
                _fail(
                    "live", availability=anchor.availability, reason=anchor.failure_reason,
                    fixture_id=anchor.fixture_id, http_status=anchor.http_status,
                    detail=(
                        f"original source unavailable ({anchor.availability}): "
                        f"{anchor.failure_reason}"
                    ),
                    retrieval_method="live_http",
                )
        else:
            _fail("live", availability="not_found", reason="no_candidate")

    # -- Rungs 2-4: official_mirror -> index_cache -> archive ---------------
    for rung in ("official_mirror", "index_cache", "archive"):
        if primary_rung is not None and not _rung_has_contradiction(rung):
            _skip(rung, f"settled_by:{primary_rung}")
            continue
        cands = _candidates(rung)
        if not cands:
            _fail(rung, availability="not_found", reason="no_candidate")
            continue
        for f in _check_unverified(rung, cands):
            assert f.snapshot is not None
            sid = f.snapshot.snapshot_id
            if rung == "index_cache":
                ev = _fixture_evidence(
                    f, rung, f"index metadata only ({f.retrieval_method}); not original content"
                )
                _add_evidence(ev, sids=(sid,))
                fallback_rung = fallback_rung or rung
                _attempt(
                    f, rung, "partial", evidence_id=ev.evidence_id, evidence_level="E1",
                    detail="metadata/snippet only; continuing ladder for full source",
                )
            elif f.evidence_level == "E3":
                ev = _fixture_evidence(
                    f, rung, f"authoritative {f.category} copy of {f.canonical_url}; not live original"
                )
                _add_evidence(ev, sids=(sid,))
                fallback_rung = fallback_rung or rung
                primary_rung = primary_rung or rung
                _attempt(
                    f, rung, "selected", evidence_id=ev.evidence_id, evidence_level="E3",
                    detail=f"authoritative {f.category} recovered (not original source)",
                )
            else:
                ev = _fixture_evidence(
                    f, rung, "secondary/modified archive capture; cannot verify as primary"
                )
                _add_evidence(ev, sids=(sid,))
                fallback_rung = fallback_rung or rung
                _attempt(
                    f, rung, "partial", evidence_id=ev.evidence_id, evidence_level="E1",
                    detail="secondary archive capture (E1); continuing ladder",
                )

    # -- Rung 5: secondary_quote --------------------------------------------
    rung = "secondary_quote"
    if primary_rung is not None and not _rung_has_contradiction(rung):
        _skip(rung, f"settled_by:{primary_rung}")
    else:
        cands = _candidates(rung)
        if not cands:
            _fail(rung, availability="not_found", reason="no_candidate")
        else:
            verified = _check_unverified(rung, cands)
            if verified:
                by_group: dict[str, list[SourceFixture]] = {}
                for f in verified:
                    assert f.snapshot is not None
                    by_group.setdefault(group_of[f.snapshot.snapshot_id], []).append(f)
                ordered_groups = sorted(
                    by_group, key=lambda g: (_earliest_snapshot_key(by_group[g]), g)
                )
                accepted: list[str] = []
                blocked: dict[str, tuple[str, ...]] = {}
                chosen_groups = _selected_groups()
                for group in ordered_groups:
                    blockers = tuple(
                        other for other in (*sorted(chosen_groups), *accepted)
                        if _groups_conflict(group, other)
                    )
                    if blockers:
                        blocked[group] = blockers
                    else:
                        accepted.append(group)

                if len(accepted) >= 2:
                    rep_sids = tuple(_earliest_snapshot_key(by_group[g])[1] for g in accepted)
                    rep_by_group = dict(zip(accepted, rep_sids))
                    e2_id = bounded_id("ev", claim.claim_id, "e2", *rep_sids)
                    try:
                        e2 = Evidence(
                            evidence_id=e2_id,
                            claim_id=claim.claim_id,
                            level="E2",
                            snapshot_ids=rep_sids,
                            independence="independent",
                            note=(
                                f"{len(rep_sids)} independent secondary source groups "
                                "corroborate the claim"
                            ),
                        )
                    except InvestigationContractError as exc:
                        raise InvestigationRecoveryError(f"cannot build E2: {exc}") from exc
                    _add_evidence(e2)
                    primary_rung = primary_rung or rung
                    for f in verified:
                        assert f.snapshot is not None
                        sid = f.snapshot.snapshot_id
                        group = group_of[sid]
                        if sid in rep_sids:
                            selected_sids.add(sid)
                            _attempt(
                                f, rung, "selected", evidence_id=e2_id, evidence_level="E2",
                                detail="independent secondary corroboration (not original)",
                            )
                        elif group in rep_by_group:
                            _attempt(
                                f, rung, "skipped",
                                detail=f"deduplicated_same_origin:{rep_by_group[group]}",
                            )
                        else:
                            ev1 = _fixture_evidence(
                                f, rung, "secondary quotation contradicting corroborated group"
                            )
                            _add_evidence(ev1, sids=(sid,))
                            _attempt(
                                f, rung, "partial", evidence_id=ev1.evidence_id, evidence_level="E1",
                                detail=(
                                    "contradicts corroborated source group(s): "
                                    + ",".join(blocked[group])
                                ),
                            )
                else:
                    for f in verified:
                        assert f.snapshot is not None
                        sid = f.snapshot.snapshot_id
                        ev1 = _fixture_evidence(
                            f, rung, "single secondary quotation; not independently checked"
                        )
                        _add_evidence(ev1, sids=(sid,))
                        fallback_rung = fallback_rung or rung
                        group = group_of[sid]
                        detail = "single secondary quotation (E1); not original source"
                        if group in blocked:
                            detail = (
                                "contradicts recovered source group(s): " + ",".join(blocked[group])
                            )
                        _attempt(
                            f, rung, "partial", evidence_id=ev1.evidence_id, evidence_level="E1",
                            detail=detail,
                        )

    # -- Optional E4 reproduction over verified in-scope snapshots ----------
    for rep in sorted(repro_items, key=lambda r: (r.reproduced_from, r.snapshot_ids)):
        for sid in rep.snapshot_ids:
            source_fixture = scoped_snapshots.get(sid)
            if source_fixture is None or not source_fixture.has_verified_payload:
                raise InvestigationRecoveryError(
                    f"reproduction references unknown, out-of-scope, or unverified snapshot {sid!r}"
                )
        eid = bounded_id("ev", claim.claim_id, REPRODUCTION_RUNG, rep.reproduced_from)
        try:
            ev4 = Evidence(
                evidence_id=eid,
                claim_id=claim.claim_id,
                level="E4",
                snapshot_ids=rep.snapshot_ids,
                reproduced_from=rep.reproduced_from,
                note=rep.note,
            )
        except InvestigationContractError as exc:
            raise InvestigationRecoveryError(f"cannot build E4 evidence: {exc}") from exc
        _add_evidence(ev4, sids=rep.snapshot_ids)
        if rep.reproduced_from not in artifact_digests:
            artifact_digests.append(rep.reproduced_from)

    # -- Rung 6: inference ---------------------------------------------------
    rung = "inference"
    if has_captured_evidence:
        _skip(rung, "captured_source_recovered")
    elif inference is not None:
        e0_id = bounded_id("ev", claim.claim_id, rung)
        try:
            e0 = Evidence(
                evidence_id=e0_id,
                claim_id=claim.claim_id,
                level="E0",
                snapshot_ids=(),
                note=safe_detail(f"inference ({inference.method}): {inference.rationale}"),
            )
        except InvestigationContractError as exc:
            raise InvestigationRecoveryError(f"cannot build inference E0: {exc}") from exc
        evidences.append(e0)
        inference_used = True
        fallback_rung = fallback_rung or rung
        attempts.append(
            RecoveryAttempt(
                rung=rung, retrieval_method="inference", outcome="selected",
                availability="not_found", evidence_id=e0_id, evidence_level="E0",
                detail=safe_detail(inference.rationale),
            )
        )
    else:
        _fail(rung, availability="not_found", reason="no_inference_available")

    # -- Rung 7: unresolved --------------------------------------------------
    rung = "unresolved"
    if has_captured_evidence or inference_used:
        current_max = max((e.level for e in evidences), key=lambda lvl: LEVEL_RANK[lvl])
        _skip(rung, f"evidence_recovered:{current_max}")
    else:
        unres = _candidates(rung)
        if unres:
            for f in unres:
                ev0 = _fixture_evidence(
                    f, rung, f"terminal {f.availability} record: {f.failure_reason}"
                )
                evidences.append(ev0)
                fallback_rung = fallback_rung or rung
                failure = RecoveryFailure(
                    rung=rung, retrieval_method="unresolved", failure_reason=f.failure_reason,
                    availability=f.availability, fixture_id=f.fixture_id, http_status=f.http_status,
                    detail=f"source unrecovered ({f.availability}): {f.failure_reason}",
                )
                _attempt(
                    f, rung, "selected", evidence_id=ev0.evidence_id, evidence_level="E0",
                    failure_reason=f.failure_reason,
                    detail=f"no captured source; recorded {f.failure_reason}", failures=(failure,),
                )
        else:
            _fail(rung, availability="not_found", reason="no_source_found")

    # -- Final disposition + I1 gate ----------------------------------------
    cited_set = {sid for e in evidences for sid in e.snapshot_ids}
    cited_groups = {group_of[sid] for sid in cited_set}
    contested = any(pair <= cited_groups for pair in forbidden_pairs)
    has_e2 = any(e.level == "E2" for e in evidences)
    has_e3 = any(e.level == "E3" for e in evidences)
    has_e4 = any(e.level == "E4" for e in evidences)
    has_e1 = any(e.level == "E1" for e in evidences)

    if contested:
        status = "unresolved"
        settled_rung = "unresolved"
    elif has_e3:
        status = "verified"
        assert primary_rung is not None
        settled_rung = primary_rung
    elif has_e4:
        status = "verified"
        settled_rung = REPRODUCTION_RUNG
    elif has_e2:
        status = "corroborated"
        assert primary_rung is not None
        settled_rung = primary_rung
    elif has_e1 or inference_used:
        status = "unverified"
        settled_rung = fallback_rung or "unresolved"
    else:
        status = "unresolved"
        settled_rung = "unresolved"

    recovered_claim = Claim(
        claim_id=claim.claim_id,
        investigation_id=claim.investigation_id,
        text=claim.text,
        status=status,
        evidence_ids=tuple(e.evidence_id for e in evidences),
    )
    cited_snapshots = tuple(
        f.snapshot
        for f in sorted(
            (f for f in scoped if f.snapshot is not None and f.snapshot.snapshot_id in cited_set),
            key=lambda f: (RUNG_RANK[CATEGORY_RUNG[f.category]], f.retrieved_at, f.fixture_id),
        )
        if f.snapshot is not None
    )
    cited_relations = tuple(
        r for r in effective_relations if r.from_snapshot in cited_set and r.to_snapshot in cited_set
    )
    is_original = any(a.is_original_source and a.snapshot_id in cited_set for a in attempts)
    evidence_level = (
        max((e.level for e in evidences), key=lambda lvl: LEVEL_RANK[lvl]) if evidences else ""
    )
    if generated_at is not None:
        resolved_generated_at = check_iso("generated_at", generated_at)
    elif request is not None:
        resolved_generated_at = request.created_at
    else:
        resolved_generated_at = max(
            (s.captured_at for s in cited_snapshots), default=DEFAULT_GENERATED_AT
        )

    result = ClaimRecoveryResult(
        claim=recovered_claim,
        evidences=tuple(evidences),
        snapshots=cited_snapshots,
        attempts=tuple(attempts),
        evidence_level=evidence_level,
        settled_rung=settled_rung,
        target_urls=resolved_targets,
        is_original_source=is_original,
        request=request,
        relations=cited_relations,
        artifact_digests=tuple(artifact_digests),
        generated_at=resolved_generated_at,
    )
    if request is not None:
        build_recovery_report(
            report_id=bounded_id("report", claim.claim_id, "recovery"),
            investigation_id=claim.investigation_id,
            request=request,
            claims=(recovered_claim,),
            evidences=result.evidences,
            snapshots=result.snapshots,
            relations=result.relations,
            artifact_digests=result.artifact_digests,
            generated_at=result.generated_at,
        )
    return result


def _infer_targets(scoped: Sequence[SourceFixture]) -> tuple[str, ...]:
    captured = [f for f in scoped if f.snapshot is not None]
    pool = captured or list(scoped)
    ordered = sorted(
        pool, key=lambda f: (RUNG_RANK[CATEGORY_RUNG[f.category]], f.retrieved_at, f.fixture_id)
    )
    seen: set[str] = set()
    urls: list[str] = []
    for f in ordered:
        url = (
            f.requested_url if f.category in {"live_original", "unresolved_source"} else f.canonical_url
        )
        if url and url not in seen:
            seen.add(url)
            urls.append(url)
    return tuple(urls)


# ---------------------------------------------------------------------------
# Multi-claim pure orchestration and provider boundary
# ---------------------------------------------------------------------------


def recover_request(
    request: InvestigationRequest,
    claims: Sequence[Claim],
    *,
    bundle: FixtureBundle | None = None,
    fixtures: Sequence[SourceFixture] = (),
    relations: Sequence[SourceRelation] = (),
    target_urls_by_claim: Mapping[str, Sequence[str]] | None = None,
    inferences: Mapping[str, InferenceInput] | None = None,
    reproductions_by_claim: Mapping[str, Sequence[ReproductionInput]] | None = None,
    generated_at: str | None = None,
) -> RecoveryBatchResult:
    """Pure: recover every claim in ``claims`` and bundle verified timelines.

    ``reproductions_by_claim`` dispatches E4 reproductions strictly per
    ``claim_id`` so one claim's reproduction never leaks onto another claim.
    """
    if not isinstance(request, InvestigationRequest):
        raise InvestigationRecoveryError("request must be an InvestigationRequest")
    claim_items = check_sequence("claims", claims, Claim)
    for name, mapping in (
        ("target_urls_by_claim", target_urls_by_claim),
        ("inferences", inferences),
        ("reproductions_by_claim", reproductions_by_claim),
    ):
        if mapping is not None and not isinstance(mapping, Mapping):
            raise InvestigationRecoveryError(f"{name} must be a mapping or None")

    active_bundle = _scope_bundle(request.request_id, bundle, fixtures, relations)
    results: list[ClaimRecoveryResult] = []
    seen_claims: set[str] = set()
    if len({c.investigation_id for c in claim_items}) > 1:
        raise InvestigationRecoveryError("all claims in one batch must share investigation_id")

    for claim in claim_items:
        if claim.claim_id in seen_claims:
            raise InvestigationRecoveryError(f"duplicate claim_id {claim.claim_id!r}")
        seen_claims.add(claim.claim_id)
        results.append(
            recover_claim(
                claim,
                request=request,
                bundle=active_bundle,
                target_urls=(target_urls_by_claim or {}).get(claim.claim_id, ()),
                inference=(inferences or {}).get(claim.claim_id),
                reproductions=(reproductions_by_claim or {}).get(claim.claim_id, ()),
                generated_at=generated_at,
            )
        )

    verified_fixtures = [
        f for f in active_bundle.recovery_candidates()
        if f.snapshot is not None and f.has_verified_payload
    ]
    included_sids = {f.snapshot.snapshot_id for f in verified_fixtures if f.snapshot}
    relations_out = tuple(
        r for r in active_bundle.effective_relations()
        if r.from_snapshot in included_sids and r.to_snapshot in included_sids
    )
    return RecoveryBatchResult(
        request=request,
        results=tuple(results),
        snapshots=tuple(f.snapshot for f in verified_fixtures if f.snapshot is not None),
        relations=relations_out,
    )


def _merge_provider_fixture(
    item: SourceFixture,
    *,
    provider_name: str,
    collected: list[SourceFixture],
    index_by_id: dict[str, int],
) -> None:
    """O(1) fixture merge; upgrades unloaded fixtures when metadata matches."""
    if len(collected) >= MAX_COLLECTION_ITEMS and item.fixture_id not in index_by_id:
        raise InvestigationRecoveryError(f"collected fixtures exceed {MAX_COLLECTION_ITEMS} items")
    pos = index_by_id.get(item.fixture_id)
    if pos is None:
        index_by_id[item.fixture_id] = len(collected)
        collected.append(item)
        return
    existing = collected[pos]
    if existing == item:
        return
    # SourceFixture.to_dict() excludes payload bytes: identical metadata with a
    # newly verified payload upgrades an unloaded manifest fixture in place.
    if existing.to_dict() != item.to_dict():
        raise InvestigationRecoveryError(
            f"provider {provider_name} returned conflicting fixture_id {item.fixture_id!r}"
        )
    if not existing.has_verified_payload and item.has_verified_payload:
        collected[pos] = item


def recover_with_providers(
    request: InvestigationRequest,
    claim: Claim,
    *,
    providers: Sequence[RecoveryProvider] = (),
    bundle: FixtureBundle | None = None,
    fixtures: Sequence[SourceFixture] = (),
    relations: Sequence[SourceRelation] = (),
    target_urls: Sequence[str] = (),
    inference: InferenceInput | None = None,
    reproductions: Sequence[ReproductionInput] = (),
    generated_at: str | None = None,
) -> ClaimRecoveryResult:
    """Boundary orchestrator: query all registered providers in ladder order.

    Every registered provider is queried (no early short-circuit that could
    hide a lower-rung contradiction), then one pure :func:`recover_claim` pass
    adjudicates evidence levels and contradictions.  Identical shared
    ``relation_id`` definitions across providers are deduplicated; same-ID
    conflicting definitions abort.  Strict ``relations`` (and non-scoped
    ``ProviderRetrieval.relations``) fail closed on unknown endpoints;
    ``scoped_to_fixtures=True`` relations prune endpoints absent from all
    collected provider fixtures.
    Provider ``rung`` must belong to ``PROVIDER_RUNGS`` (``inference`` providers
    are rejected; pass ``inference=InferenceInput(...)`` instead).  Transient
    provider exceptions are recorded as ``provider_exception`` attempts;
    ``InvestigationContractError`` subclasses abort immediately.
    """
    if not isinstance(request, InvestigationRequest):
        raise InvestigationRecoveryError("request must be an InvestigationRequest")
    if not isinstance(claim, Claim):
        raise InvestigationRecoveryError("claim must be a Claim")
    if isinstance(providers, (str, bytes)) or not isinstance(providers, (list, tuple)):
        raise InvestigationRecoveryError("providers must be a sequence of RecoveryProvider")
    by_rung: dict[str, list[tuple[RecoveryProvider, str]]] = {r: [] for r in RECOVERY_RUNGS}
    for provider in providers:
        if not isinstance(provider, RecoveryProvider):
            raise InvestigationRecoveryError(
                f"invalid RecoveryProvider {provider!r}: requires valid 'rung' and 'retrieve'"
            )
        rung = check_choice("provider.rung", provider.rung, PROVIDER_RUNGS)
        method = getattr(provider, "retrieval_method", "") or RUNG_RETRIEVAL_METHODS[rung][0]
        check_choice("provider.retrieval_method", method, RUNG_RETRIEVAL_METHODS[rung])
        by_rung[rung].append((provider, method))

    relations_by_id: dict[str, tuple[SourceRelation, bool]] = {}

    def _merge_relation(rel: SourceRelation, *, scoped: bool) -> None:
        if rel.from_snapshot == rel.to_snapshot:
            raise InvestigationRecoveryError(f"relation {rel.relation_id} must not be a self-loop")
        existing = relations_by_id.get(rel.relation_id)
        if existing is not None:
            if existing[0] != rel:
                raise InvestigationRecoveryError(f"conflicting relation_id {rel.relation_id!r}")
            if existing[1] and not scoped:
                relations_by_id[rel.relation_id] = (rel, False)
            return
        if len(relations_by_id) >= MAX_COLLECTION_ITEMS:
            raise InvestigationRecoveryError("deferred relations exceed size limit")
        relations_by_id[rel.relation_id] = (rel, scoped)

    if bundle is not None:
        if not isinstance(bundle, FixtureBundle):
            raise InvestigationRecoveryError("bundle must be a FixtureBundle or None")
        if fixtures:
            raise InvestigationRecoveryError("pass either bundle or fixtures, not both")
        collected: list[SourceFixture] = list(bundle.fixtures)
        initial_relations = (*bundle.relations, *check_sequence("relations", relations, SourceRelation))
    else:
        initial = _scope_bundle(claim.claim_id, None, fixtures, ())
        collected = list(initial.fixtures)
        initial_relations = check_sequence("relations", relations, SourceRelation)
    for rel in initial_relations:
        _merge_relation(rel, scoped=False)

    index_by_id = {f.fixture_id: idx for idx, f in enumerate(collected)}
    provider_failures: dict[str, list[RecoveryAttempt]] = {}

    for rung in (*RETRIEVAL_RUNGS, "unresolved"):
        for provider, method in by_rung[rung]:
            provider_name = _provider_name(provider)
            try:
                returned = provider.retrieve(request, claim)
            except InvestigationContractError as exc:
                raise InvestigationRecoveryError(
                    f"provider {provider_name} for rung {rung} violated contract: {exc}"
                ) from exc
            except Exception as exc:  # noqa: BLE001 - boundary records transient provider errors
                reason_detail = safe_detail(f"{type(exc).__name__}: {exc}")
                failure = RecoveryFailure(
                    rung=rung, retrieval_method=method, failure_reason="provider_exception",
                    availability="not_found", provider=provider_name,
                    error_type=type(exc).__name__, detail=reason_detail,
                )
                provider_failures.setdefault(rung, []).append(
                    RecoveryAttempt(
                        rung=rung, retrieval_method=method, outcome="error",
                        availability="not_found", failure_reason="provider_exception",
                        detail=reason_detail, failures=(failure,),
                    )
                )
                continue
            if isinstance(returned, ProviderRetrieval):
                for rel in returned.relations:
                    _merge_relation(rel, scoped=returned.scoped_to_fixtures)
                returned = returned.fixtures
            if isinstance(returned, (str, bytes)) or not isinstance(returned, (list, tuple)):
                raise InvestigationRecoveryError(
                    f"provider {provider_name} for rung {rung} must return SourceFixture sequence or ProviderRetrieval"
                )
            if len(returned) > MAX_COLLECTION_ITEMS or len(collected) + len(returned) > MAX_COLLECTION_ITEMS:
                raise InvestigationRecoveryError("provider returned too many fixtures")
            for item in returned:
                if not isinstance(item, SourceFixture):
                    raise InvestigationRecoveryError(
                        f"provider {provider_name} returned non-SourceFixture {type(item).__name__}"
                    )
                expected_category = RUNG_CATEGORIES.get(rung)
                if expected_category is not None and item.category != expected_category:
                    raise InvestigationRecoveryError(
                        f"provider {provider_name} for rung {rung} returned category {item.category!r}"
                    )
                _merge_provider_fixture(
                    item, provider_name=provider_name, collected=collected, index_by_id=index_by_id
                )

    collected_sids = {f.snapshot.snapshot_id for f in collected if f.snapshot is not None}
    final_relations = tuple(
        rel for rel, scoped in relations_by_id.values()
        if not scoped or (rel.from_snapshot in collected_sids and rel.to_snapshot in collected_sids)
    )
    result = recover_claim(
        claim,
        request=request,
        fixtures=tuple(collected),
        relations=final_relations,
        target_urls=target_urls,
        inference=inference,
        reproductions=reproductions,
        generated_at=generated_at,
    )
    if not provider_failures:
        return result

    merged: list[RecoveryAttempt] = []
    for rung in RECOVERY_RUNGS:
        rung_attempts = [a for a in result.attempts if a.rung == rung]
        errors = provider_failures.get(rung, [])
        if errors and all(
            a.outcome == "failed" and a.failure_reason == "no_candidate" for a in rung_attempts
        ):
            merged.extend(errors)
        else:
            merged.extend(rung_attempts)
            merged.extend(errors)
    return replace(result, attempts=tuple(merged))


def _provider_name(provider: Any) -> str:
    raw = getattr(provider, "name", None) or type(provider).__name__
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(raw)).strip("-._")
    if not cleaned or not cleaned[0].isascii() or not cleaned[0].isalnum():
        cleaned = f"provider-{cleaned}"
    return cleaned[:128]
