"""Investigation Mode I5 report assembly & rendering tests (#1462, offline-only).

Acceptance criteria covered:
- every claim has evidence or an explicit unknown (no evidence, no captured
  source, insufficient E1, unresolved contradiction/source, unknown relation);
- supporting (corroborating), contradicting, and unknown evidence are projected
  side by side with I4 group roles and I1/I4 source relations preserved;
- no affirmative/settled conclusion without linked sourced evidence;
- E0–E4 levels and live-original honesty (mirrors/archives/reposts/E4 are never
  marked as the live original);
- deterministic ``(captured_at, archived_at, retrieved_at, snapshot_id)``
  timeline with availability and source links;
- canonical JSON byte-identical + fixed-layout Markdown golden comparison;
- pure offline operation (no clock, network, or filesystem in the modules).
"""

from __future__ import annotations

import json
import pathlib
import random
import subprocess
import sys
from dataclasses import replace
from typing import Any

import pytest

from trustforge.investigation_contract import (
    Claim,
    Evidence,
    InvestigationReport,
    InvestigationRequest,
    SourceRelation,
    SourceSnapshot,
)
from trustforge.investigation_fixtures import FixtureBundle, SourceFixture, sha256_digest
from trustforge.investigation_recovery import (
    InferenceInput,
    RecoveryBatchResult,
    ReproductionInput,
    recover_request,
)
from trustforge.investigation_relations import (
    RelationAnalysis, SourceDescriptor, SourceGroup, analyze_report, analyze_sources,
)
from trustforge.investigation_report import (
    REPORT_SCHEMA,
    AttemptSummary,
    ClaimConclusion,
    ClaimReport,
    EvidenceSummary,
    InvestigationReportDocument,
    InvestigationReportError,
    RecoverySummary,
    ReportSummary,
    bridge_recovery_relations,
    build_investigation_report,
    build_report_from_recovery,
    render_markdown,
)

FIXTURE_DIR = pathlib.Path(__file__).parent / "fixtures" / "investigation"
GOLDEN_JSON = FIXTURE_DIR / "investigation_report_golden.json"
GOLDEN_MD = FIXTURE_DIR / "investigation_report_golden.md"
SRC_DIR = pathlib.Path(__file__).parent.parent / "src" / "trustforge"
AS_OF = "2026-10-02T13:00:00Z"
REPORT_ID = "rep-i5-golden"

LIVE_URL = "https://aurora.fixture.invalid/announcements/2026-10-01-upgrade"
GONE_URL = "https://aurora.fixture.invalid/announcements/2026-08-01-legacy"
ARCH_URL = "https://aurora.fixture.invalid/announcements/2026-07-01-maintenance"
DRAFT_URL = "https://aurora.fixture.invalid/announcements/2026-09-10-draft"
THIN_URL = "https://aurora.fixture.invalid/announcements/2026-09-20-roadmap"
INFER_URL = "https://aurora.fixture.invalid/announcements/2027-v3-teaser"
EMPTY_URL = "https://aurora.fixture.invalid/announcements/2099-unannounced"
QB_URL = "https://press-b.fixture.invalid/aurora"
QC_URL = "https://press-c.fixture.invalid/aurora"
REPOST_URL = "https://agg.fixture.invalid/aurora"
OCT_URL = "https://press-oct.fixture.invalid/draft"
NOV_URL = "https://critique.fixture.invalid/draft"
REPRO_DIGEST = sha256_digest(b"recomputed: 94/100 = 0.94")


# ---------------------------------------------------------------------------
# Deterministic synthetic I2 bundle + I3 batch (all in memory, zero IO)
# ---------------------------------------------------------------------------


def _snap(
    sid: str, src: str, kind: str, ts: str, excerpt: str, uri: str | None = None
) -> tuple[SourceSnapshot, bytes]:
    payload = f"<html><body>{excerpt}</body></html>".encode("utf-8")
    snap = SourceSnapshot(
        snapshot_id=sid, source_id=src, uri=uri or f"https://{src}.fixture.invalid/{sid}",
        captured_at=ts, content_hash=sha256_digest(payload), kind=kind, excerpt=excerpt,
    )
    return snap, payload


def _captured(
    fid: str, cat: str, method: str, avail: str, level: str,
    pair: tuple[SourceSnapshot, bytes], ts: str, *, canon: str = "", archived: str = "",
) -> SourceFixture:
    snap, payload = pair
    fixture = SourceFixture(
        fixture_id=fid, category=cat, retrieval_method=method, availability=avail,
        evidence_level=level, requested_url=snap.uri, retrieved_at=ts,
        canonical_url=canon or snap.uri, http_status=200, content_type="text/html; charset=utf-8",
        content_file=f"pages/{fid}.html", content_sha256=snap.content_hash,
        archived_at=archived, snapshot=snap,
    )
    return fixture.with_payload(payload)


def _gone(fid: str, ts: str, url: str, status: int, reason: str) -> SourceFixture:
    return SourceFixture(
        fixture_id=fid, category="unresolved_source", retrieval_method="unresolved",
        availability="deleted", evidence_level="E0", requested_url=url,
        retrieved_at=ts, http_status=status, failure_reason=reason,
    )


def _golden_bundle(*, with_corrob_edge: bool = True) -> FixtureBundle:
    # (fid, cat, method, avail, level, sid, src, kind, ts, excerpt, uri, canon, archived)
    rows = [
        ("fx-live", "live_original", "live_http", "available", "E3", "snap-live", "src-aurora", "primary",
         "2026-10-02T09:00:00Z", "Aurora v2.5 activates on 2026-11-15T00:00:00Z.", LIVE_URL, "", ""),
        ("fx-mirror", "official_mirror", "official_mirror", "available", "E3", "snap-mirror", "src-aurora-mirror", "primary",
         "2026-10-02T09:05:00Z", "Legacy v1.9 maintenance window starts 2026-08-15T02:00:00Z.", "https://mirror.aurora.fixture.invalid/legacy", GONE_URL, ""),
        ("fx-arch", "archive_snapshot", "web_archive", "available", "E3", "snap-arch", "src-archive", "primary",
         "2026-10-02T09:10:00Z", "Aurora v2.0 maintenance completed at block 8,100,000.", "https://web.archive.fixture.invalid/maintenance", ARCH_URL, "2026-07-01T10:00:00Z"),
        ("fx-qb", "secondary_quotation", "secondary_quote", "available", "E1", "snap-quote-b", "src-press-b", "secondary", "2026-10-02T10:00:00Z", "Independent telemetry confirms 94% readiness for 2026-11-15 activation.", QB_URL, "", ""),
        ("fx-qc", "secondary_quotation", "secondary_quote", "available", "E1", "snap-quote-c", "src-press-c", "secondary", "2026-10-02T10:05:00Z", "Validator collective confirms 94% readiness for 2026-11-15 activation.", QC_URL, "", ""),
        ("fx-repost", "secondary_quotation", "secondary_quote", "available", "E1", "snap-repost", "src-aggregator", "secondary", "2026-10-02T10:10:00Z", "Independent telemetry confirms 94% readiness for 2026-11-15 activation.", REPOST_URL, "", ""),
        ("fx-idx", "index_metadata", "search_index", "metadata_only", "E1", "snap-idx", "src-search", "tertiary", "2026-10-02T10:55:00Z", "Draft schedule proposes 2026-10-15 pending sign-off...", "https://search.fixture.invalid/?q=draft", DRAFT_URL, ""),
        ("fx-oct", "secondary_quotation", "secondary_quote", "available", "E1", "snap-oct", "src-press-oct", "secondary", "2026-10-02T11:00:00Z", "Press reports Aurora draft targets 2026-10-15 for activation.", OCT_URL, "", ""),
        ("fx-nov", "secondary_quotation", "secondary_quote", "available", "E1", "snap-nov", "src-critique-nov", "secondary", "2026-10-02T11:05:00Z", "Critique desk reports Aurora draft delayed to 2026-11-01 after objections.", NOV_URL, "", ""),
        ("fx-thin", "secondary_quotation", "secondary_quote", "available", "E1", "snap-thin", "src-blog", "secondary", "2026-10-02T12:00:00Z", "Blog claims roadmap ships in Q4 without primary confirmation.", THIN_URL, "", ""),
    ]
    fixtures = [
        _captured(fid, cat, method, avail, lvl, _snap(sid, src, kind, ts, text, uri), ts, canon=canon, archived=arch)
        for fid, cat, method, avail, lvl, sid, src, kind, ts, text, uri, canon, arch in rows
    ]
    fixtures += [
        _gone("fx-gone", "2026-10-02T09:01:00Z", GONE_URL, 410, "http_410_gone"),
        _gone("fx-arch-gone", "2026-10-02T09:06:00Z", ARCH_URL, 404, "http_404_not_found"),
        _gone("fx-draft-gone", "2026-10-02T10:50:00Z", DRAFT_URL, 404, "http_404_not_found"),
        _gone("fx-infer-gone", "2026-10-02T12:05:00Z", INFER_URL, 404, "http_404_not_found"),
    ]
    relations = [SourceRelation(
        relation_id="rel-nov-oct", from_snapshot="snap-nov", to_snapshot="snap-oct",
        relation="contradicts", independence="independent", note="Conflicting activation dates",
    )]
    if with_corrob_edge:
        relations.append(SourceRelation(
            relation_id="rel-qb-qc", from_snapshot="snap-quote-b", to_snapshot="snap-quote-c",
            relation="corroborates", independence="independent", note="Independent outlets",
        ))
    return FixtureBundle(
        bundle_id="bundle-i5-golden", created_at="2026-10-02T12:30:00Z", fixtures=tuple(fixtures), relations=tuple(relations),
        description="I5 golden bundle: live, mirror, archive, E2, contradiction, thin, E0, empty, E4",
    )


def _request() -> InvestigationRequest:
    return InvestigationRequest(
        request_id="req-i5-golden", subject="Aurora Protocol status | Q4", created_at="2026-10-02T12:00:00Z",
        question="Which Aurora claims are verified as of 2026-10-02?", scope_tags=("aurora", "i5-golden"),
    )


def _claims() -> tuple[Claim, ...]:
    rows = [
        ("c-live", "Aurora v2.5 activates on 2026-11-15T00:00:00Z."),
        ("c-mirror", "Legacy v1.9 maintenance starts 2026-08-15T02:00:00Z."),
        ("c-archive", "Aurora v2.0 maintenance completed at block 8,100,000."),
        ("c-corrob", "Aurora v2.5 readiness is 94% for 2026-11-15."),
        ("c-contra", "Aurora draft activates on 2026-10-15."),
        ("c-thin", "Aurora roadmap ships in Q4."),
        ("c-infer", "Aurora v3 is planned for 2027."),
        ("c-empty", "Aurora secret unannounced feature exists."),
        ("c-repro", "Aurora v2.5 readiness recomputes to 94%."),
    ]
    return tuple(Claim(claim_id=cid, investigation_id="inv-i5-golden", text=text) for cid, text in rows)


def _recover_kwargs(*, shuffle_targets: bool = False) -> dict[str, Any]:
    urls = {
        "c-live": (LIVE_URL,), "c-mirror": (GONE_URL,), "c-archive": (ARCH_URL,),
        "c-corrob": (REPOST_URL, QB_URL, QC_URL) if shuffle_targets else (QB_URL, QC_URL, REPOST_URL),
        "c-contra": (NOV_URL, DRAFT_URL, OCT_URL) if shuffle_targets else (DRAFT_URL, OCT_URL, NOV_URL),
        "c-thin": (THIN_URL,), "c-infer": (INFER_URL,), "c-empty": (EMPTY_URL,), "c-repro": (LIVE_URL,),
    }
    return {
        "target_urls_by_claim": urls,
        "inferences": {"c-infer": InferenceInput(rationale="No public announcement yet; inferred from 2026 roadmap cadence.")},
        "reproductions_by_claim": {"c-repro": (ReproductionInput(
            reproduced_from=REPRO_DIGEST, snapshot_ids=("snap-live",),
            note="Recomputed readiness ratio from raw validator telemetry.",
        ),)},
    }


def _golden_batch(bundle: FixtureBundle | None = None, *, claims: list[Claim] | None = None) -> RecoveryBatchResult:
    return recover_request(
        _request(), claims if claims is not None else list(_claims()),
        bundle=bundle or _golden_bundle(), **_recover_kwargs(shuffle_targets=claims is not None),
    )


def _golden_document() -> InvestigationReportDocument:
    bundle = _golden_bundle()
    return build_report_from_recovery(
        _golden_batch(bundle), report_id=REPORT_ID, as_of=AS_OF, fixtures=bundle.fixtures
    )


def _claims_by_id(doc: InvestigationReportDocument) -> dict[str, ClaimReport]:
    return {c.claim_id: c for c in doc.claims}


# ---------------------------------------------------------------------------
# Golden JSON + Markdown determinism
# ---------------------------------------------------------------------------


def test_golden_json_and_markdown_match_builder_output() -> None:
    doc = _golden_document()
    assert doc.to_canonical_bytes() == GOLDEN_JSON.read_bytes().strip()
    assert doc.to_markdown() == GOLDEN_MD.read_text(encoding="utf-8")
    assert render_markdown(doc) == doc.to_markdown()


def test_golden_fixture_round_trips_byte_identical() -> None:
    payload = GOLDEN_JSON.read_bytes().strip()
    doc = InvestigationReportDocument.from_canonical_bytes(payload)
    assert doc.schema == REPORT_SCHEMA
    assert doc.as_of == AS_OF
    assert doc.to_canonical_bytes() == payload
    assert InvestigationReportDocument.from_dict(doc.to_dict()) == doc
    assert doc.to_markdown() == GOLDEN_MD.read_text(encoding="utf-8")


def test_golden_covers_all_levels_stances_and_unknown_reasons() -> None:
    doc = _golden_document()
    claims = _claims_by_id(doc)
    assert {e.level for c in doc.claims for e in c.evidences} == {"E0", "E1", "E2", "E3", "E4"}
    assert {e.stance for c in doc.claims for e in c.evidences} == {"supporting", "contradicting", "unknown"}
    assert {u.reason for u in doc.unknowns} == {
        "no_evidence", "no_captured_source", "insufficient_evidence",
        "unresolved_contradiction", "unresolved_source", "unknown_relation",
    }
    assert {cid: claims[cid].status for cid in ("c-live", "c-corrob", "c-contra", "c-thin")} == {
        "c-live": "verified", "c-corrob": "corroborated", "c-contra": "unresolved", "c-thin": "unverified",
    }
    assert claims["c-empty"].evidence_ids == () and doc.summary.affirmative_conclusions == 5
    assert all(c.conclusion.is_affirmative == (c.status in {"verified", "corroborated"}) for c in doc.claims)


# ---------------------------------------------------------------------------
# Acceptance: evidence summary, original-source honesty, relations preserved
# ---------------------------------------------------------------------------


def test_live_original_only_marked_on_standalone_live_e3_not_e4_or_mirror() -> None:
    claims = _claims_by_id(_golden_document())
    live_originals = [
        (c.claim_id, e.evidence_id)
        for c in claims.values()
        for e in c.evidences
        if e.is_original_source
    ]
    assert len(live_originals) == 2  # c-live E3 + c-repro's live E3 (not its E4)
    assert all(cid in {"c-live", "c-repro"} for cid, _ in live_originals)
    for cid in ("c-mirror", "c-archive", "c-corrob", "c-thin"):
        assert all(not e.is_original_source for e in claims[cid].evidences)
    repro_evs = {e.level: e for e in claims["c-repro"].evidences}
    assert repro_evs["E3"].is_original_source is True
    assert repro_evs["E4"].is_original_source is False
    assert repro_evs["E4"].reproduced_from == REPRO_DIGEST
    assert _golden_document().artifact_digests == (REPRO_DIGEST,)


def test_bare_primary_snapshot_never_guesses_original_or_availability() -> None:
    snap = SourceSnapshot(
        snapshot_id="snap-bare", source_id="src-bare", uri="https://bare.fixture.invalid/p",
        captured_at="2026-10-02T09:00:00Z", content_hash=sha256_digest(b"bare"),
        kind="primary", excerpt="bare primary",
    )
    report = InvestigationReport(
        report_id="rep-bare", investigation_id="inv-bare", request=_request(),
        claims=(Claim(claim_id="c-bare", investigation_id="inv-bare", text="bare"),),
        snapshots=(snap,), generated_at=AS_OF,
    )
    entry = build_investigation_report(report, as_of=AS_OF).timeline[0]
    assert (entry.is_original_source, entry.category, entry.availability) == (False, "unknown", "unknown")
    assert (entry.retrieved_at, entry.archived_at) == (snap.captured_at, "")


def test_e2_corroboration_dedupes_repost_and_preserves_relations() -> None:
    doc = _golden_document()
    claim = _claims_by_id(doc)["c-corrob"]
    assert claim.group_summary["independent_group_count"] == 2
    assert claim.group_summary["origin_group_count"] == 2
    assert claim.snapshot_ids == ("snap-quote-b", "snap-quote-c")
    assert len(claim.evidences) == 1 and claim.evidences[0].level == "E2"
    assert claim.supporting_evidence_ids == (claim.evidences[0].evidence_id,)
    skipped = [a for a in claim.recovery.attempts if a.rung == "secondary_quote" and a.outcome == "skipped"]
    assert any("deduplicated_same_origin:snap-quote-b" in a.detail for a in skipped)
    rel_ids = {r.relation_id for r in doc.effective_relations}
    assert {"rel-qb-qc", "rel-nov-oct"} <= rel_ids
    assert any(r.relation_id.startswith("auto-origin-") for r in doc.effective_relations)
    assert {c.kind for c in doc.classifications} >= {"syndicated_copy"}
    contra_rels = [r for r in doc.effective_relations if r.relation == "contradicts"]
    assert [(r.from_snapshot, r.to_snapshot) for r in contra_rels] == [("snap-nov", "snap-oct")]


def test_contradiction_places_supporting_and_contradicting_side_by_side() -> None:
    doc = _golden_document()
    claim = _claims_by_id(doc)["c-contra"]
    assert claim.conclusion.is_settled is False and claim.conclusion.is_affirmative is False
    assert claim.group_summary["contradicting_group_count"] == 1
    assert (len(claim.supporting_evidence_ids), len(claim.contradicting_evidence_ids), len(claim.unknown_evidence_ids)) == (1, 1, 1)
    section = doc.to_markdown().split("### c-contra — unresolved", 1)[1].split("### c-empty", 1)[0]
    sup_pos = section.index("#### Supporting evidence (corroborating)")
    con_pos = section.index("#### Contradicting evidence")
    unk_pos = section.index("#### Unknown / unclassified evidence")
    assert sup_pos < con_pos < unk_pos
    sup_block, con_block = section[sup_pos:con_pos], section[con_pos:unk_pos]
    sup_id, con_id = claim.supporting_evidence_ids[0], claim.contradicting_evidence_ids[0]
    assert sup_id in sup_block and con_id not in sup_block
    assert con_id in con_block and sup_id not in con_block
    assert "unresolved_contradiction" in section


def test_unknown_relation_group_listed_and_excluded_from_independent_count() -> None:
    claim = _claims_by_id(_golden_document())["c-contra"]
    unknown_groups = [g for g in claim.groups if g.role == "unknown"]
    assert len(unknown_groups) == 1
    assert unknown_groups[0].evidence_ids == claim.unknown_evidence_ids
    assert "unknown_relation" in {u.reason for u in claim.unknowns}
    assert claim.group_summary["independent_group_count"] == 1


# ---------------------------------------------------------------------------
# Acceptance: source timeline ordering & availability
# ---------------------------------------------------------------------------


def test_source_timeline_sorts_by_captured_archived_retrieved_snapshot_id() -> None:
    doc = _golden_document()
    keys = [t.sort_key for t in doc.timeline]
    assert keys == sorted(keys)
    arch = next(t for t in doc.timeline if t.snapshot_id == "snap-arch")
    assert (arch.archived_at, arch.retrieved_at) == ("2026-07-01T10:00:00Z", "2026-10-02T09:10:00Z")
    assert (arch.category, arch.availability, arch.http_status) == ("archive_snapshot", "available", 200)
    assert arch.is_original_source is False and arch.claim_ids == ("c-archive",)
    assert arch.uri.startswith("https://web.archive.fixture.invalid/")
    with pytest.raises(InvestigationReportError, match="archived_at must not be after"):
        replace(arch, archived_at="2026-10-03T00:00:00Z")
    repost = next(t for t in doc.timeline if t.snapshot_id == "snap-repost")
    assert repost.claim_ids == ()  # captured in batch, deduplicated out of c-corrob citations


def test_timeline_tie_breaks_deterministically_on_archived_at_and_snapshot_id() -> None:
    snaps = tuple(
        SourceSnapshot(
            snapshot_id=sid, source_id=f"src-{sid}", uri=f"https://{sid}.fixture.invalid/x",
            captured_at="2026-10-02T09:00:00Z", content_hash=sha256_digest(sid.encode()),
        )
        for sid in ("snap-c", "snap-a", "snap-b")
    )
    descs = [
        replace(SourceDescriptor.from_snapshot(s), archived_at="2026-10-01T00:00:00Z" if s.snapshot_id == "snap-b" else "")
        for s in snaps
    ]
    report = InvestigationReport(
        report_id="rep-tie", investigation_id="inv-tie", request=_request(), snapshots=snaps, generated_at=AS_OF,
    )
    assert [t.snapshot_id for t in build_investigation_report(report, as_of=AS_OF, descriptors=descs).timeline] == [
        "snap-a", "snap-c", "snap-b",
    ]


# ---------------------------------------------------------------------------
# Acceptance: one-click recovery entry, precomputed I4 analyses, refuted status
# ---------------------------------------------------------------------------


def test_build_from_recovery_matches_manual_report_plus_batch() -> None:
    bundle = _golden_bundle()
    batch = _golden_batch(bundle)
    report = batch.to_report(report_id=REPORT_ID, generated_at=AS_OF)
    manual = build_investigation_report(
        report, as_of=AS_OF, recovery=batch, fixtures=bundle.fixtures
    )
    assert manual.to_canonical_bytes() == _golden_document().to_canonical_bytes()


def test_precomputed_report_and_claim_analyses_match_auto_computed() -> None:
    bundle = _golden_bundle()
    batch = _golden_batch(bundle)
    report = batch.to_report(report_id=REPORT_ID, generated_at=AS_OF)
    descs = [SourceDescriptor.from_fixture(f) for f in bundle.fixtures if f.snapshot is not None]
    claim_rels = {c.claim_id: analyze_report(report, claim_id=c.claim_id, descriptors=descs) for c in report.claims}
    doc = build_investigation_report(
        report, as_of=AS_OF, recovery=batch, fixtures=bundle.fixtures,
        relations=analyze_report(report, descriptors=descs), claim_relations=claim_rels,
    )
    assert doc.to_canonical_bytes() == _golden_document().to_canonical_bytes()


def test_single_claim_recovery_result_accepted() -> None:
    single = next(r for r in _golden_batch().results if r.claim.claim_id == "c-thin")
    doc = build_investigation_report(single.to_report(report_id="rep-single", generated_at=AS_OF), as_of=AS_OF, recovery=single)
    assert doc.claims[0].recovery is not None and doc.claims[0].recovery.settled_rung == "secondary_quote"
    assert doc.claims[0].unknowns[0].reason == "insufficient_evidence"


def test_refuted_claim_is_settled_but_not_affirmative() -> None:
    snap = SourceSnapshot("snap-r", "src-r", "https://r.fixture.invalid/x", "2026-10-02T09:00:00Z", sha256_digest(b"r"))
    claim = Claim("c-ref", "inv-ref", "False statement", "refuted", ("ev-r",))
    ev = Evidence("ev-r", "c-ref", "E1", snapshot_ids=("snap-r",))
    report = InvestigationReport("rep-ref", "inv-ref", _request(), (claim,), (ev,), (snap,), generated_at=AS_OF)
    doc = build_investigation_report(report, as_of=AS_OF)
    assert doc.claims[0].conclusion.is_settled is True and doc.claims[0].conclusion.is_affirmative is False
    assert doc.summary.affirmative_conclusions == 0


def test_empty_report_renders_valid_json_and_markdown() -> None:
    report = InvestigationReport(report_id="rep-zero", investigation_id="inv-zero", request=_request(), generated_at=AS_OF)
    doc = build_investigation_report(report, as_of=AS_OF)
    assert doc.summary.total_claims == 0 and doc.timeline == ()
    assert InvestigationReportDocument.from_canonical_bytes(doc.to_canonical_bytes()) == doc
    assert "_No claims under investigation._" in doc.to_markdown()
    assert "_No captured snapshots_" in doc.to_markdown()


# ---------------------------------------------------------------------------
# Determinism: input permutation, repeated builds, cross-process hash seeds
# ---------------------------------------------------------------------------


def test_input_order_permutations_produce_byte_identical_output() -> None:
    bundle = _golden_bundle()
    rng = random.Random(1462)
    expected = _golden_document().to_canonical_bytes()
    for _ in range(5):
        claims, fixtures, relations = list(_claims()), list(bundle.fixtures), list(bundle.relations)
        rng.shuffle(claims)
        rng.shuffle(fixtures)
        rng.shuffle(relations)
        perm_batch = _golden_batch(replace(bundle, fixtures=tuple(fixtures), relations=tuple(relations)), claims=claims)
        assert perm_batch.results[0].claim.claim_id == claims[0].claim_id
        doc = build_report_from_recovery(perm_batch, report_id=REPORT_ID, as_of=AS_OF, fixtures=fixtures)
        assert doc.to_canonical_bytes() == expected


def test_cross_process_hash_seed_determinism() -> None:
    code = (
        "import hashlib, sys; "
        "sys.path.insert(0, 'tests'); "
        "import test_investigation_report as t; "
        "d = t._golden_document(); "
        "print(hashlib.sha256(d.to_canonical_bytes()).hexdigest()); "
        "print(hashlib.sha256(d.to_markdown().encode()).hexdigest())"
    )
    digests = []
    for seed in ("0", "1", "42", "random"):
        res = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, cwd=str(SRC_DIR.parent.parent),
            env={"PYTHONPATH": "src:.", "PYTHONHASHSEED": seed, "PATH": "/usr/bin:/bin"},
            timeout=30,
        )
        assert res.returncode == 0, res.stderr
        digests.append(res.stdout.strip())
    assert len(set(digests)) == 1


# ---------------------------------------------------------------------------
# Fail-closed validation: scope mismatches, DTO invariants, malformed payloads
# ---------------------------------------------------------------------------


def test_scope_mismatched_precomputed_analyses_rejected() -> None:
    report = _golden_batch().to_report(report_id=REPORT_ID, generated_at=AS_OF)
    # Report-wide analysis is NOT a valid claim-scoped analysis for c-thin.
    with pytest.raises(InvestigationReportError, match="snapshot scope mismatch"):
        build_investigation_report(report, as_of=AS_OF, claim_relations={"c-thin": analyze_report(report)})
    partial = analyze_report(report, claim_id="c-thin")
    with pytest.raises(InvestigationReportError, match="snapshot scope mismatch"):
        build_investigation_report(report, as_of=AS_OF, relations=partial)
    with pytest.raises(InvestigationReportError, match="unknown claims"):
        build_investigation_report(report, as_of=AS_OF, claim_relations={"c-absent": partial})


def test_recovery_mismatch_and_fixture_descriptor_conflict_rejected() -> None:
    bundle = _golden_bundle()
    batch = _golden_batch(bundle)
    other_report = InvestigationReport("rep-x", "inv-i5-golden", replace(_request(), request_id="req-other"), generated_at=AS_OF)
    with pytest.raises(InvestigationReportError, match="request does not match"):
        build_investigation_report(other_report, as_of=AS_OF, recovery=batch)

    single = next(r for r in batch.results if r.claim.claim_id == "c-live")
    tampered = replace(single, claim=replace(single.claim, text="tampered text"))
    report = batch.to_report(report_id=REPORT_ID, generated_at=AS_OF)
    with pytest.raises(InvestigationReportError, match="does not match report claim"):
        build_investigation_report(report, as_of=AS_OF, recovery=tampered)

    live_fx = next(f for f in bundle.fixtures if f.fixture_id == "fx-live")
    conflicting = replace(SourceDescriptor.from_fixture(live_fx), category="official_mirror")
    with pytest.raises(InvestigationReportError, match="disagree on category"):
        build_investigation_report(report, as_of=AS_OF, descriptors=(conflicting,), fixtures=(live_fx,))


@pytest.mark.parametrize("bad_ts", [
    "2026-10-02", "2026-13-02T00:00:00Z", "2026-10-02T25:00:00Z",
    "2026-10-02T13:00:00", "2026-10-02T13:00:00+08:00", "２０２６-10-02T13:00:00Z",
])
def test_invalid_as_of_rejected(bad_ts: str) -> None:
    report = InvestigationReport("rep-ts", "inv-ts", _request(), generated_at=AS_OF)
    with pytest.raises(InvestigationReportError, match="YYYY-MM-DDTHH:MM:SSZ"):
        build_investigation_report(report, as_of=bad_ts)


def test_dto_gates_block_unsourced_settled_or_missing_unknowns() -> None:
    with pytest.raises(InvestigationReportError, match="is_settled/is_affirmative"):
        ClaimConclusion("unverified", "x", "y", is_settled=True, is_affirmative=True)
    with pytest.raises(InvestigationReportError, match="standalone E3"):
        EvidenceSummary(
            evidence_id="ev-e2", claim_id="c-1", level="E2",
            level_description="two or more independent snapshots corroborate the claim",
            independence="independent", stance="unknown", is_linked=True,
            is_sourced=True, is_original_source=True, snapshot_ids=("s1", "s2"), group_roles=("unknown",),
        )
    empty_conc = ClaimConclusion("unverified", "Unknown (no evidence)", "none", is_settled=False, is_affirmative=False)
    zero_gs = {
        "article_count": 0, "independent_group_count": 0, "origin_group_count": 0,
        "same_origin_copy_count": 0, "contradicting_group_count": 0, "unknown_group_count": 0,
    }
    with pytest.raises(InvestigationReportError, match="requires at least one explicit unknown"):
        ClaimReport(
            claim_id="c-1", text="t", status="unverified", conclusion=empty_conc,
            has_evidence=False, has_sourced_evidence=False, evidence_level="",
            evidence_ids=(), linked_evidence_ids=(), supporting_evidence_ids=(),
            contradicting_evidence_ids=(), unknown_evidence_ids=(), evidences=(),
            groups=(), group_summary=zero_gs, snapshot_ids=(), relations=(),
            classifications=(), unknowns=(),
        )


def test_deserialized_document_cannot_smuggle_unsourced_affirmative_claim() -> None:
    data = _golden_document().to_dict()
    target = next(c for c in data["claims"] if c["claim_id"] == "c-empty")
    target["conclusion"] = {
        "status": "unresolved", "headline": "Verified", "detail": "forged",
        "is_settled": True, "is_affirmative": True,
    }
    with pytest.raises(InvestigationReportError, match="is_settled/is_affirmative"):
        InvestigationReportDocument.from_dict(data)


def test_from_dict_rejects_unknown_fields_wrong_shapes_and_unsorted_collections() -> None:
    base = _golden_document().to_dict()
    with pytest.raises(InvestigationReportError, match="unknown fields"):
        InvestigationReportDocument.from_dict({**base, "extra": 1})
    for field in ("claims", "timeline", "groups", "unknowns"):
        with pytest.raises(InvestigationReportError, match="must be a list of objects"):
            InvestigationReportDocument.from_dict({**base, field: None})
        with pytest.raises(InvestigationReportError, match="must be a list of objects"):
            InvestigationReportDocument.from_dict({**base, field: ["not-object"]})
    for field, match in (("claims", "claims must have unique claim_ids sorted"), ("timeline", "timeline must be sorted")):
        with pytest.raises(InvestigationReportError, match=match):
            InvestigationReportDocument.from_dict({**base, field: list(reversed(base[field]))})


def test_from_canonical_bytes_rejects_duplicate_keys_nan_and_oversize() -> None:
    with pytest.raises(InvestigationReportError, match="duplicate JSON key"):
        InvestigationReportDocument.from_canonical_bytes(b'{"schema":"a","schema":"b"}')
    with pytest.raises(InvestigationReportError, match="non-finite"):
        InvestigationReportDocument.from_canonical_bytes(b'{"x":NaN}')
    with pytest.raises(InvestigationReportError, match="not valid JSON"):
        InvestigationReportDocument.from_canonical_bytes(b"not json")
    with pytest.raises(InvestigationReportError, match="size limit"):
        InvestigationReportDocument.from_canonical_bytes(b" " * 4_194_305)


def test_markdown_escapes_pipes_newlines_and_backslashes_in_tables() -> None:
    claim = Claim("c-md", "inv-md", "First line | second \\ third\n## Injected heading", evidence_ids=("ev-md",))
    snap = SourceSnapshot(
        snapshot_id="snap-md", source_id="src-md", uri="https://md.fixture.invalid/x",
        captured_at="2026-10-02T09:00:00Z", content_hash=sha256_digest(b"md"), excerpt="excerpt | with pipe",
    )
    ev = Evidence("ev-md", "c-md", "E1", snapshot_ids=("snap-md",), note="note | pipe\nnew line")
    report = InvestigationReport(
        report_id="rep-md", investigation_id="inv-md", request=_request(),
        claims=(claim,), evidences=(ev,), snapshots=(snap,), generated_at=AS_OF,
    )
    md = build_investigation_report(report, as_of=AS_OF).to_markdown()
    assert "note \\| pipe new line" in md and "\n## Injected heading" not in md
    for line in md.splitlines():
        if line.startswith("| `ev-md`"):
            assert line.replace("\\|", "").count("|") == 10, line  # 9 columns -> 10 pipes


# ---------------------------------------------------------------------------
# Offline purity guard
# ---------------------------------------------------------------------------


def test_modules_import_no_network_fs_or_clock() -> None:
    for name in ("investigation_report.py", "investigation_report_models.py", "investigation_report_render.py"):
        text = (SRC_DIR / name).read_text(encoding="utf-8")
        for banned in ("socket", "urllib", "requests", "httpx", "aiohttp", "pathlib", "time", "random", "uuid"):
            assert f"import {banned}" not in text and f"from {banned}" not in text
        assert "datetime.now" not in text and "utcnow" not in text


def test_fresh_interpreter_offline_build_matches_golden_digest() -> None:
    code = (
        "import sys, hashlib\n"
        "class _Blocker:\n"
        "    BANNED = {'socket', 'urllib', 'urllib3', 'requests', 'httpx', 'aiohttp', 'ssl'}\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        if fullname.split('.')[0] in self.BANNED:\n"
        "            raise ImportError('network import blocked: ' + fullname)\n"
        "        return None\n"
        "sys.meta_path.insert(0, _Blocker())\n"
        "sys.path.insert(0, 'tests')\n"
        "import test_investigation_report as t\n"
        "d = t._golden_document()\n"
        "assert 'socket' not in sys.modules and 'urllib' not in sys.modules\n"
        "print('SHA256=' + hashlib.sha256(d.to_canonical_bytes()).hexdigest())\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, cwd=str(SRC_DIR.parent.parent),
        env={"PYTHONPATH": "src:.", "PATH": "/usr/bin:/bin"}, timeout=30,
    )
    assert res.returncode == 0, res.stderr
    assert f"SHA256={sha256_digest(_golden_document().to_canonical_bytes()).split(':', 1)[1]}" in res.stdout


# ---------------------------------------------------------------------------
# Review hardening: I3->I4 E2 bridge, deserialization parity, injection, scope
# ---------------------------------------------------------------------------


def test_i3_e2_without_corroborates_edge_is_bridged_for_i4() -> None:
    bundle = _golden_bundle(with_corrob_edge=False)
    batch = _golden_batch(bundle)
    raw_report = batch.to_report(report_id=REPORT_ID, generated_at=AS_OF)
    assert analyze_report(raw_report, claim_id="c-corrob").independent_group_count == 1

    doc = build_report_from_recovery(batch, report_id=REPORT_ID, as_of=AS_OF, fixtures=bundle.fixtures)
    claim = _claims_by_id(doc)["c-corrob"]
    assert (claim.status, claim.group_summary["independent_group_count"], claim.group_summary["contradicting_group_count"]) == ("corroborated", 2, 0)
    assert "across 2 independent, non-contradicting source groups." in claim.conclusion.detail
    assert any(r.relation_id.startswith("rel-i5-e2-") for r in doc.effective_relations)

    manual = build_investigation_report(raw_report, as_of=AS_OF, recovery=batch, fixtures=bundle.fixtures)
    assert manual.to_canonical_bytes() == doc.to_canonical_bytes()
    descs = [SourceDescriptor.from_fixture(f) for f in bundle.fixtures if f.snapshot is not None]
    bridged = bridge_recovery_relations(raw_report, batch, descriptors=descs)
    pre = build_investigation_report(
        bridged, as_of=AS_OF, recovery=batch, fixtures=bundle.fixtures,
        relations=analyze_report(bridged, descriptors=descs),
        claim_relations={"c-corrob": analyze_report(bridged, claim_id="c-corrob", descriptors=descs)},
    )
    assert pre.to_canonical_bytes() == doc.to_canonical_bytes()


@pytest.mark.parametrize("kind,match", [("quote", "same-origin"), ("contradiction", "contradicting")])
def test_i3_e2_bridge_fails_closed_on_i4_same_origin_or_contradiction(kind: str, match: str) -> None:
    bundle = _golden_bundle(with_corrob_edge=False)
    batch = _golden_batch(bundle)
    descs = [
        SourceDescriptor.from_fixture(f).with_declaration(kind=kind, target="snap-quote-b")
        if f.fixture_id == "fx-qc" else SourceDescriptor.from_fixture(f)
        for f in bundle.fixtures if f.snapshot is not None
    ]
    with pytest.raises(InvestigationReportError, match=match):
        build_report_from_recovery(batch, report_id=REPORT_ID, as_of=AS_OF, descriptors=descs)


def test_deserialization_enforces_affirmative_group_thresholds_and_headlines() -> None:
    base = _golden_document().to_dict()
    for role, counts in [
        ("unknown", {"independent_group_count": 1, "unknown_group_count": 1}),
        ("contradicting", {"independent_group_count": 1, "contradicting_group_count": 1}),
    ]:
        data = json.loads(json.dumps(base))
        target = next(c for c in data["claims"] if c["claim_id"] == "c-corrob")
        target["groups"][0]["role"] = role
        target["group_summary"].update(counts)
        with pytest.raises(InvestigationReportError, match="corroborated claim requires linked E2\\+"):
            InvestigationReportDocument.from_dict(data)

    verified = json.loads(json.dumps(base))
    live = next(c for c in verified["claims"] if c["claim_id"] == "c-live")
    live["groups"][0]["role"] = "contradicting"
    live["group_summary"].update(independent_group_count=0, contradicting_group_count=1)
    with pytest.raises(InvestigationReportError, match="verified claim requires linked E3/E4 and zero contradicting"):
        InvestigationReportDocument.from_dict(verified)
    for headline in ("Verified", "  corroborated by one outlet"):
        spoof = json.loads(json.dumps(base))
        next(c for c in spoof["claims"] if c["claim_id"] == "c-thin")["conclusion"].update(headline=headline)
        with pytest.raises(InvestigationReportError, match="non-affirmative conclusion must not use an affirmative headline"):
            InvestigationReportDocument.from_dict(spoof)


def _e1_summary(**overrides: Any) -> EvidenceSummary:
    kwargs: dict[str, Any] = {
        "evidence_id": "ev-x", "claim_id": "c-x", "level": "E1",
        "level_description": "single captured snapshot; not independently checked",
        "independence": "unknown", "stance": "supporting", "is_linked": True,
        "is_sourced": True, "is_original_source": False, "snapshot_ids": ("s1",),
        "group_roles": ("corroborating",),
    }
    return EvidenceSummary(**{**kwargs, **overrides})


def test_evidence_e2_e4_and_group_summary_key_gates() -> None:
    e2_desc = "two or more independent snapshots corroborate the claim"
    for indep, sids in (("independent", ("s1",)), ("unknown", ("s1", "s2"))):
        with pytest.raises(InvestigationReportError, match=">=2 unique snapshots"):
            _e1_summary(level="E2", level_description=e2_desc, independence=indep, snapshot_ids=sids)
    with pytest.raises(InvestigationReportError, match="duplicates"):
        _e1_summary(snapshot_ids=("s1", "s1"))
    with pytest.raises(InvestigationReportError, match="sha256:<64 hex>"):
        _e1_summary(level="E4", level_description="independently reproduced from raw inputs (reproducible artifact)",
                    reproduced_from="sha256:bad", note="method")

    base = _golden_document().to_dict()
    for match, mutate in (
        ("group_summary must contain exactly", lambda c: c["group_summary"].pop("unknown_group_count")),
        ("do not match claim groups", lambda c: c["group_summary"].update(article_count=9)),
    ):
        data = json.loads(json.dumps(base))
        mutate(next(c for c in data["claims"] if c["claim_id"] == "c-thin"))
        with pytest.raises(InvestigationReportError, match=match):
            InvestigationReportDocument.from_dict(data)


def test_markdown_injection_neutralized_across_cells_headlines_and_failures() -> None:
    bundle = _golden_bundle()
    batch = _golden_batch(bundle)
    report = batch.to_report(report_id=REPORT_ID, generated_at=AS_OF)
    hostile = '<script>alert("x")</script> [click](https://evil.invalid) ` <!-- injected -->'
    ev = next(e for e in report.evidences if e.claim_id == "c-thin")
    tampered_ev = replace(ev, note=hostile)
    report = replace(
        report, request=replace(report.request, subject=hostile),
        claims=tuple(replace(c, text=hostile) if c.claim_id == "c-thin" else c for c in report.claims),
        evidences=tuple(tampered_ev if e.evidence_id == ev.evidence_id else e for e in report.evidences),
    )
    single = next(r for r in batch.results if r.claim.claim_id == "c-thin")
    bad_reason = "http_404`\n<!-- injected -->"
    fail_attempt = replace(single.attempts[0], failure_reason=bad_reason, failures=(replace(single.attempts[0].failures[0], failure_reason=bad_reason),))
    tampered = replace(
        single, request=report.request, evidences=(tampered_ev,),
        claim=next(c for c in report.claims if c.claim_id == "c-thin"), attempts=(fail_attempt, *single.attempts[1:]),
    )
    md = build_investigation_report(report, as_of=AS_OF, recovery=tampered, fixtures=bundle.fixtures).to_markdown()
    assert "<script>" not in md and "&lt;script&gt;" in md
    assert "[click](https://evil.invalid)" not in md and "\\[click\\](https://evil.invalid)" in md
    assert "<!-- injected -->" not in md and "&quot;" in md and "\n<!--" not in md


def test_recovery_request_snapshot_attempt_and_analysis_scope_cross_checks() -> None:
    bundle = _golden_bundle()
    batch = _golden_batch(bundle)
    report = batch.to_report(report_id=REPORT_ID, generated_at=AS_OF)
    thin = next(r for r in batch.results if r.claim.claim_id == "c-thin")
    single_report = thin.to_report(report_id="r1", generated_at=AS_OF)
    wrong_req = replace(thin, request=replace(_request(), request_id="req-other"))
    with pytest.raises(InvestigationReportError, match="request does not match"):
        build_investigation_report(single_report, as_of=AS_OF, recovery=wrong_req)
    # Foreign batch claims are filtered to the I1 report's claim subset.
    assert [c.claim_id for c in build_investigation_report(single_report, as_of=AS_OF, recovery=batch).claims] == ["c-thin"]

    bad_snap = replace(thin, snapshots=(replace(thin.snapshots[0], uri="https://other.fixture.invalid/x"),))
    with pytest.raises(InvestigationReportError, match="disagrees with report"):
        build_investigation_report(report, as_of=AS_OF, recovery=bad_snap)
    unres_fx = next(f for f in bundle.fixtures if f.fixture_id == "fx-gone")
    live_attempt = next(r for r in batch.results if r.claim.claim_id == "c-live").attempts[0]
    live_fx = next(f for f in bundle.fixtures if f.fixture_id == "fx-live")
    with pytest.raises(InvestigationReportError, match="unresolved fixture must not enrich"):
        AttemptSummary.from_attempt(live_attempt, replace(unres_fx, fixture_id=live_attempt.fixture_id))
    with pytest.raises(InvestigationReportError, match="disagrees with attempt"):
        AttemptSummary.from_attempt(live_attempt, replace(live_fx, http_status=201))

    # Stale claim analysis missing an in-scope relation (rel-nov-oct).
    stale_bundle = replace(bundle, bundle_id="b-stale", relations=tuple(r for r in bundle.relations if r.relation_id != "rel-nov-oct"))
    stale_report = _golden_batch(stale_bundle).to_report(report_id=REPORT_ID, generated_at=AS_OF)
    with pytest.raises(InvestigationReportError, match="disagree with I4 analysis"):
        build_investigation_report(report, as_of=AS_OF, claim_relations={"c-contra": analyze_report(stale_report, claim_id="c-contra")})
    # Out-of-scope endpoint in a supplied report-wide analysis.
    full = analyze_report(report)
    dangling = replace(full, relations=(*full.relations, SourceRelation("rel-out", "snap-live", "snap-outside", "contradicts")))
    with pytest.raises(InvestigationReportError, match="out-of-scope endpoint"):
        build_investigation_report(report, as_of=AS_OF, relations=dangling)
    # Partition mismatch: forged same-origin merge of c-corrob's two independent groups.
    raw_report = _golden_batch(_golden_bundle(with_corrob_edge=False)).to_report(report_id=REPORT_ID, generated_at=AS_OF)
    b_snap, c_snap = (next(s for s in raw_report.snapshots if s.snapshot_id == sid) for sid in ("snap-quote-b", "snap-quote-c"))
    merged = analyze_sources((b_snap, c_snap), (SourceRelation("auto-origin-merge", "snap-quote-b", "snap-quote-c", "same_source_group", "same_entity"),))
    with pytest.raises(InvestigationReportError, match="disagree with I4 analysis"):
        build_investigation_report(raw_report, as_of=AS_OF, claim_relations={"c-corrob": merged})


def test_large_20x20_report_round_trips_and_same_rung_attempt_order_canonical() -> None:
    snaps = tuple(
        SourceSnapshot(f"s-{i:02d}", f"src-{i:02d}", f"https://s{i}.fixture.invalid/x", "2026-10-02T09:00:00Z", sha256_digest(str(i).encode()))
        for i in range(20)
    )
    rels = tuple(
        SourceRelation(f"rel-{i:02d}-{j:02d}", f"s-{i:02d}", f"s-{j:02d}", "corroborates", "independent")
        for i in range(20) for j in range(i + 1, 20)
    )
    claims, evs = [], []
    for c in range(20):
        eids = tuple(f"ev-{c:02d}-{k:02d}" for k in range(20))
        claims.append(Claim(f"c-{c:02d}", "inv-big", f"claim {c}", evidence_ids=eids))
        evs.extend(Evidence(eid, f"c-{c:02d}", "E1", snapshot_ids=(f"s-{k:02d}",)) for k, eid in enumerate(eids))
    rep = InvestigationReport("rep-big", "inv-big", _request(), tuple(claims), tuple(evs), snaps, rels, generated_at=AS_OF)
    payload = build_investigation_report(rep, as_of=AS_OF).to_canonical_bytes()
    assert len(payload) > 500_000  # exceeds I1's 50k-node budget, well under 4 MiB
    assert InvestigationReportDocument.from_canonical_bytes(payload).to_canonical_bytes() == payload

    corrob = next(r for r in _golden_batch().results if r.claim.claim_id == "c-corrob")
    swapped = corrob.attempts[:4] + corrob.attempts[5:7] + corrob.attempts[4:5] + corrob.attempts[7:]
    assert RecoverySummary.from_result(replace(corrob, attempts=swapped), {}).to_dict() == RecoverySummary.from_result(corrob, {}).to_dict()
    rs = RecoverySummary.from_result(corrob, {})
    assert replace(rs, attempts=tuple(reversed(rs.attempts))).to_dict() == rs.to_dict()


def test_claim_relations_include_i4_derived_edges_auto_vs_precomputed() -> None:
    p_snap, _ = _snap("snap-p", "src-p", "primary", "2026-10-02T09:00:00Z",
                      "Primary announcement confirms the verbatim quotation of at least twenty chars.", "https://p.fixture.invalid/a")
    q_snap, _ = _snap("snap-q", "src-q", "secondary", "2026-10-02T10:00:00Z",
                      "verbatim quotation of at least twenty chars.", "https://q.fixture.invalid/a")
    report = InvestigationReport(
        "rep-dup", "inv-dup", _request(), (Claim("c-dup", "inv-dup", "t", evidence_ids=("ev-dup",)),),
        (Evidence("ev-dup", "c-dup", "E1", snapshot_ids=("snap-p", "snap-q")),), (p_snap, q_snap), generated_at=AS_OF,
    )
    descs = (SourceDescriptor.from_snapshot(p_snap), SourceDescriptor.from_snapshot(q_snap))
    for active_descs in ((), descs):
        auto = build_investigation_report(report, as_of=AS_OF, descriptors=active_descs)
        pre = build_investigation_report(
            report, as_of=AS_OF, descriptors=active_descs, relations=analyze_report(report, descriptors=active_descs),
            claim_relations={"c-dup": analyze_report(report, claim_id="c-dup", descriptors=active_descs)},
        )
        assert auto.to_canonical_bytes() == pre.to_canonical_bytes()
        assert any(r.relation_id.startswith("auto-origin-") and r.relation == "same_source_group" for r in auto.claims[0].relations)


def test_precomputed_analysis_role_tampering_rejected_with_and_without_descriptors() -> None:
    bundle = _golden_bundle()
    report = _golden_batch(bundle).to_report(report_id=REPORT_ID, generated_at=AS_OF)
    descs = [SourceDescriptor.from_fixture(f) for f in bundle.fixtures if f.snapshot is not None]

    def _forge(analysis: RelationAnalysis, target_role: str, new_role: str) -> RelationAnalysis:
        roles = [new_role if g.role == target_role else g.role for g in analysis.groups]
        counts = {r: roles.count(r) for r in ("corroborating", "contradicting", "unknown")}
        return replace(
            analysis, groups=tuple(replace(g, role=roles[i]) for i, g in enumerate(analysis.groups)),
            independent_group_count=counts["corroborating"], contradicting_group_count=counts["contradicting"],
            unknown_group_count=counts["unknown"],
        )

    with_descs = analyze_report(report, claim_id="c-contra", descriptors=descs)
    with pytest.raises(InvestigationReportError, match="disagree with I4 analysis"):
        build_investigation_report(report, as_of=AS_OF, descriptors=descs, claim_relations={"c-contra": _forge(with_descs, "contradicting", "corroborating")})
    bare = analyze_report(report, claim_id="c-contra")
    with pytest.raises(InvestigationReportError, match="disagree with I4 analysis"):
        build_investigation_report(report, as_of=AS_OF, claim_relations={"c-contra": _forge(bare, "unknown", "corroborating")})
    anchor_sid = next(g.anchor_snapshot_id for g in bare.groups if g.role == "corroborating")
    other_gid = next(g.group_id for g in bare.groups if g.role == "unknown")
    swapped = replace(
        bare, contradicting_group_count=1, unknown_group_count=1,
        groups=tuple(
            replace(g, role="contradicting" if g.anchor_snapshot_id == anchor_sid else "corroborating")
            if g.anchor_snapshot_id == anchor_sid or g.group_id == other_gid else g for g in bare.groups
        ),
    )
    with pytest.raises(InvestigationReportError, match="disagree with I4 analysis"):
        build_investigation_report(report, as_of=AS_OF, claim_relations={"c-contra": swapped})


def test_entry_snapshot_equality_enforced_even_with_precomputed_claim_relations() -> None:
    bundle = _golden_bundle()
    report = _golden_batch(bundle).to_report(report_id=REPORT_ID, generated_at=AS_OF)
    pre = {"c-thin": analyze_report(report, claim_id="c-thin")}
    bad_desc = SourceDescriptor.from_snapshot(replace(report.snapshots[0], kind="tertiary"))
    fx0 = bundle.fixtures[0]
    bad_fx = replace(fx0, snapshot=replace(fx0.snapshot, source_id="src-forged"))  # type: ignore[arg-type]
    for kwargs in ({"descriptors": (bad_desc,)}, {"fixtures": (bad_fx,)}):
        with pytest.raises(InvestigationReportError, match="disagrees with report snapshot"):
            build_investigation_report(report, as_of=AS_OF, claim_relations=pre, **kwargs)  # type: ignore[arg-type]


def test_mixed_stance_evidence_listed_as_unknown_stance_and_unknown_item() -> None:
    bundle = _golden_bundle()
    report = _golden_batch(bundle).to_report(report_id=REPORT_ID, generated_at=AS_OF)
    mixed_ev = Evidence("ev-mixed", "c-contra", "E1", snapshot_ids=("snap-oct", "snap-nov"),
                        note="cites both corroborating and contradicting groups")
    report = replace(
        report,
        claims=tuple(replace(c, evidence_ids=(*c.evidence_ids, "ev-mixed")) if c.claim_id == "c-contra" else c for c in report.claims),
        evidences=(*report.evidences, mixed_ev),
    )
    contra = _claims_by_id(build_investigation_report(report, as_of=AS_OF, fixtures=bundle.fixtures))["c-contra"]
    ev = next(e for e in contra.evidences if e.evidence_id == "ev-mixed")
    assert ev.group_roles == ("contradicting", "corroborating")
    assert ev.stance == "unknown" and "ev-mixed" in contra.unknown_evidence_ids
    assert "mixed_stance" in {u.reason for u in contra.unknowns}


def test_stale_bare_precomputed_analysis_after_withdrawing_corroborates_rejected() -> None:
    old_report = _golden_batch().to_report(report_id=REPORT_ID, generated_at=AS_OF)
    stale_claim, stale_full = analyze_report(old_report, claim_id="c-corrob"), analyze_report(old_report)
    new_report = replace(old_report, relations=tuple(r for r in old_report.relations if r.relation_id != "rel-qb-qc"))
    with pytest.raises(InvestigationReportError):
        build_investigation_report(new_report, as_of=AS_OF)
    for kwargs in ({"claim_relations": {"c-corrob": stale_claim}}, {"relations": stale_full}):
        with pytest.raises(InvestigationReportError, match="disagree with I4 analysis"):
            build_investigation_report(new_report, as_of=AS_OF, **kwargs)  # type: ignore[arg-type]
    stripped = replace(stale_claim, relations=tuple(r for r in stale_claim.relations if r.relation_id != "rel-qb-qc"))
    with pytest.raises(InvestigationReportError, match="disagree with I4 analysis"):
        build_investigation_report(new_report, as_of=AS_OF, claim_relations={"c-corrob": stripped})

    auto = build_investigation_report(old_report, as_of=AS_OF)
    pre = build_investigation_report(old_report, as_of=AS_OF, relations=stale_full, claim_relations={"c-corrob": stale_claim})
    assert pre.to_canonical_bytes() == auto.to_canonical_bytes()


def test_bare_precomputed_split_same_hash_component_rejected() -> None:
    digest = sha256_digest(b"<html>identical syndicated bytes</html>")
    snaps = tuple(SourceSnapshot(f"s-{i}", f"src-{i}", f"https://s{i}.fixture.invalid/x", "2026-10-02T09:00:00Z", digest) for i in (1, 2))
    rel = SourceRelation("rel-s1-s2", "s-1", "s-2", "corroborates", "independent")
    report = InvestigationReport(
        "rep-hash", "inv-hash", _request(), (Claim("c-hash", "inv-hash", "copied claim", "corroborated", ("ev-hash",)),),
        (Evidence("ev-hash", "c-hash", "E2", snapshot_ids=("s-1", "s-2"), independence="independent"),), snaps, (rel,), generated_at=AS_OF,
    )
    split = RelationAnalysis(
        article_count=2, independent_group_count=2, contradicting_group_count=0, unknown_group_count=0, same_origin_copy_count=0,
        groups=tuple(SourceGroup(f"grp-s{i}", f"s-{i}", (f"s-{i}",), (), (), role="corroborating") for i in (1, 2)), relations=(rel,),
    )
    with pytest.raises(InvestigationReportError, match="same-origin"):
        build_investigation_report(report, as_of=AS_OF)
    with pytest.raises(InvestigationReportError, match="same-origin"):
        build_investigation_report(report, as_of=AS_OF, relations=split, claim_relations={"c-hash": split})
    merged = replace(split, groups=(replace(split.groups[0], snapshot_ids=("s-1", "s-2")),), independent_group_count=1, same_origin_copy_count=1)
    with pytest.raises(InvestigationReportError, match="same-origin"):
        build_investigation_report(report, as_of=AS_OF, relations=merged, claim_relations={"c-hash": merged})
    with pytest.raises(InvestigationReportError, match="disagree with I4 analysis"):
        build_investigation_report(
            replace(report, relations=()), as_of=AS_OF,
            relations=replace(split, relations=()), claim_relations={"c-hash": replace(split, relations=())},
        )


def test_precomputed_split_verbatim_quote_group_rejected() -> None:
    original = "Primary announcement confirms the verbatim quotation of at least twenty chars."
    quoted = "verbatim quotation of at least twenty chars."
    p_snap, p_bytes = _snap("p1", "src-p", "primary", "2026-10-02T09:00:00Z", original, "https://p.fixture.invalid/a")
    q1_snap, _ = _snap("q1", "src-q1", "secondary", "2026-10-02T10:00:00Z", quoted, "https://q1.fixture.invalid/a")
    q3_snap, _ = _snap("q3", "src-q3", "secondary", "2026-10-02T11:00:00Z", quoted, "https://q3.fixture.invalid/a")
    descs = (
        SourceDescriptor.from_snapshot(p_snap).with_payload(p_bytes),
        SourceDescriptor.from_snapshot(q1_snap), SourceDescriptor.from_snapshot(q3_snap),
    )
    # Case 1: explicit q1 corroborates q3 — I4 Phase B merges both into p1's origin (poison pill).
    rel = SourceRelation("rel-q1-q3", "q1", "q3", "corroborates", "independent")
    report = InvestigationReport(
        "rep-vq", "inv-vq", _request(), (Claim("c-vq", "inv-vq", "quoted claim", "unverified", ("ev-vq",)),),
        (Evidence("ev-vq", "c-vq", "E1", snapshot_ids=("q1", "q3")),), (p_snap, q1_snap, q3_snap), (rel,), generated_at=AS_OF,
    )
    q_groups = tuple(SourceGroup(f"grp-{sid}", sid, (sid,), (), (), role="corroborating") for sid in ("q1", "q3"))
    split_claim = RelationAnalysis(
        article_count=2, independent_group_count=2, contradicting_group_count=0, unknown_group_count=0, same_origin_copy_count=0,
        groups=q_groups, relations=(rel,),
    )
    split_full = RelationAnalysis(
        article_count=3, independent_group_count=3, contradicting_group_count=0, unknown_group_count=0, same_origin_copy_count=0,
        groups=(SourceGroup("grp-p1", "p1", ("p1",), (), (), role="corroborating"), *q_groups), relations=(rel,),
    )
    with pytest.raises(InvestigationReportError):
        build_investigation_report(report, as_of=AS_OF, descriptors=descs)
    with pytest.raises(InvestigationReportError):
        build_investigation_report(report, as_of=AS_OF, descriptors=descs, relations=split_full, claim_relations={"c-vq": split_claim})

    # Case 2: E2 over q1/q3 without explicit edge — auto merges to 1 group; forged split is rejected.
    e2_report = replace(
        report,
        claims=(Claim("c-vq", "inv-vq", "quoted claim", "corroborated", ("ev-vq",)),),
        evidences=(Evidence("ev-vq", "c-vq", "E2", snapshot_ids=("q1", "q3"), independence="independent"),),
        relations=(),
    )
    with pytest.raises(InvestigationReportError):
        build_investigation_report(e2_report, as_of=AS_OF, descriptors=descs)
    with pytest.raises(InvestigationReportError, match="disagree with I4 analysis"):
        build_investigation_report(
            e2_report, as_of=AS_OF, descriptors=descs,
            relations=replace(split_full, relations=()), claim_relations={"c-vq": replace(split_claim, relations=())},
        )


def test_bare_precomputed_uncited_same_origin_contradiction_matches_auto() -> None:
    bundle = _golden_bundle()
    pair = _snap("snap-b-alias", "src-press-b", "secondary", "2026-10-02T10:20:00Z", "Mirror capture of outlet B.", "https://alias.fixture.invalid/b")
    fixtures = (*bundle.fixtures, _captured("fx-b-alias", "secondary_quotation", "secondary_quote", "available", "E1", pair, "2026-10-02T10:20:00Z"))
    rels = (*bundle.relations, SourceRelation("rel-alias-contra", "snap-b-alias", "snap-quote-c", "contradicts", "independent"))
    kwargs = _recover_kwargs()
    kwargs["target_urls_by_claim"] = {**kwargs["target_urls_by_claim"], "c-alias": (QB_URL, QC_URL, "https://alias.fixture.invalid/b")}
    report = recover_request(
        _request(), [*_claims(), Claim("c-alias", "inv-i5-golden", "Readiness cross-check")], bundle=replace(bundle, fixtures=fixtures, relations=rels), **kwargs,
    ).to_report(report_id=REPORT_ID, generated_at=AS_OF)
    auto = build_investigation_report(report, as_of=AS_OF)
    pre = build_investigation_report(report, as_of=AS_OF, relations=analyze_report(report), claim_relations={"c-alias": analyze_report(report, claim_id="c-alias")})
    assert pre.to_canonical_bytes() == auto.to_canonical_bytes()
    assert _claims_by_id(auto)["c-alias"].group_summary["contradicting_group_count"] == 1


def test_descriptor_declared_contradiction_precomputed_accepted() -> None:
    bundle = _golden_bundle()
    report = _golden_batch(bundle).to_report(report_id=REPORT_ID, generated_at=AS_OF)
    descs = tuple(
        SourceDescriptor.from_fixture(f).with_declaration(kind="contradiction", target="snap-nov")
        if f.fixture_id == "fx-idx" else SourceDescriptor.from_fixture(f) for f in bundle.fixtures if f.snapshot is not None
    )
    auto = build_investigation_report(report, as_of=AS_OF, descriptors=descs)
    pre = build_investigation_report(
        report, as_of=AS_OF, descriptors=descs, relations=analyze_report(report, descriptors=descs),
        claim_relations={"c-contra": analyze_report(report, claim_id="c-contra", descriptors=descs)},
    )
    assert any(r.relation_id.startswith("rel-i4-") for r in _claims_by_id(pre)["c-contra"].relations)
    assert pre.to_canonical_bytes() == auto.to_canonical_bytes()
