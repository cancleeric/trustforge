"""Investigation Mode I7: pure QA auditors for citations, provenance, and gates (#1464).

Extracted from :mod:`trustforge.investigation_golden_qa` so each module stays well
below the single-file size budget.  All functions here are pure and offline:
no network, filesystem, clock, or randomness reads.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any, Mapping, Sequence

from trustforge.investigation_cli import validate_as_of, validate_url
from trustforge.investigation_contract import InvestigationContractError, SourceRelation
from trustforge.investigation_fixtures import FixtureBundle, SourceFixture, sha256_digest
from trustforge.investigation_recovery_models import LEVEL_RANK, UnionFind
from trustforge.investigation_report import InvestigationReportDocument
from trustforge.investigation_report_models import ClaimReport

_SHA256 = re.compile(r"sha256:[0-9a-f]{64}\Z", re.ASCII)
_AFFIRMATIVE_HEADLINE = re.compile(r"(?i)^\s*(verified|corroborated)\b")
_TOKEN_RE = re.compile(r"[a-z0-9]+(?:\.[0-9]+)?")
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0003134f]+")
_STOPWORDS = frozenset({"the", "and", "for", "with", "from", "that", "this", "are", "was", "were", "has", "have"})
_CATEGORY_RANK = {
    "live_original": 0, "official_mirror": 1, "index_metadata": 2,
    "archive_snapshot": 3, "secondary_quotation": 4, "unresolved_source": 5,
}
_BLOCKING_AFFIRMATIVE_UNKNOWNS = frozenset(
    {"no_evidence", "no_captured_source", "insufficient_evidence", "unresolved_contradiction"}
)


@dataclass(frozen=True, slots=True)
class CitationCheck:
    """Audit result for one cited ``(claim, evidence, snapshot)`` reference."""

    claim_id: str
    evidence_id: str
    snapshot_id: str
    evidence_level: str
    stance: str
    is_original_source: bool
    exists_in_bundle: bool
    exists_in_timeline: bool
    hash_verified: bool
    uri_traceable: bool
    timestamp_valid: bool
    claim_relevant: bool
    failures: tuple[str, ...] = ()

    @property
    def valid(self) -> bool:
        return not self.failures

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id, "evidence_id": self.evidence_id,
            "snapshot_id": self.snapshot_id, "evidence_level": self.evidence_level,
            "stance": self.stance, "is_original_source": self.is_original_source,
            "exists_in_bundle": self.exists_in_bundle, "exists_in_timeline": self.exists_in_timeline,
            "hash_verified": self.hash_verified, "uri_traceable": self.uri_traceable, "timestamp_valid": self.timestamp_valid,
            "claim_relevant": self.claim_relevant, "valid": self.valid,
            "failures": list(self.failures),
        }


def normalize_scope_url(url: str) -> str:
    """Match I6 URL identity: strip fragment and lowercase scheme/host."""
    try:
        return validate_url(url, field_name="scope_url")
    except (InvestigationContractError, ValueError):
        return url.partition("#")[0]


def _has_cjk(text: Any) -> bool:
    return isinstance(text, str) and bool(_CJK_RUN_RE.search(text))


def _content_tokens(text: Any) -> set[str]:
    if not isinstance(text, str):
        return set()
    tokens = {t for t in _TOKEN_RE.findall(text.lower()) if len(t) >= 3 and t not in _STOPWORDS}
    for run in _CJK_RUN_RE.findall(text):
        if len(run) > 1:
            tokens.update(run[i : i + 2] for i in range(len(run) - 1))
        else:
            tokens.add(run)
    return tokens


def normalized_url_components(fixtures: Sequence[SourceFixture]) -> dict[str, frozenset[str]]:
    """Connected components over normalized ``requested_url`` / ``canonical_url``."""
    pairs = [
        (normalize_scope_url(fx.requested_url), normalize_scope_url(fx.canonical_url) if fx.canonical_url else "")
        for fx in fixtures
    ]
    urls = {u for pair in pairs for u in pair if u}
    uf = UnionFind(urls)
    for req, canon in pairs:
        if canon:
            uf.union(req, canon)
    members: dict[str, set[str]] = {}
    for url in urls:
        members.setdefault(uf.find(url), set()).add(url)
    frozen = {root: frozenset(m) for root, m in members.items()}
    return {fx.fixture_id: frozen[uf.find(req)] for fx, (req, _) in zip(fixtures, pairs)}


def scope_fixtures(
    fixtures: Sequence[SourceFixture], target_urls: Sequence[str]
) -> tuple[SourceFixture, ...]:
    """Restrict fixtures to the union of normalized target URL components."""
    if not target_urls:
        return ()
    components = normalized_url_components(fixtures)
    targets = {normalize_scope_url(u) for u in target_urls}
    return tuple(f for f in fixtures if components[f.fixture_id] & targets)


def scoped_snapshot_ids(
    bundle: FixtureBundle | None, target_urls: Sequence[str]
) -> frozenset[str]:
    if bundle is None or not target_urls:
        return frozenset()
    return frozenset(
        f.snapshot.snapshot_id
        for f in scope_fixtures(bundle.fixtures, target_urls)
        if f.snapshot is not None
    )


def _infer_bundle_targets(fixtures: Sequence[SourceFixture]) -> tuple[str, ...]:
    """Mirror I3 ``_infer_targets`` when auditing a bare I5 report (no recovery)."""
    captured = [f for f in fixtures if f.snapshot is not None]
    pool = captured or list(fixtures)
    ordered = sorted(pool, key=lambda f: (_CATEGORY_RANK[f.category], f.retrieved_at, f.fixture_id))
    seen: set[str] = set()
    urls: list[str] = []
    for fx in ordered:
        url = fx.requested_url if fx.category in {"live_original", "unresolved_source"} else fx.canonical_url
        if url and url not in seen:
            seen.add(url)
            urls.append(url)
    return tuple(urls)


def _closure_over_records(
    records: Sequence[tuple[str, str, str, frozenset[str]]],
    cited_sids: set[str],
    relations: Sequence[SourceRelation],
) -> frozenset[str]:
    """Shared same-origin closure over ``(sid, source_id, content_hash, url_keys)``."""
    if not cited_sids:
        return frozenset()
    snap_ids = {sid for sid, _, _, _ in records}
    uf = UnionFind(snap_ids)
    by_source: dict[str, str] = {}
    by_hash: dict[str, str] = {}
    by_url: dict[str, str] = {}
    for sid, source_id, content_hash, url_keys in records:
        uf.union(sid, by_source.setdefault(source_id, sid))
        uf.union(sid, by_hash.setdefault(content_hash, sid))
        for key in url_keys:
            uf.union(sid, by_url.setdefault(key, sid))
    for rel in relations:
        if (
            rel.relation in {"same_source_group", "derives_from"} or rel.independence == "same_entity"
        ) and rel.from_snapshot in snap_ids and rel.to_snapshot in snap_ids:
            uf.union(rel.from_snapshot, rel.to_snapshot)
    roots = {uf.find(sid) for sid in cited_sids if sid in snap_ids}
    return frozenset(sid for sid in snap_ids if uf.find(sid) in roots)


def same_origin_closure_sids(
    fixtures: Sequence[SourceFixture],
    cited_sids: set[str],
    relations: Sequence[SourceRelation],
) -> frozenset[str]:
    """Cited snapshots plus same-origin closure over full scoped fixtures.

    ``unresolved_source`` fixtures (``snapshot=None``) still contribute their
    normalized URL bridge, matching I6 ``build_report``.  Out-of-scope relation
    endpoints are ignored rather than raising ``KeyError``.
    """
    if not cited_sids:
        return frozenset()
    components = normalized_url_components(fixtures)
    records = [
        (fx.snapshot.snapshot_id, fx.snapshot.source_id, fx.snapshot.content_hash, components[fx.fixture_id])
        for fx in fixtures if fx.snapshot is not None
    ]
    return _closure_over_records(records, cited_sids, relations)


def _timeline_closure_sids(
    timeline: Sequence[Any], cited_sids: set[str], relations: Sequence[SourceRelation]
) -> frozenset[str]:
    records = [
        (
            t.snapshot_id, t.source_id, t.content_hash,
            frozenset(u for u in (normalize_scope_url(t.uri), normalize_scope_url(t.canonical_url) if t.canonical_url else "") if u),
        )
        for t in timeline
    ]
    return _closure_over_records(records, cited_sids, relations)


def audit_timeline_closure(
    doc: InvestigationReportDocument,
    bundle: FixtureBundle | None,
    target_urls: Sequence[str],
) -> tuple[str, ...]:
    """Verify timeline closure, temporal bound, and every entry's bundle integrity."""
    cited = {sid for claim in doc.claims for sid in claim.snapshot_ids}
    actual = {t.snapshot_id for t in doc.timeline}
    violations: list[str] = []
    try:
        as_of = validate_as_of(getattr(doc, "as_of", None))
    except (InvestigationContractError, ValueError):
        as_of = ""
        violations.append("timeline_invalid_as_of")

    if bundle is not None:
        scoped = scope_fixtures(bundle.fixtures, target_urls) if target_urls else ()
        scoped_sids = {f.snapshot.snapshot_id for f in scoped if f.snapshot is not None}
        relations = tuple(r for r in bundle.effective_relations() if r.from_snapshot in scoped_sids and r.to_snapshot in scoped_sids)
        expected = same_origin_closure_sids(scoped, cited, relations)
        fx_by_sid = {f.snapshot.snapshot_id: f for f in scoped if f.snapshot is not None}
    else:
        relations = tuple(r for r in doc.effective_relations if r.from_snapshot in actual and r.to_snapshot in actual)
        expected = _timeline_closure_sids(doc.timeline, cited, relations)
        fx_by_sid = {}

    if not cited <= actual:
        violations.append(f"timeline_missing_cited:{sorted(cited - actual)}")
    if actual - expected:
        violations.append(f"timeline_unrelated_snapshots:{sorted(actual - expected)}")
    if expected - actual:
        violations.append(f"timeline_missing_same_origin_closure:{sorted(expected - actual)}")

    groups = getattr(doc, "groups", ())
    doc_group_of = {sid: g.group_id for g in groups for sid in g.snapshot_ids}
    doc_group_sids = {g.group_id: set(g.snapshot_ids) for g in groups}
    for entry in doc.timeline:
        sid = entry.snapshot_id
        try:
            if not as_of or validate_as_of(entry.captured_at) > as_of:
                violations.append(f"timeline_captured_after_as_of:{sid}")
        except (InvestigationContractError, ValueError):
            violations.append(f"timeline_invalid_captured_at:{sid}")
        if doc_group_of.get(sid) != entry.group_id or sid not in doc_group_sids.get(entry.group_id, set()):
            violations.append(f"timeline_entry_mismatch:{sid}:group_id")
        if bundle is None:
            continue
        fx = fx_by_sid.get(sid)
        if fx is None or fx.snapshot is None:
            violations.append(f"timeline_entry_not_in_bundle_scope:{sid}")
            continue
        snap = fx.snapshot
        payload_ok = fx.has_verified_payload and snap.excerpt.encode("utf-8") in fx.payload
        if not (entry.uri == fx.requested_url == snap.uri):
            violations.append(f"timeline_entry_mismatch:{sid}:uri")
        if not (entry.captured_at == fx.retrieved_at == snap.captured_at):
            violations.append(f"timeline_entry_mismatch:{sid}:captured_at")
        if not (payload_ok and entry.content_hash == fx.content_sha256 == snap.content_hash == sha256_digest(fx.payload)):
            violations.append(f"timeline_entry_mismatch:{sid}:content_hash")
        if not (payload_ok and bool(snap.excerpt) and entry.excerpt == snap.excerpt):
            violations.append(f"timeline_entry_mismatch:{sid}:excerpt")
        if not (entry.source_id == snap.source_id and entry.kind == snap.kind):
            violations.append(f"timeline_entry_mismatch:{sid}:source_or_kind")
        for field in ("category", "availability", "canonical_url", "archived_at", "retrieval_method", "http_status", "retrieved_at"):
            if getattr(entry, field) != getattr(fx, field):
                violations.append(f"timeline_entry_mismatch:{sid}:{field}")
    return tuple(dict.fromkeys(violations))


def audit_citations(
    claim: ClaimReport,
    *,
    bundle: FixtureBundle | None,
    fixture_by_sid: Mapping[str, Any],
    expected: Mapping[str, Any],
    as_of: str,
    target_urls: Sequence[str] | None = None,
    timeline_by_sid: Mapping[str, Any] | None = None,
) -> tuple[CitationCheck, ...]:
    """Audit every cited snapshot for existence, hash, URI/time, and relevance.

    ``as_of`` is required so temporal checks can never be silently skipped.
    Every cited snapshot must be listed in ``required_citations`` with non-blank
    ``excerpt_contains`` keywords, matching ``uri``/``captured_at``/``stance``,
    bidirectional ``is_original_source``, and lexical relevance to ``claim.text``.
    """
    as_of = validate_as_of(as_of)
    required_by_sid = {c["snapshot_id"]: c for c in expected["required_citations"]}
    # Distinguish explicit empty scope () from unspecified scope None (bare I5 report).
    if claim.recovery is not None:
        scope_urls: Sequence[str] | None = claim.recovery.target_urls
    elif target_urls is not None:
        scope_urls = tuple(target_urls)
    elif bundle is not None:
        scope_urls = _infer_bundle_targets(bundle.fixtures)
    else:
        scope_urls = None
    scoped_sids = scoped_snapshot_ids(bundle, scope_urls) if bundle is not None and scope_urls is not None else None
    claim_text = getattr(claim, "text", "")
    claim_tokens = _content_tokens(claim_text)
    claim_cjk = _has_cjk(claim_text)
    linked_ids = set(claim.linked_evidence_ids)
    checks: list[CitationCheck] = []
    seen_sids: set[str] = set()

    for ev in claim.evidences:
        for sid in ev.snapshot_ids:
            seen_sids.add(sid)
            failures: list[str] = []
            fx = fixture_by_sid.get(sid)
            snap = fx.snapshot if fx is not None else None
            in_bundle = fx is not None and snap is not None
            entry = timeline_by_sid.get(sid) if timeline_by_sid is not None else None
            in_timeline = entry is not None if timeline_by_sid is not None else True
            exists = in_bundle and in_timeline
            if not in_bundle:
                failures.append("snapshot_missing_from_bundle")
            if not in_timeline:
                failures.append("snapshot_missing_from_timeline")

            hash_ok = False
            if snap is not None and fx is not None:
                actual_hash = sha256_digest(fx.payload) if fx.has_verified_payload else ""
                hash_ok = (
                    exists and fx.has_verified_payload and fx.content_sha256 == snap.content_hash == actual_hash
                    and bool(snap.excerpt) and snap.excerpt.encode("utf-8") in fx.payload
                )
            if not hash_ok:
                failures.append("payload_hash_or_excerpt_unverified")

            req = required_by_sid.get(sid)
            uri_ok = False
            ts_ok = False
            relevant = ev.is_linked and ev.evidence_id in linked_ids and ev.claim_id == claim.claim_id and bool(claim_tokens)
            if not claim_tokens:
                failures.append("empty_or_uninformative_claim_text")
            if snap is not None and fx is not None:
                try:
                    validate_url(snap.uri, field_name="citation.uri")
                    uri_ok = exists and fx.requested_url == snap.uri and (entry is None or entry.uri == snap.uri)
                except (InvestigationContractError, ValueError):
                    uri_ok = False
                try:
                    validate_as_of(snap.captured_at)
                    ts_ok = exists and fx.retrieved_at == snap.captured_at and (
                        not fx.archived_at or fx.archived_at <= snap.captured_at
                    ) and (entry is None or entry.captured_at == snap.captured_at)
                except (InvestigationContractError, ValueError):
                    ts_ok = False
                if entry is not None and (entry.content_hash != snap.content_hash or entry.group_id not in ev.group_ids):
                    hash_ok = False
                    failures.append("timeline_hash_or_group_mismatch")
                # Pure-CJK claims citing non-CJK excerpts rely on explicit keywords;
                # same-script claims must share at least one ASCII/CJK-bigram token.
                if claim_tokens and claim_cjk == _has_cjk(snap.excerpt) and not (claim_tokens & _content_tokens(snap.excerpt)):
                    relevant = False
                    failures.append("claim_text_unrelated_to_citation")
                if req is None:
                    relevant = False
                    failures.append("unlisted_citation_not_in_required_citations")
                else:
                    raw_kws = req["excerpt_contains"]
                    kws_ok = isinstance(raw_kws, list) and bool(raw_kws) and all(isinstance(kw, str) and bool(kw.strip()) for kw in raw_kws)
                    if not kws_ok:
                        relevant = False
                        failures.append("required_citation_missing_excerpt_keywords")
                    if normalize_scope_url(req["uri"]) != normalize_scope_url(snap.uri):
                        uri_ok = False
                        relevant = False
                        failures.append("citation_uri_mismatch")
                    if req["captured_at"] != snap.captured_at:
                        ts_ok = False
                        relevant = False
                        failures.append("citation_captured_at_mismatch")
                    if not kws_ok or ev.stance != req["stance"] or any(kw not in snap.excerpt for kw in raw_kws):
                        relevant = False
                        if kws_ok:
                            failures.append("citation_excerpt_or_stance_mismatch")
                if snap.captured_at > as_of:
                    ts_ok = False
                    relevant = False
                    failures.append("citation_captured_after_as_of")

            if not uri_ok:
                failures.append("uri_not_traceable")
            if not ts_ok:
                failures.append("timestamp_not_traceable")
            if scoped_sids is not None and sid not in scoped_sids:
                relevant = False
                failures.append("citation_outside_target_url_scope")
            if claim.status in {"verified", "corroborated"} and ev.stance == "contradicting":
                relevant = False
                failures.append("affirmative_claim_cites_contradicting_snapshot")
            if not relevant and "citation_not_relevant_to_claim" not in failures:
                failures.append("citation_not_relevant_to_claim")

            checks.append(
                CitationCheck(
                    claim_id=claim.claim_id, evidence_id=ev.evidence_id, snapshot_id=sid,
                    evidence_level=ev.level, stance=ev.stance,
                    is_original_source=ev.is_original_source,
                    exists_in_bundle=in_bundle, exists_in_timeline=in_timeline,
                    hash_verified=hash_ok, uri_traceable=uri_ok, timestamp_valid=ts_ok,
                    claim_relevant=relevant, failures=tuple(dict.fromkeys(failures)),
                )
            )

    # Fail closed when a required citation was dropped from the claim entirely.
    for sid, req in sorted(required_by_sid.items()):
        if sid in seen_sids:
            continue
        fx = fixture_by_sid.get(sid)
        snap = fx.snapshot if fx is not None else None
        in_bundle = fx is not None and snap is not None
        in_timeline = sid in timeline_by_sid if timeline_by_sid is not None else True
        hash_ok = bool(
            in_bundle and in_timeline and snap is not None and fx.has_verified_payload
            and fx.content_sha256 == snap.content_hash == sha256_digest(fx.payload)
        )
        checks.append(
            CitationCheck(
                claim_id=claim.claim_id, evidence_id="", snapshot_id=sid,
                evidence_level="", stance=req["stance"], is_original_source=False,
                exists_in_bundle=in_bundle, exists_in_timeline=in_timeline,
                hash_verified=hash_ok, uri_traceable=False, timestamp_valid=False,
                claim_relevant=False, failures=("required_citation_not_cited_by_claim",),
            )
        )
    # Bidirectional is_original_source check (snapshot-level across citing evidences).
    for req in expected["required_citations"]:
        sid = req["snapshot_id"]
        expected_orig = req["is_original_source"]
        matching = [c for c in checks if c.snapshot_id == sid]
        actual_orig = any(c.is_original_source for c in matching)
        if matching and actual_orig != expected_orig:
            checks = [replace(c, failures=(*c.failures, "citation_original_source_mismatch")) if c.snapshot_id == sid and c.valid else c for c in checks]
    checks.sort(key=lambda c: (c.claim_id, c.evidence_id, c.snapshot_id))
    return tuple(checks)


def _is_valid_live_original_evidence(ev: Any, fixture_by_sid: Mapping[str, Any]) -> bool:
    if not (ev.is_original_source and ev.level == "E3" and ev.is_linked and len(ev.snapshot_ids) == 1):
        return False
    fx = fixture_by_sid.get(ev.snapshot_ids[0])
    if fx is None or fx.snapshot is None or fx.category != "live_original":
        return False
    if not (fx.has_verified_payload and fx.snapshot.kind == "primary" and fx.availability == "available"):
        return False
    return any(
        a.is_original_source and a.rung == "live" and a.outcome == "selected"
        and a.evidence_id == ev.evidence_id and a.snapshot_id == ev.snapshot_ids[0]
        and a.evidence_level == "E3"
        for a in ev.attempts
    )


def audit_original_source_mislabels(
    doc: InvestigationReportDocument, fixture_by_sid: Mapping[str, Any]
) -> tuple[int, tuple[str, ...]]:
    """Count every ``is_original_source=True`` not backed by a standalone live E3."""
    violations: list[str] = []
    for claim in doc.claims:
        valid_eids = {
            ev.evidence_id for ev in claim.evidences
            if _is_valid_live_original_evidence(ev, fixture_by_sid)
        }
        for ev in claim.evidences:
            if ev.is_original_source and ev.evidence_id not in valid_eids:
                violations.append(f"{claim.claim_id}:evidence:{ev.evidence_id}:{ev.level}")
            for att in ev.attempts:
                if not att.is_original_source:
                    continue
                fx = fixture_by_sid.get(att.snapshot_id)
                if not (
                    ev.evidence_id in valid_eids and att.rung == "live" and att.outcome == "selected"
                    and att.evidence_level == "E3" and att.evidence_id == ev.evidence_id
                    and att.snapshot_id in ev.snapshot_ids and fx is not None and fx.category == "live_original"
                ):
                    violations.append(f"{claim.claim_id}:evidence_attempt:{ev.evidence_id}:{att.rung}")
        if claim.recovery is not None:
            recovery_eids = {
                att.evidence_id for att in claim.recovery.attempts
                if att.is_original_source and att.rung == "live" and att.outcome == "selected"
            }
            if bool(claim.recovery.is_original_source) != bool(valid_eids):
                violations.append(f"{claim.claim_id}:recovery.is_original_source_inconsistent")
            if not valid_eids <= recovery_eids:
                violations.append(f"{claim.claim_id}:recovery_missing_original_attempt")
            for att in claim.recovery.attempts:
                if not att.is_original_source:
                    continue
                fx = fixture_by_sid.get(att.snapshot_id)
                owner = next((ev for ev in claim.evidences if ev.evidence_id == att.evidence_id), None)
                if not (
                    att.rung == "live" and att.outcome == "selected" and att.evidence_level == "E3"
                    and att.evidence_id in valid_eids and fx is not None and fx.category == "live_original"
                    and owner is not None and att.snapshot_id in owner.snapshot_ids
                ):
                    violations.append(f"{claim.claim_id}:attempt:{att.rung}:{att.outcome}")
        elif valid_eids:
            violations.append(f"{claim.claim_id}:recovery_missing")
    for entry in doc.timeline:
        if not entry.is_original_source:
            continue
        fx = fixture_by_sid.get(entry.snapshot_id)
        if not (
            entry.category == "live_original" and entry.kind == "primary" and entry.availability == "available"
            and fx is not None and fx.category == "live_original" and fx.has_verified_payload
        ):
            violations.append(f"timeline:{entry.snapshot_id}:{entry.category}")
    return len(violations), tuple(violations)


def audit_unsupported_affirmatives(
    doc: InvestigationReportDocument, fixture_by_sid: Mapping[str, Any]
) -> tuple[int, tuple[str, ...]]:
    """Count affirmative conclusions lacking hash-verified evidence or thresholds."""
    violations: list[str] = []
    artifact_digests = set(getattr(doc, "artifact_digests", ()))
    for claim in doc.claims:
        conclusion = claim.conclusion
        headline = getattr(conclusion, "headline", "")
        affirmative = (
            getattr(conclusion, "is_affirmative", False) is True
            or claim.status in {"verified", "corroborated"}
            or bool(isinstance(headline, str) and _AFFIRMATIVE_HEADLINE.match(headline))
        )
        if not affirmative:
            continue
        reasons = {u.reason for u in claim.unknowns}
        linked = [ev for ev in claim.evidences if ev.is_linked]
        sourced = [ev for ev in linked if ev.is_sourced]
        cited_ok = (
            bool(sourced)
            and all(bool(ev.snapshot_ids) for ev in sourced)
            and all(
                sid in fixture_by_sid
                and fixture_by_sid[sid].snapshot is not None
                and fixture_by_sid[sid].has_verified_payload
                and fixture_by_sid[sid].content_sha256 == fixture_by_sid[sid].snapshot.content_hash
                and sha256_digest(fixture_by_sid[sid].payload) == fixture_by_sid[sid].content_sha256
                for ev in sourced for sid in ev.snapshot_ids
            )
        )
        levels = [getattr(ev, "level", None) for ev in sourced]
        levels_ok = bool(levels) and all(lvl in LEVEL_RANK for lvl in levels)
        actual_max = max(levels, key=lambda lvl: LEVEL_RANK[lvl]) if levels_ok else "invalid"
        e4_ok = all(
            getattr(ev, "level", None) != "E4"
            or (
                isinstance(getattr(ev, "reproduced_from", None), str) and bool(_SHA256.match(ev.reproduced_from))
                and ev.reproduced_from in artifact_digests
                and isinstance(getattr(ev, "note", None), str) and bool(ev.note.strip())
            )
            for ev in linked
        )
        gs = claim.group_summary if isinstance(claim.group_summary, Mapping) else {}
        contra = gs.get("contradicting_group_count", -1)
        indep = gs.get("independent_group_count", -1)
        threshold_ok = False
        if claim.status == "verified":
            threshold_ok = actual_max in {"E3", "E4"} and contra == 0
        elif claim.status == "corroborated":
            threshold_ok = LEVEL_RANK.get(actual_max, -1) >= 2 and indep >= 2 and contra == 0
        if (
            not claim.has_sourced_evidence or not cited_ok or not e4_ok or not threshold_ok
            or actual_max != claim.evidence_level
            or bool(reasons & _BLOCKING_AFFIRMATIVE_UNKNOWNS)
        ):
            violations.append(f"{claim.claim_id}:{claim.status}:{actual_max or 'none'}")
    return len(violations), tuple(violations)


__all__ = [
    "CitationCheck",
    "audit_citations",
    "audit_original_source_mislabels",
    "audit_timeline_closure",
    "audit_unsupported_affirmatives",
    "normalize_scope_url",
    "normalized_url_components",
    "same_origin_closure_sids",
    "scope_fixtures",
    "scoped_snapshot_ids",
]
