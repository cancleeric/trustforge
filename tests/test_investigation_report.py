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
from trustforge.investigation_relations import SourceDescriptor, analyze_report
from trustforge.investigation_report import (
    REPORT_SCHEMA,
    ClaimConclusion,
    ClaimReport,
    EvidenceSummary,
    InvestigationReportDocument,
    InvestigationReportError,
    ReportSummary,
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
    return (
        SourceSnapshot(
            snapshot_id=sid,
            source_id=src,
            uri=uri or f"https://{src}.fixture.invalid/{sid}",
            captured_at=ts,
            content_hash=sha256_digest(payload),
            kind=kind,
            excerpt=excerpt,
        ),
        payload,
    )


def _captured(
    fid: str,
    cat: str,
    method: str,
    avail: str,
    level: str,
    pair: tuple[SourceSnapshot, bytes],
    ts: str,
    *,
    canon: str = "",
    archived: str = "",
) -> SourceFixture:
    snap, payload = pair
    fixture = SourceFixture(
        fixture_id=fid,
        category=cat,
        retrieval_method=method,
        availability=avail,
        evidence_level=level,
        requested_url=snap.uri,
        retrieved_at=ts,
        canonical_url=canon or snap.uri,
        http_status=200,
        content_type="text/html; charset=utf-8",
        content_file=f"pages/{fid}.html",
        content_sha256=snap.content_hash,
        archived_at=archived,
        snapshot=snap,
    )
    return fixture.with_payload(payload)


def _gone(fid: str, ts: str, url: str, status: int, reason: str) -> SourceFixture:
    return SourceFixture(
        fixture_id=fid,
        category="unresolved_source",
        retrieval_method="unresolved",
        availability="deleted",
        evidence_level="E0",
        requested_url=url,
        retrieved_at=ts,
        http_status=status,
        failure_reason=reason,
    )


def _golden_bundle() -> FixtureBundle:
    fixtures = [
        _captured(
            "fx-live", "live_original", "live_http", "available", "E3",
            _snap("snap-live", "src-aurora", "primary", "2026-10-02T09:00:00Z",
                  "Aurora v2.5 activates on 2026-11-15T00:00:00Z.", LIVE_URL),
            "2026-10-02T09:00:00Z",
        ),
        _gone("fx-gone", "2026-10-02T09:01:00Z", GONE_URL, 410, "http_410_gone"),
        _captured(
            "fx-mirror", "official_mirror", "official_mirror", "available", "E3",
            _snap("snap-mirror", "src-aurora-mirror", "primary", "2026-10-02T09:05:00Z",
                  "Legacy v1.9 maintenance window starts 2026-08-15T02:00:00Z.",
                  "https://mirror.aurora.fixture.invalid/legacy"),
            "2026-10-02T09:05:00Z", canon=GONE_URL,
        ),
        _gone("fx-arch-gone", "2026-10-02T09:06:00Z", ARCH_URL, 404, "http_404_not_found"),
        _captured(
            "fx-arch", "archive_snapshot", "web_archive", "available", "E3",
            _snap("snap-arch", "src-archive", "primary", "2026-10-02T09:10:00Z",
                  "Aurora v2.0 maintenance completed at block 8,100,000.",
                  "https://web.archive.fixture.invalid/maintenance"),
            "2026-10-02T09:10:00Z", canon=ARCH_URL, archived="2026-07-01T10:00:00Z",
        ),
        _captured(
            "fx-qb", "secondary_quotation", "secondary_quote", "available", "E1",
            _snap("snap-quote-b", "src-press-b", "secondary", "2026-10-02T10:00:00Z",
                  "Independent telemetry confirms 94% readiness for 2026-11-15 activation.", QB_URL),
            "2026-10-02T10:00:00Z",
        ),
        _captured(
            "fx-qc", "secondary_quotation", "secondary_quote", "available", "E1",
            _snap("snap-quote-c", "src-press-c", "secondary", "2026-10-02T10:05:00Z",
                  "Validator collective confirms 94% readiness for 2026-11-15 activation.", QC_URL),
            "2026-10-02T10:05:00Z",
        ),
        _captured(
            "fx-repost", "secondary_quotation", "secondary_quote", "available", "E1",
            _snap("snap-repost", "src-aggregator", "secondary", "2026-10-02T10:10:00Z",
                  "Independent telemetry confirms 94% readiness for 2026-11-15 activation.", REPOST_URL),
            "2026-10-02T10:10:00Z",
        ),
        _gone("fx-draft-gone", "2026-10-02T10:50:00Z", DRAFT_URL, 404, "http_404_not_found"),
        _captured(
            "fx-idx", "index_metadata", "search_index", "metadata_only", "E1",
            _snap("snap-idx", "src-search", "tertiary", "2026-10-02T10:55:00Z",
                  "Draft schedule proposes 2026-10-15 pending sign-off...",
                  "https://search.fixture.invalid/?q=draft"),
            "2026-10-02T10:55:00Z", canon=DRAFT_URL,
        ),
        _captured(
            "fx-oct", "secondary_quotation", "secondary_quote", "available", "E1",
            _snap("snap-oct", "src-press-oct", "secondary", "2026-10-02T11:00:00Z",
                  "Press reports Aurora draft targets 2026-10-15 for activation.", OCT_URL),
            "2026-10-02T11:00:00Z",
        ),
        _captured(
            "fx-nov", "secondary_quotation", "secondary_quote", "available", "E1",
            _snap("snap-nov", "src-critique-nov", "secondary", "2026-10-02T11:05:00Z",
                  "Critique desk reports Aurora draft delayed to 2026-11-01 after objections.", NOV_URL),
            "2026-10-02T11:05:00Z",
        ),
        _captured(
            "fx-thin", "secondary_quotation", "secondary_quote", "available", "E1",
            _snap("snap-thin", "src-blog", "secondary", "2026-10-02T12:00:00Z",
                  "Blog claims roadmap ships in Q4 without primary confirmation.", THIN_URL),
            "2026-10-02T12:00:00Z",
        ),
        _gone("fx-infer-gone", "2026-10-02T12:05:00Z", INFER_URL, 404, "http_404_not_found"),
    ]
    relations = [
        SourceRelation(
            relation_id="rel-qb-qc", from_snapshot="snap-quote-b", to_snapshot="snap-quote-c",
            relation="corroborates", independence="independent", note="Independent outlets",
        ),
        SourceRelation(
            relation_id="rel-nov-oct", from_snapshot="snap-nov", to_snapshot="snap-oct",
            relation="contradicts", independence="independent", note="Conflicting activation dates",
        ),
    ]
    return FixtureBundle(
        bundle_id="bundle-i5-golden",
        description="I5 golden bundle: live, mirror, archive, E2, contradiction, thin, E0, empty, E4",
        created_at="2026-10-02T12:30:00Z",
        fixtures=tuple(fixtures),
        relations=tuple(relations),
    )


def _request() -> InvestigationRequest:
    return InvestigationRequest(
        request_id="req-i5-golden",
        subject="Aurora Protocol status | Q4",
        question="Which Aurora claims are verified as of 2026-10-02?",
        created_at="2026-10-02T12:00:00Z",
        scope_tags=("aurora", "i5-golden"),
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


def _golden_batch(bundle: FixtureBundle | None = None) -> RecoveryBatchResult:
    return recover_request(
        _request(),
        _claims(),
        bundle=bundle or _golden_bundle(),
        target_urls_by_claim={
            "c-live": (LIVE_URL,),
            "c-mirror": (GONE_URL,),
            "c-archive": (ARCH_URL,),
            "c-corrob": (QB_URL, QC_URL, REPOST_URL),
            "c-contra": (DRAFT_URL, OCT_URL, NOV_URL),
            "c-thin": (THIN_URL,),
            "c-infer": (INFER_URL,),
            "c-empty": (EMPTY_URL,),
            "c-repro": (LIVE_URL,),
        },
        inferences={
            "c-infer": InferenceInput(
                rationale="No public announcement yet; inferred from 2026 roadmap cadence."
            )
        },
        reproductions_by_claim={
            "c-repro": (
                ReproductionInput(
                    reproduced_from=REPRO_DIGEST,
                    snapshot_ids=("snap-live",),
                    note="Recomputed readiness ratio from raw validator telemetry.",
                ),
            )
        },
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
    assert {e.stance for c in doc.claims for e in c.evidences} == {
        "supporting", "contradicting", "unknown",
    }
    assert {u.reason for u in doc.unknowns} == {
        "no_evidence", "no_captured_source", "insufficient_evidence",
        "unresolved_contradiction", "unresolved_source", "unknown_relation",
    }
    assert claims["c-live"].status == "verified"
    assert claims["c-corrob"].status == "corroborated"
    assert claims["c-contra"].status == "unresolved"
    assert claims["c-thin"].status == "unverified"
    assert claims["c-empty"].evidence_ids == ()
    assert doc.summary.affirmative_conclusions == 5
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
    doc = build_investigation_report(report, as_of=AS_OF)
    entry = doc.timeline[0]
    assert entry.is_original_source is False
    assert entry.category == "unknown"
    assert entry.availability == "unknown"
    assert entry.retrieved_at == snap.captured_at
    assert entry.archived_at == ""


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
    assert len(claim.supporting_evidence_ids) == 1
    assert len(claim.contradicting_evidence_ids) == 1
    assert len(claim.unknown_evidence_ids) == 1  # index_metadata shares draft URL group
    md = doc.to_markdown()
    section = md.split("### c-contra — unresolved", 1)[1].split("### c-empty", 1)[0]
    sup_pos = section.index("#### Supporting evidence (corroborating)")
    con_pos = section.index("#### Contradicting evidence")
    unk_pos = section.index("#### Unknown / unclassified evidence")
    assert sup_pos < con_pos < unk_pos
    sup_block = section[sup_pos:con_pos]
    con_block = section[con_pos:unk_pos]
    sup_id = claim.supporting_evidence_ids[0]
    con_id = claim.contradicting_evidence_ids[0]
    assert sup_id in sup_block and con_id not in sup_block
    assert con_id in con_block and sup_id not in con_block
    assert "unresolved_contradiction" in section


def test_unknown_relation_group_listed_and_excluded_from_independent_count() -> None:
    doc = _golden_document()
    claim = _claims_by_id(doc)["c-contra"]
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
    assert arch.archived_at == "2026-07-01T10:00:00Z"
    assert arch.retrieved_at == "2026-10-02T09:10:00Z"
    assert arch.category == "archive_snapshot"
    assert arch.availability == "available"
    assert arch.http_status == 200
    assert arch.is_original_source is False
    assert arch.uri.startswith("https://web.archive.fixture.invalid/")
    assert arch.claim_ids == ("c-archive",)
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
        replace(
            SourceDescriptor.from_snapshot(s),
            archived_at="2026-10-01T00:00:00Z" if s.snapshot_id == "snap-b" else "",
        )
        for s in snaps
    ]
    report = InvestigationReport(
        report_id="rep-tie", investigation_id="inv-tie", request=_request(),
        snapshots=snaps, generated_at=AS_OF,
    )
    doc = build_investigation_report(report, as_of=AS_OF, descriptors=descs)
    assert [t.snapshot_id for t in doc.timeline] == ["snap-a", "snap-c", "snap-b"]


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
    claim_rels = {
        c.claim_id: analyze_report(report, claim_id=c.claim_id, descriptors=descs)
        for c in report.claims
    }
    doc = build_investigation_report(
        report, as_of=AS_OF, recovery=batch,
        relations=analyze_report(report, descriptors=descs), claim_relations=claim_rels,
        fixtures=bundle.fixtures,
    )
    assert doc.to_canonical_bytes() == _golden_document().to_canonical_bytes()


def test_single_claim_recovery_result_accepted() -> None:
    batch = _golden_batch()
    single = next(r for r in batch.results if r.claim.claim_id == "c-thin")
    report = single.to_report(report_id="rep-single", generated_at=AS_OF)
    doc = build_investigation_report(report, as_of=AS_OF, recovery=single)
    assert doc.claims[0].recovery is not None
    assert doc.claims[0].recovery.settled_rung == "secondary_quote"
    assert doc.claims[0].unknowns[0].reason == "insufficient_evidence"


def test_refuted_claim_is_settled_but_not_affirmative() -> None:
    snap = SourceSnapshot(
        snapshot_id="snap-r", source_id="src-r", uri="https://r.fixture.invalid/x",
        captured_at="2026-10-02T09:00:00Z", content_hash=sha256_digest(b"r"),
    )
    claim = Claim(
        claim_id="c-ref", investigation_id="inv-ref", text="False statement",
        status="refuted", evidence_ids=("ev-r",),
    )
    ev = Evidence(evidence_id="ev-r", claim_id="c-ref", level="E1", snapshot_ids=("snap-r",))
    report = InvestigationReport(
        report_id="rep-ref", investigation_id="inv-ref", request=_request(),
        claims=(claim,), evidences=(ev,), snapshots=(snap,), generated_at=AS_OF,
    )
    doc = build_investigation_report(report, as_of=AS_OF)
    cr = doc.claims[0]
    assert cr.conclusion.is_settled is True and cr.conclusion.is_affirmative is False
    assert doc.summary.affirmative_conclusions == 0


def test_empty_report_renders_valid_json_and_markdown() -> None:
    report = InvestigationReport(
        report_id="rep-zero", investigation_id="inv-zero", request=_request(),
        generated_at=AS_OF,
    )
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
    batch = _golden_batch(bundle)
    rng = random.Random(1462)
    expected = _golden_document().to_canonical_bytes()
    for _ in range(5):
        claims = list(_claims())
        fixtures = list(bundle.fixtures)
        relations = list(bundle.relations)
        rng.shuffle(claims)
        rng.shuffle(fixtures)
        rng.shuffle(relations)
        perm_bundle = replace(bundle, fixtures=tuple(fixtures), relations=tuple(relations))
        perm_batch = recover_request(
            _request(), claims, bundle=perm_bundle,
            target_urls_by_claim={
                "c-live": (LIVE_URL,), "c-mirror": (GONE_URL,), "c-archive": (ARCH_URL,),
                "c-corrob": (REPOST_URL, QB_URL, QC_URL), "c-contra": (NOV_URL, DRAFT_URL, OCT_URL),
                "c-thin": (THIN_URL,), "c-infer": (INFER_URL,),
                "c-empty": (EMPTY_URL,), "c-repro": (LIVE_URL,),
            },
            inferences={"c-infer": InferenceInput(rationale="No public announcement yet; inferred from 2026 roadmap cadence.")},
            reproductions_by_claim={"c-repro": (ReproductionInput(
                reproduced_from=REPRO_DIGEST, snapshot_ids=("snap-live",),
                note="Recomputed readiness ratio from raw validator telemetry.",
            ),)},
        )
        assert perm_batch.results[0].claim.claim_id == claims[0].claim_id
        doc = build_report_from_recovery(
            perm_batch, report_id=REPORT_ID, as_of=AS_OF, fixtures=fixtures
        )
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
    batch = _golden_batch()
    report = batch.to_report(report_id=REPORT_ID, generated_at=AS_OF)
    # Report-wide analysis is NOT a valid claim-scoped analysis for c-thin.
    with pytest.raises(InvestigationReportError, match="snapshot scope mismatch"):
        build_investigation_report(
            report, as_of=AS_OF,
            claim_relations={"c-thin": analyze_report(report)},
        )
    partial = analyze_report(report, claim_id="c-thin")
    with pytest.raises(InvestigationReportError, match="snapshot scope mismatch"):
        build_investigation_report(report, as_of=AS_OF, relations=partial)
    with pytest.raises(InvestigationReportError, match="unknown claims"):
        build_investigation_report(
            report, as_of=AS_OF, claim_relations={"c-absent": partial}
        )


def test_recovery_mismatch_and_fixture_descriptor_conflict_rejected() -> None:
    bundle = _golden_bundle()
    batch = _golden_batch(bundle)
    other_req = replace(_request(), request_id="req-other")
    other_report = InvestigationReport(
        report_id="rep-x", investigation_id="inv-i5-golden", request=other_req,
        generated_at=AS_OF,
    )
    with pytest.raises(InvestigationReportError, match="request does not match"):
        build_investigation_report(other_report, as_of=AS_OF, recovery=batch)

    single = next(r for r in batch.results if r.claim.claim_id == "c-live")
    tampered_claim = replace(single.claim, text="tampered text")
    tampered = replace(single, claim=tampered_claim)
    report = batch.to_report(report_id=REPORT_ID, generated_at=AS_OF)
    with pytest.raises(InvestigationReportError, match="does not match report claim"):
        build_investigation_report(report, as_of=AS_OF, recovery=tampered)

    live_fx = next(f for f in bundle.fixtures if f.fixture_id == "fx-live")
    desc = SourceDescriptor.from_fixture(live_fx)
    conflicting = replace(desc, category="official_mirror")
    with pytest.raises(InvestigationReportError, match="disagree on category"):
        build_investigation_report(
            report, as_of=AS_OF, descriptors=(conflicting,), fixtures=(live_fx,)
        )


@pytest.mark.parametrize("bad_ts", [
    "2026-10-02", "2026-13-02T00:00:00Z", "2026-10-02T25:00:00Z",
    "2026-10-02T13:00:00", "2026-10-02T13:00:00+08:00", "２０２６-10-02T13:00:00Z",
])
def test_invalid_as_of_rejected(bad_ts: str) -> None:
    with pytest.raises(InvestigationReportError, match="YYYY-MM-DDTHH:MM:SSZ"):
        build_investigation_report(
            InvestigationReport(
                report_id="rep-ts", investigation_id="inv-ts", request=_request(),
                generated_at=AS_OF,
            ),
            as_of=bad_ts,
        )


def test_dto_gates_block_unsourced_settled_or_missing_unknowns() -> None:
    with pytest.raises(InvestigationReportError, match="is_settled/is_affirmative"):
        ClaimConclusion(
            status="unverified", headline="x", detail="y",
            is_settled=True, is_affirmative=True,
        )
    with pytest.raises(InvestigationReportError, match="standalone E3"):
        EvidenceSummary(
            evidence_id="ev-e2", claim_id="c-1", level="E2",
            level_description="two or more independent snapshots corroborate the claim",
            independence="independent", stance="unknown", is_linked=True,
            is_sourced=True, is_original_source=True, snapshot_ids=("s1", "s2"),
            group_roles=("unknown",),
        )
    empty_conc = ClaimConclusion(
        status="unverified", headline="Unknown (no evidence)",
        detail="none", is_settled=False, is_affirmative=False,
    )
    with pytest.raises(InvestigationReportError, match="requires at least one explicit unknown"):
        ClaimReport(
            claim_id="c-1", text="t", status="unverified", conclusion=empty_conc,
            has_evidence=False, has_sourced_evidence=False, evidence_level="",
            evidence_ids=(), linked_evidence_ids=(), supporting_evidence_ids=(),
            contradicting_evidence_ids=(), unknown_evidence_ids=(), evidences=(),
            groups=(), group_summary={}, snapshot_ids=(), relations=(),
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
    reversed_claims = {**base, "claims": list(reversed(base["claims"]))}
    with pytest.raises(InvestigationReportError, match="claims must be sorted"):
        InvestigationReportDocument.from_dict(reversed_claims)
    reversed_tl = {**base, "timeline": list(reversed(base["timeline"]))}
    with pytest.raises(InvestigationReportError, match="timeline must be sorted"):
        InvestigationReportDocument.from_dict(reversed_tl)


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
    claim = Claim(
        claim_id="c-md", investigation_id="inv-md",
        text="First line | second \\ third\n## Injected heading",
    )
    snap = SourceSnapshot(
        snapshot_id="snap-md", source_id="src-md", uri="https://md.fixture.invalid/x",
        captured_at="2026-10-02T09:00:00Z", content_hash=sha256_digest(b"md"),
        excerpt="excerpt | with pipe",
    )
    ev = Evidence(
        evidence_id="ev-md", claim_id="c-md", level="E1", snapshot_ids=("snap-md",),
        note="note | pipe\nnew line",
    )
    report = InvestigationReport(
        report_id="rep-md", investigation_id="inv-md", request=_request(),
        claims=(replace(claim, evidence_ids=("ev-md",)),), evidences=(ev,),
        snapshots=(snap,), generated_at=AS_OF,
    )
    md = build_investigation_report(report, as_of=AS_OF).to_markdown()
    assert "note \\| pipe new line" in md
    assert "\n## Injected heading" not in md
    for line in md.splitlines():
        if line.startswith("| `ev-md`"):
            # 9 columns -> 10 unescaped pipes
            unescaped = line.replace("\\|", "").count("|")
            assert unescaped == 10, line


# ---------------------------------------------------------------------------
# Offline purity guard
# ---------------------------------------------------------------------------


def test_modules_import_no_network_fs_or_clock() -> None:
    for name in (
        "investigation_report.py",
        "investigation_report_models.py",
        "investigation_report_render.py",
    ):
        text = (SRC_DIR / name).read_text(encoding="utf-8")
        for banned in (
            "socket", "urllib", "requests", "httpx", "aiohttp", "pathlib",
            "time", "random", "uuid",
        ):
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
