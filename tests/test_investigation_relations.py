"""Investigation Mode I4 source relation and independence group tests (#1461).

Acceptance criteria covered:
- distinguish original, official mirror, syndicated copy, quote, update,
  contradiction, and unknown relations;
- deterministic canonical URL grouping (scheme/host case, default ports,
  fragments, tracking parameter stripping, query semantics preserved);
- reposts/mirrors/quotes/updates never inflate independent corroboration;
- reports/summaries expose both ``article_count`` and
  ``independent_group_count``;
- uncertain relations stay ``unknown`` and are never guessed ``independent``;
- I1/I2 dedup invariants do not regress (including same-origin E2 rejection);
- offline boundary: no network calls or network imports.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import random
import socket
import subprocess
import sys
import time
import urllib.request
from dataclasses import replace
from typing import Any

import pytest

from trustforge.investigation_contract import (
    Claim,
    Evidence,
    InvestigationContractError,
    InvestigationReport,
    InvestigationRequest,
    SourceRelation,
    SourceSnapshot,
)
from trustforge.investigation_fixtures import (
    FixtureBundle,
    SourceFixture,
    load_fixture_bundle,
    sha256_digest,
)
from trustforge.investigation_relations import (
    GROUP_ROLES,
    MAX_QUOTE_COMPARISONS,
    MAX_QUOTE_SCAN_PAIRS,
    RELATION_KINDS,
    RELATION_SCHEMA,
    InvestigationRelationError,
    RelationAnalysis,
    RelationClassification,
    SourceDescriptor,
    SourceGroup,
    analyze_bundle,
    analyze_report,
    analyze_sources,
    canonicalize_url,
    classify_relation,
)

FIXTURE_DIR = pathlib.Path(__file__).parent / "fixtures" / "investigation"
RELATION_BUNDLE_PATH = FIXTURE_DIR / "relation_fixtures_v1.json"
I2_BUNDLE_PATH = FIXTURE_DIR / "source_fixtures_v1.json"
MODULE_PATH = (
    pathlib.Path(__file__).parent.parent / "src" / "trustforge" / "investigation_relations.py"
)

QUOTE_TEXT = "The Aurora Protocol v2.5 upgrade activates on 2026-11-15T00:00:00Z at block 9,100,000."
ORIGIN_URL = "https://Aurora.Fixture.Invalid:443/announcements/2026-10-01-upgrade?utm_source=site#notice"
ORIGIN_KEY = "https://aurora.fixture.invalid/announcements/2026-10-01-upgrade"
ARTIFACT_DIGEST = "sha256:" + "34" * 32


# ---------------------------------------------------------------------------
# Offline guard
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("network access is forbidden in investigation relation tests")

    for attr in ("connect", "connect_ex", "sendto", "sendmsg"):
        if hasattr(socket.socket, attr):
            monkeypatch.setattr(socket.socket, attr, _forbidden)
    for attr in (
        "create_connection",
        "getaddrinfo",
        "gethostbyname",
        "gethostbyname_ex",
        "getnameinfo",
    ):
        monkeypatch.setattr(socket, attr, _forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", _forbidden)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _relation_bundle() -> FixtureBundle:
    return load_fixture_bundle(RELATION_BUNDLE_PATH)


def _i2_bundle() -> FixtureBundle:
    return load_fixture_bundle(I2_BUNDLE_PATH, require_full_coverage=True)


def _snapshot(
    sid: str,
    *,
    source_id: str | None = None,
    uri: str | None = None,
    content: bytes | None = None,
    kind: str = "secondary",
    excerpt: str = "",
    captured_at: str = "2026-10-01T09:00:00Z",
) -> SourceSnapshot:
    body = content if content is not None else f"body of {sid}".encode("utf-8")
    return SourceSnapshot(
        snapshot_id=sid,
        source_id=source_id or f"src-{sid}",
        uri=uri or f"https://{sid}.fixture.invalid/story",
        captured_at=captured_at,
        content_hash=sha256_digest(body),
        kind=kind,
        excerpt=excerpt,
    )


def _descriptor(
    sid: str,
    *,
    payload: bytes | None = None,
    **kwargs: Any,
) -> SourceDescriptor:
    snap_kwargs = {
        k: kwargs.pop(k)
        for k in ("source_id", "uri", "kind", "excerpt", "captured_at")
        if k in kwargs
    }
    snap = _snapshot(sid, content=payload, **snap_kwargs)
    return SourceDescriptor(snapshot=snap, payload=payload or b"", **kwargs)


def _rel(
    rid: str, src: str, dst: str, relation: str = "corroborates", independence: str = "unknown"
) -> SourceRelation:
    return SourceRelation(
        relation_id=rid, from_snapshot=src, to_snapshot=dst,
        relation=relation, independence=independence,
    )


def _request() -> InvestigationRequest:
    return InvestigationRequest(
        request_id="req-i4-test",
        subject="Aurora Protocol v2.5 upgrade",
        question="When does v2.5 activate?",
        created_at="2026-10-03T01:00:00Z",
    )


def _subset_bundle(bundle: FixtureBundle, fixture_ids: set[str]) -> FixtureBundle:
    fixtures = tuple(f for f in bundle.fixtures if f.fixture_id in fixture_ids)
    keep_sids = {f.snapshot.snapshot_id for f in fixtures if f.snapshot is not None}
    relations = tuple(
        r
        for r in bundle.relations
        if r.from_snapshot in keep_sids and r.to_snapshot in keep_sids
    )
    return FixtureBundle(
        bundle_id=bundle.bundle_id,
        description=bundle.description,
        created_at=bundle.created_at,
        fixtures=fixtures,
        relations=relations,
    )


# ---------------------------------------------------------------------------
# Acceptance: golden fixture, both counts, repost dedup, determinism
# ---------------------------------------------------------------------------


def test_golden_bundle_round_trips_and_classifies_all_seven_kinds() -> None:
    raw = RELATION_BUNDLE_PATH.read_bytes().strip()
    bundle = _relation_bundle()
    assert bundle.to_canonical_bytes() == raw

    analysis = analyze_bundle(bundle)
    assert analysis.schema == RELATION_SCHEMA
    assert analysis.article_count == 8
    assert analysis.independent_group_count == 2
    assert analysis.contradicting_group_count == 1
    assert analysis.unknown_group_count == 1
    assert analysis.origin_group_count == 4
    assert analysis.same_origin_copy_count == 4

    origin_group = analysis.group_for_snapshot("snap-rel-live-original")
    assert origin_group.anchor_snapshot_id == "snap-rel-live-original"
    assert set(origin_group.member_kinds) == {
        "official_mirror",
        "syndicated_copy",
        "quote",
        "update",
    }
    assert origin_group.role == "corroborating"
    assert origin_group.article_count == 5

    roles = {g.anchor_snapshot_id: g.role for g in analysis.groups}
    assert roles == {
        "snap-rel-live-original": "corroborating",
        "snap-rel-independent-outlet": "corroborating",
        "snap-rel-contradiction": "contradicting",
        "snap-rel-unknown": "unknown",
    }
    assert set(GROUP_ROLES) == {"corroborating", "contradicting", "unknown"}
    assert set(RELATION_KINDS) == {
        "original",
        "official_mirror",
        "syndicated_copy",
        "quote",
        "update",
        "contradiction",
        "unknown",
    }


def test_summary_exposes_article_count_and_independent_group_count() -> None:
    analysis = analyze_bundle(_relation_bundle())
    summary = analysis.to_summary_dict()
    assert summary["article_count"] == 8
    assert summary["independent_group_count"] == 2
    line = analysis.format_summary()
    assert "article_count=8" in line
    assert "independent_group_count=2" in line
    assert "contradicting_groups=1" in line
    assert "unknown_groups=1" in line


def test_reposts_mirrors_quotes_and_updates_do_not_inflate_independent_count() -> None:
    bundle = _relation_bundle()
    same_origin_ids = {
        "fix-rel-live-original",
        "fix-rel-official-mirror",
        "fix-rel-syndicated-copy",
        "fix-rel-quote",
        "fix-rel-live-update",
    }
    stripped = _subset_bundle(bundle, same_origin_ids)
    # Drop every declared relation: URL keys + content hash alone must still
    # collapse all five captures into one independent source group.
    stripped = replace(stripped, relations=())
    analysis = analyze_bundle(stripped)
    assert analysis.article_count == 5
    assert analysis.independent_group_count == 1
    assert analysis.origin_group_count == 1
    assert analysis.same_origin_copy_count == 4
    assert analysis.contradicting_group_count == 0
    assert analysis.unknown_group_count == 0

    # With no corroborating independent outlet, a claim cannot reach E2 even if
    # a caller tries to cite the mirror, wire repost, or quote alongside origin.
    origin = stripped.get("fix-rel-live-original").snapshot
    mirror = stripped.get("fix-rel-official-mirror").snapshot
    assert origin is not None and mirror is not None
    fake_e2 = Evidence(
        evidence_id="ev-fake-e2",
        claim_id="c-fake",
        level="E2",
        snapshot_ids=(origin.snapshot_id, mirror.snapshot_id),
        independence="independent",
    )
    claim = Claim(
        claim_id="c-fake",
        investigation_id="inv-i4",
        text="inflated repost corroboration",
        status="corroborated",
        evidence_ids=("ev-fake-e2",),
    )
    with pytest.raises(InvestigationContractError, match="same source group"):
        InvestigationReport(
            report_id="r-fake-e2",
            investigation_id="inv-i4",
            request=_request(),
            claims=(claim,),
            evidences=(fake_e2,),
            snapshots=tuple(
                f.snapshot for f in stripped.fixtures if f.snapshot is not None
            ),
            relations=analysis.effective_relations(),
            generated_at="2026-10-03T01:00:00Z",
        )


def test_i2_golden_bundle_has_seven_articles_and_two_independent_groups() -> None:
    bundle = _i2_bundle()
    analysis = analyze_bundle(bundle)
    assert analysis.article_count == 7
    assert analysis.independent_group_count == 2
    assert analysis.unknown_group_count == 0
    assert analysis.contradicting_group_count == 0
    origin_group = analysis.group_for_snapshot("snap-live-original")
    assert origin_group.article_count == 6
    assert analysis.group_for_snapshot("snap-secondary-corroboration").role == "corroborating"


def test_analysis_is_order_independent_and_stable_across_hash_seeds() -> None:
    bundle = _relation_bundle()
    expected = analyze_bundle(bundle)
    assert RelationAnalysis.from_canonical_bytes(expected.to_canonical_bytes()) == expected
    for _ in range(5):
        assert analyze_bundle(bundle).to_canonical_bytes() == expected.to_canonical_bytes()

    rng = random.Random(1461)
    for _ in range(5):
        shuffled_fixtures = list(bundle.fixtures)
        shuffled_relations = list(bundle.relations)
        rng.shuffle(shuffled_fixtures)
        rng.shuffle(shuffled_relations)
        shuffled = replace(
            bundle, fixtures=tuple(shuffled_fixtures), relations=tuple(shuffled_relations)
        )
        assert analyze_bundle(shuffled).to_canonical_bytes() == expected.to_canonical_bytes()

    repo_root = pathlib.Path(__file__).parent.parent
    code = (
        "from trustforge.investigation_fixtures import load_fixture_bundle; "
        "from trustforge.investigation_relations import analyze_bundle; "
        f"b = load_fixture_bundle({str(RELATION_BUNDLE_PATH)!r}); "
        "print(analyze_bundle(b).to_canonical_bytes().hex())"
    )
    outputs = []
    for seed in ("0", "1", "424242"):
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            cwd=str(repo_root),
            env={
                "PYTHONPATH": str(repo_root / "src"),
                "PATH": "/usr/bin:/bin",
                "PYTHONHASHSEED": seed,
            },
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        outputs.append(result.stdout.strip())
    assert len(set(outputs)) == 1
    assert bytes.fromhex(outputs[0]) == expected.to_canonical_bytes()


# ---------------------------------------------------------------------------
# Acceptance: canonical URL grouping beyond verbatim URL matching
# ---------------------------------------------------------------------------


def test_url_variants_group_together_and_block_i1_e2_corroboration() -> None:
    tracked = _snapshot(
        "snap-tracked",
        source_id="src-tracked",
        uri="HTTPS://News.Fixture.Invalid:443/story/aurora?utm_source=rss&id=7#top",
    )
    clean = _snapshot(
        "snap-clean",
        source_id="src-clean",
        uri="https://news.fixture.invalid/story/aurora?id=7",
    )
    analysis = analyze_sources([clean, tracked])
    assert analysis.article_count == 2
    assert analysis.independent_group_count == 1
    assert analysis.origin_group_count == 1
    auto = [
        r for r in analysis.effective_relations() if r.relation_id.startswith("auto-origin-")
    ]
    assert len(auto) == 1
    assert (auto[0].from_snapshot, auto[0].to_snapshot) == ("snap-tracked", "snap-clean")
    assert (auto[0].relation, auto[0].independence) == ("same_source_group", "same_entity")

    ev = Evidence(
        evidence_id="ev-url-e2",
        claim_id="c-url",
        level="E2",
        snapshot_ids=("snap-tracked", "snap-clean"),
        independence="independent",
    )
    claim = Claim(
        claim_id="c-url",
        investigation_id="inv-i4",
        text="tracking-param duplicate corroboration",
        status="corroborated",
        evidence_ids=("ev-url-e2",),
    )
    with pytest.raises(InvestigationContractError, match="same source group"):
        InvestigationReport(
            report_id="r-url-e2",
            investigation_id="inv-i4",
            request=_request(),
            claims=(claim,),
            evidences=(ev,),
            snapshots=(clean, tracked),
            relations=analysis.effective_relations(),
            generated_at="2026-10-03T01:00:00Z",
        )

    # Different semantic query (?id=8) is NOT merged and stays unknown.
    other_id = _snapshot(
        "snap-other-id",
        source_id="src-other-id",
        uri="https://news.fixture.invalid/story/aurora?id=8&utm_source=rss",
    )
    distinct = analyze_sources([tracked, other_id])
    assert distinct.article_count == 2
    assert distinct.independent_group_count == 1
    assert distinct.unknown_group_count == 1


# ---------------------------------------------------------------------------
# Acceptance: pairwise relation classification rules
# ---------------------------------------------------------------------------


def test_classify_original_mirror_syndicated_quote_update_contradiction_unknown() -> None:
    live_payload = (FIXTURE_DIR / "relation_sources" / "live_original.html").read_bytes()
    quote_payload = (FIXTURE_DIR / "relation_sources" / "quote.html").read_bytes()
    live = _descriptor(
        "snap-live",
        payload=live_payload,
        category="live_original",
        kind="primary",
        source_id="src-team",
        uri="https://team.fixture.invalid/notice?utm_source=web",
        excerpt=QUOTE_TEXT,
    )
    mirror = _descriptor(
        "snap-mirror",
        payload=live_payload,
        category="official_mirror",
        kind="primary",
        source_id="src-mirror",
        uri="https://mirror.fixture.invalid/notice",
        canonical_url="https://team.fixture.invalid/notice",
        excerpt=QUOTE_TEXT,
    )
    wire = _descriptor(
        "snap-wire",
        payload=live_payload,
        category="secondary_quotation",
        source_id="src-wire",
        uri="https://wire.fixture.invalid/notice",
        excerpt=QUOTE_TEXT,
    )
    quote = _descriptor(
        "snap-quote",
        payload=quote_payload,
        category="secondary_quotation",
        source_id="src-press",
        uri="https://press.fixture.invalid/analysis",
        excerpt=QUOTE_TEXT,
        captured_at="2026-10-01T10:00:00Z",
    )
    update = _descriptor(
        "snap-update",
        payload=b"<html>Updated: v2.5.1 required before activation.</html>",
        category="live_original",
        kind="primary",
        source_id="src-team",
        uri="https://team.fixture.invalid/notice?utm_medium=email",
        excerpt="Updated: v2.5.1 required before activation.",
        captured_at="2026-10-02T09:00:00Z",
    )
    independent = _descriptor(
        "snap-independent",
        category="secondary_quotation",
        source_id="src-validators",
        uri="https://validators.fixture.invalid/report",
        excerpt="Independent telemetry confirms 94% readiness for activation.",
    )
    critic = _descriptor(
        "snap-critic",
        source_id="src-critic",
        uri="https://critic.fixture.invalid/delay",
        excerpt="Activation has slipped to December 2026 according to sources.",
    )
    stranger = _descriptor(
        "snap-stranger",
        source_id="src-stranger",
        uri="https://blog.fixture.invalid/post",
        excerpt="Community members discuss validator rewards for next year.",
    )

    assert classify_relation(mirror, live).kind == "official_mirror"
    assert classify_relation(live, mirror).kind == "original"
    assert classify_relation(live, mirror).independence == "same_entity"
    assert classify_relation(wire, live).kind == "syndicated_copy"
    assert classify_relation(quote, live).kind == "quote"
    assert classify_relation(update, live).kind == "update"
    assert classify_relation(live, update).kind == "original"  # earlier edition, not a copy
    assert classify_relation(live, update).independence == "same_entity"

    # Explicit declaration for update with no URL/source overlap.
    declared_update = update.with_declaration(
        kind="update", target="snap-stranger", independence="unknown"
    )
    cls = classify_relation(declared_update, stranger)
    assert (cls.kind, cls.independence, cls.i1_relation) == (
        "update",
        "same_entity",
        "derives_from",
    )

    corrob = _rel("rel-ind-corrob", "snap-independent", "snap-live", independence="independent")
    cls_ind = classify_relation(independent, live, relations=(corrob,))
    assert (cls_ind.kind, cls_ind.independence, cls_ind.i1_relation) == (
        "original", "independent", "corroborates",
    )

    contra = _rel("rel-contra", "snap-critic", "snap-live", "contradicts")
    cls_contra = classify_relation(critic, live, relations=(contra,))
    assert (cls_contra.kind, cls_contra.i1_relation) == ("contradiction", "contradicts")
    assert classify_relation(live, critic, relations=(contra,)).kind == "contradiction"

    cls_unknown = classify_relation(stranger, live)
    assert (cls_unknown.kind, cls_unknown.independence, cls_unknown.i1_relation) == (
        "unknown", "unknown", "",
    )
    assert cls_unknown.to_source_relation() is None

    with pytest.raises(InvestigationRelationError, match="against itself"):
        classify_relation(live, live)


def test_short_excerpt_is_not_mistaken_for_quote() -> None:
    payload = b"<html><body>The Aurora Protocol upgrade notice body text.</body></html>"
    live = _descriptor("snap-p", payload=payload, kind="primary", excerpt="The Aurora Protocol")
    short = _descriptor("snap-s", excerpt="The", kind="secondary")
    assert classify_relation(short, live).kind == "unknown"


def test_derives_from_with_sloppy_independent_label_still_same_entity() -> None:
    live_payload = (FIXTURE_DIR / "relation_sources" / "live_original.html").read_bytes()
    live = _descriptor(
        "snap-live", payload=live_payload, kind="primary", excerpt=QUOTE_TEXT
    )
    quote = _descriptor(
        "snap-q",
        category="secondary_quotation",
        kind="secondary",
        excerpt=QUOTE_TEXT,
    )
    sloppy = _rel("rel-sloppy", "snap-q", "snap-live", "derives_from", "independent")
    cls = classify_relation(quote, live, relations=(sloppy,))
    assert (cls.kind, cls.independence) == ("quote", "same_entity")
    analysis = analyze_sources([live, quote], (sloppy,))
    assert analysis.article_count == 2
    assert analysis.independent_group_count == 1


def test_explicit_independent_corroboration_overrides_soft_quote_heuristic() -> None:
    live_payload = (FIXTURE_DIR / "relation_sources" / "live_original.html").read_bytes()
    live = _descriptor("snap-live", payload=live_payload, kind="primary", excerpt=QUOTE_TEXT)
    reporter = _descriptor(
        "snap-reporter",
        category="secondary_quotation",
        excerpt=QUOTE_TEXT,
        uri="https://reporter.fixture.invalid/story",
    )
    # Without declaration, quoting the primary payload is not independent.
    assert classify_relation(reporter, live).kind == "quote"
    assert analyze_sources([live, reporter]).independent_group_count == 1

    edge = _rel("rel-reporter-ind", "snap-reporter", "snap-live", independence="independent")
    assert classify_relation(reporter, live, relations=(edge,)).kind == "original"
    analysis = analyze_sources([live, reporter], (edge,))
    assert analysis.independent_group_count == 2


def test_explicit_original_declaration_requires_independent_to_corroborate() -> None:
    live = _descriptor("snap-live", kind="primary")
    outlet = _descriptor("snap-outlet")
    declared = outlet.with_declaration(kind="original", target="snap-live")
    cls = classify_relation(declared, live)
    assert (cls.kind, cls.independence) == ("unknown", "unknown")
    assert analyze_sources([live, declared]).independent_group_count == 1

    confirmed = outlet.with_declaration(
        kind="original", target="snap-live", independence="independent"
    )
    analysis = analyze_sources([live, confirmed])
    assert analysis.independent_group_count == 2
    assert any(
        r.relation == "corroborates" and r.independence == "independent"
        for r in analysis.relations
    )


def test_archive_copy_of_independent_outlet_joins_outlet_group_not_origin() -> None:
    live_payload = (FIXTURE_DIR / "relation_sources" / "live_original.html").read_bytes()
    outlet_payload = (FIXTURE_DIR / "relation_sources" / "independent_outlet.html").read_bytes()
    live = _descriptor(
        "snap-live", payload=live_payload, kind="primary", category="live_original"
    )
    outlet = _descriptor(
        "snap-outlet",
        payload=outlet_payload,
        kind="secondary",
        category="secondary_quotation",
        excerpt="Independent telemetry confirms 94% readiness for the 2026-11-15T00:00:00Z activation.",
    )
    archive = _descriptor(
        "snap-archive",
        payload=outlet_payload,
        kind="primary",
        category="archive_snapshot",
        canonical_url="https://snap-outlet.fixture.invalid/story",
    )
    corrob = _rel("rel-outlet-live", "snap-outlet", "snap-live", independence="independent")
    analysis = analyze_sources([live, outlet, archive], (corrob,))
    assert analysis.article_count == 3
    assert analysis.independent_group_count == 2
    assert analysis.group_for_snapshot("snap-archive").anchor_snapshot_id == "snap-outlet"
    assert analysis.group_for_snapshot("snap-live").article_count == 1


# ---------------------------------------------------------------------------
# Acceptance: unknown is never guessed independent
# ---------------------------------------------------------------------------


def test_unrelated_live_originals_without_relation_stay_unknown() -> None:
    a = _descriptor("snap-a", kind="primary", category="live_original")
    b = _descriptor("snap-b", kind="primary", category="live_original")
    analysis = analyze_sources([a, b])
    assert analysis.article_count == 2
    assert analysis.independent_group_count == 1
    assert analysis.unknown_group_count == 1
    assert analysis.group_for_snapshot("snap-b").role == "unknown"
    assert classify_relation(b, a).independence == "unknown"


def test_corroborates_with_unknown_independence_is_not_counted() -> None:
    a = _descriptor("snap-a")
    b = _descriptor("snap-b")
    rel = _rel("rel-maybe", "snap-b", "snap-a")
    analysis = analyze_sources([a, b], (rel,))
    assert analysis.article_count == 2
    assert analysis.independent_group_count == 1
    assert analysis.unknown_group_count == 1


def test_mixed_confirmed_and_unknown_groups_counts_only_confirmed() -> None:
    a = _descriptor("snap-a", kind="primary", category="live_original")
    b = _descriptor("snap-b")
    c = _descriptor("snap-c")
    rel = _rel("rel-b-a", "snap-b", "snap-a", independence="independent")
    analysis = analyze_sources([a, b, c], (rel,))
    assert analysis.article_count == 3
    assert analysis.independent_group_count == 2
    assert analysis.unknown_group_count == 1
    assert analysis.group_for_snapshot("snap-c").role == "unknown"


def test_empty_input_produces_zero_counts() -> None:
    analysis = analyze_sources([])
    assert analysis.article_count == 0
    assert analysis.independent_group_count == 0
    assert analysis.origin_group_count == 0
    assert analysis.format_summary().startswith("article_count=0 independent_group_count=0")


# ---------------------------------------------------------------------------
# Acceptance: dedup invariants, contradiction gating, I1 report bridge
# ---------------------------------------------------------------------------


def test_independent_corroboration_inside_same_origin_group_rejected() -> None:
    bundle = replace(_relation_bundle(), relations=())
    bad = _rel(
        "rel-bad-mirror", "snap-rel-live-original", "snap-rel-official-mirror",
        independence="independent",
    )
    with pytest.raises(InvestigationRelationError, match="same-origin snapshots"):
        analyze_bundle(bundle, extra_relations=(bad,))

    declared = SourceDescriptor.from_fixture(bundle.get("fix-rel-official-mirror"))
    declared = declared.with_declaration(
        kind="original", target="snap-rel-live-original", independence="independent"
    )
    live = SourceDescriptor.from_fixture(bundle.get("fix-rel-live-original"))
    with pytest.raises(InvestigationRelationError, match="same-origin snapshots"):
        analyze_sources([live, declared])


def test_contradiction_blocks_group_from_corroborating_set() -> None:
    a = _descriptor("snap-a", kind="primary", category="live_original")
    b = _descriptor("snap-b")
    c = _descriptor("snap-c")
    rels = (
        _rel("rel-c-a-ind", "snap-c", "snap-a", independence="independent"),
        _rel("rel-b-a-contra", "snap-b", "snap-a", "contradicts"),
        # A bogus independent edge from a contradicting group cannot sneak in.
        _rel("rel-b-c-ind", "snap-b", "snap-c", independence="independent"),
    )
    analysis = analyze_sources([a, b, c], rels)
    assert analysis.independent_group_count == 2
    assert analysis.contradicting_group_count == 1
    assert analysis.group_for_snapshot("snap-b").role == "contradicting"


def test_analysis_relations_bridge_to_i1_report_for_e2_and_contradiction() -> None:
    bundle = _subset_bundle(
        _relation_bundle(),
        {
            "fix-rel-live-original",
            "fix-rel-official-mirror",
            "fix-rel-independent-outlet",
            "fix-rel-contradiction",
        },
    )
    analysis = analyze_bundle(bundle)
    snaps = tuple(f.snapshot for f in bundle.fixtures if f.snapshot is not None)
    snap_map = {s.snapshot_id: s for s in snaps}

    good_e2 = Evidence(
        evidence_id="ev-good-e2", claim_id="c-good", level="E2",
        snapshot_ids=("snap-rel-live-original", "snap-rel-independent-outlet"),
        independence="independent",
    )
    good_claim = Claim(
        claim_id="c-good", investigation_id="inv-i4", text="v2.5 activates on 2026-11-15",
        status="corroborated", evidence_ids=("ev-good-e2",),
    )
    report = InvestigationReport(
        report_id="r-good",
        investigation_id="inv-i4",
        request=_request(),
        claims=(good_claim,),
        evidences=(good_e2,),
        snapshots=snaps,
        relations=analysis.effective_relations(),
        generated_at="2026-10-03T01:00:00Z",
    )
    assert report.claims[0].status == "corroborated"

    bad_e2 = replace(good_e2, snapshot_ids=("snap-rel-live-original", "snap-rel-contradiction"))
    bad_claim = replace(good_claim, claim_id="c-bad", evidence_ids=("ev-good-e2",))
    with pytest.raises(InvestigationContractError, match="contradicting source groups"):
        InvestigationReport(
            report_id="r-bad",
            investigation_id="inv-i4",
            request=_request(),
            claims=(bad_claim,),
            evidences=(bad_e2,),
            snapshots=snaps,
            relations=analysis.effective_relations(),
            generated_at="2026-10-03T01:00:00Z",
        )

    # Full golden bundle: a settled claim cannot hide the contradicting snapshot.
    full = analyze_bundle(_relation_bundle())
    full_snaps = tuple(
        f.snapshot for f in _relation_bundle().fixtures if f.snapshot is not None
    )
    e3 = Evidence(
        evidence_id="ev-e3", claim_id="c-settled", level="E3",
        snapshot_ids=("snap-rel-live-original",),
    )
    e1_critique = Evidence(
        evidence_id="ev-critique", claim_id="c-settled", level="E1",
        snapshot_ids=("snap-rel-contradiction",),
    )
    settled = Claim(
        claim_id="c-settled", investigation_id="inv-i4", text="date settled",
        status="verified", evidence_ids=("ev-e3",),
    )
    with pytest.raises(InvestigationContractError, match="contradictory evidence"):
        InvestigationReport(
            report_id="r-settled",
            investigation_id="inv-i4",
            request=_request(),
            claims=(settled,),
            evidences=(e3, e1_critique),
            snapshots=full_snaps,
            relations=full.effective_relations(),
            generated_at="2026-10-03T01:00:00Z",
        )
    unresolved = InvestigationReport(
        report_id="r-unresolved",
        investigation_id="inv-i4",
        request=_request(),
        claims=(replace(settled, status="unresolved"),),
        evidences=(e3, e1_critique),
        snapshots=full_snaps,
        relations=full.effective_relations(),
        generated_at="2026-10-03T01:00:00Z",
    )
    assert unresolved.unresolved_claim_ids() == ("c-settled",)
    assert snap_map["snap-rel-independent-outlet"].kind == "secondary"


def test_analyze_report_scopes_to_claim_evidence() -> None:
    bundle = _relation_bundle()
    descriptors = [
        SourceDescriptor.from_fixture(f) for f in bundle.fixtures if f.snapshot is not None
    ]
    live_ev = Evidence(
        evidence_id="ev-live", claim_id="c-scope", level="E3",
        snapshot_ids=("snap-rel-live-original",),
    )
    outlet_ev = Evidence(
        evidence_id="ev-outlet", claim_id="c-scope", level="E1",
        snapshot_ids=("snap-rel-independent-outlet",),
    )
    mirror_ev = Evidence(
        evidence_id="ev-mirror", claim_id="c-other", level="E3",
        snapshot_ids=("snap-rel-official-mirror",),
    )
    report = bundle.to_report(
        report_id="r-scope",
        investigation_id="inv-i4",
        request=_request(),
        claims=(
            Claim(
                claim_id="c-scope", investigation_id="inv-i4", text="scoped claim",
                status="corroborated", evidence_ids=("ev-live", "ev-outlet"),
            ),
            Claim(
                claim_id="c-other", investigation_id="inv-i4", text="other claim",
                status="verified", evidence_ids=("ev-mirror",),
            ),
        ),
        evidences=(live_ev, outlet_ev, mirror_ev),
        generated_at="2026-10-03T01:00:00Z",
    )
    # Induced subgraph over {live-original, independent-outlet}: the bundle's
    # corroborates edge targets snap-rel-quote (uncited), so no independence is
    # guessed across the missing bridge.
    scoped = analyze_report(report, claim_id="c-scope", descriptors=descriptors)
    assert scoped.article_count == 2
    assert scoped.independent_group_count == 1
    assert scoped.unknown_group_count == 1

    # With an explicit in-scope declaration, the same two articles confirm 2 groups.
    declared = tuple(
        d.with_declaration(kind="original", target="snap-rel-live-original", independence="independent")
        if d.snapshot_id == "snap-rel-independent-outlet"
        else d
        for d in descriptors
    )
    confirmed = analyze_report(report, claim_id="c-scope", descriptors=declared)
    assert confirmed.article_count == 2
    assert confirmed.independent_group_count == 2

    whole = analyze_report(report, descriptors=descriptors)
    assert whole.article_count == 8
    assert whole.independent_group_count == 2

    with pytest.raises(InvestigationRelationError, match="unknown claim_id"):
        analyze_report(report, claim_id="c-missing")
    bad_hint = SourceDescriptor(
        snapshot=replace(descriptors[0].snapshot, content_hash="sha256:" + "00" * 32)
    )
    with pytest.raises(InvestigationRelationError, match="conflicts with report snapshot"):
        analyze_report(report, descriptors=(bad_hint,))


# ---------------------------------------------------------------------------
# Defensive validation and serialization edges
# ---------------------------------------------------------------------------


def test_descriptor_validation_and_declaration_rules() -> None:
    snap = _snapshot("snap-1")
    with pytest.raises(InvestigationRelationError, match="requires declared_target"):
        SourceDescriptor(snapshot=snap, declared_kind="quote")
    with pytest.raises(InvestigationRelationError, match="self-loop"):
        SourceDescriptor(
            snapshot=snap, declared_kind="update", declared_target="snap-1"
        )
    with pytest.raises(InvestigationRelationError, match="non-unknown independence"):
        SourceDescriptor(snapshot=snap, declared_kind="unknown", declared_independence="independent")
    with pytest.raises(InvestigationRelationError, match="declared_kind"):
        SourceDescriptor(snapshot=snap, declared_kind="not-a-kind")
    with pytest.raises(InvestigationRelationError, match="canonicalize|http"):
        SourceDescriptor(snapshot=snap, canonical_url="ftp://example.invalid/x")
    with pytest.raises(InvestigationRelationError, match="sha256 mismatch"):
        SourceDescriptor(snapshot=snap, payload=b"tampered")
    payload = b"<html>body of snap-1</html>"
    desc = SourceDescriptor.from_dict(
        {**SourceDescriptor(snapshot=snap).to_dict(), "category": "live_original"}
    )
    assert desc.category == "live_original"
    assert SourceDescriptor.from_snapshot(snap).url_keys() == frozenset(
        {"https://snap-1.fixture.invalid/story"}
    )
    assert payload


def test_classification_and_group_invariants_enforced() -> None:
    with pytest.raises(InvestigationRelationError, match="unknown relation kind"):
        RelationClassification("snap-a", "snap-b", "unknown", "independent")
    with pytest.raises(InvestigationRelationError, match="same_entity"):
        RelationClassification("snap-a", "snap-b", "quote", "independent", "derives_from")
    with pytest.raises(InvestigationRelationError, match="corroborates"):
        RelationClassification("snap-a", "snap-b", "original", "independent", "same_source_group")
    rel = _rel("rel-ab", "snap-a", "snap-b", independence="independent")
    projected = RelationClassification(
        "snap-a", "snap-b", "original", "independent", "corroborates", "test"
    ).to_source_relation("rel-ab")
    assert projected == replace(rel, note="I4 original (test)")


def test_analysis_rejects_bad_inputs_and_fabricated_summaries() -> None:
    a = _descriptor("snap-a")
    b = _descriptor("snap-b")
    with pytest.raises(InvestigationRelationError, match="duplicate snapshot_id"):
        analyze_sources([a, a])
    with pytest.raises(InvestigationRelationError, match="self-loop"):
        analyze_sources([a], (_rel("rel-self", "snap-a", "snap-a"),))
    with pytest.raises(InvestigationRelationError, match="unknown snapshot"):
        analyze_sources([a], (_rel("rel-dangling", "snap-a", "snap-missing"),))
    with pytest.raises(InvestigationRelationError, match="unknown target"):
        analyze_sources([a.with_declaration(kind="update", target="snap-missing")])
    with pytest.raises(InvestigationRelationError, match="unknown anchor_snapshot_id"):
        analyze_sources([a, b], anchor_snapshot_id="snap-missing")
    with pytest.raises(InvestigationRelationError, match="sequence"):
        analyze_sources("snap-a")  # type: ignore[arg-type]
    with pytest.raises(InvestigationRelationError, match="SourceRelation"):
        analyze_sources([a], ("rel-ab",))  # type: ignore[arg-type]
    with pytest.raises(InvestigationRelationError, match="bundle must be"):
        analyze_bundle("not-a-bundle")  # type: ignore[arg-type]
    with pytest.raises(InvestigationRelationError, match="unresolved fixture"):
        SourceDescriptor.from_fixture(_relation_bundle().get("fix-rel-deleted"))

    analysis = analyze_sources([a, b])
    raw = analysis.to_dict()
    assert RelationAnalysis.from_dict(raw) == analysis
    with pytest.raises(InvestigationRelationError, match="unknown fields"):
        RelationAnalysis.from_dict({**raw, "extra": 1})
    with pytest.raises(InvestigationRelationError, match="non-negative integer"):
        RelationAnalysis.from_dict({**raw, "article_count": True})
    with pytest.raises(InvestigationRelationError, match="must equal len\\(groups\\)"):
        RelationAnalysis.from_dict({**raw, "unknown_group_count": 5})
    with pytest.raises(InvestigationRelationError, match="same_origin_copy_count"):
        RelationAnalysis.from_dict({**raw, "same_origin_copy_count": 99})
    with pytest.raises(InvestigationRelationError, match="list of objects"):
        RelationAnalysis.from_dict({**raw, "groups": None})
    with pytest.raises(InvestigationRelationError, match="size limit"):
        RelationAnalysis.from_canonical_bytes(b" " * (32 * 1024 * 1024 + 1))
    with pytest.raises(InvestigationRelationError, match="JSON"):
        RelationAnalysis.from_canonical_bytes(b"[1,2,3]")
    compact = json.dumps(raw, separators=(",", ":"))
    dup = compact.replace('"article_count":2', '"article_count":2,"article_count":2', 1)
    with pytest.raises(InvestigationRelationError, match="duplicate JSON key"):
        RelationAnalysis.from_canonical_bytes(dup.encode("utf-8"))
    nan_payload = compact.replace('"article_count":2', '"article_count":NaN', 1)
    with pytest.raises(InvestigationRelationError, match="non-finite"):
        RelationAnalysis.from_canonical_bytes(nan_payload.encode("utf-8"))


def test_auto_relation_id_collision_rejected() -> None:
    digest = hashlib.sha256(b"snap-b\0snap-a").hexdigest()[:24]
    a = _descriptor("snap-a", uri="https://example.invalid/story")
    b = _descriptor("snap-b", uri="https://example.invalid/story?utm_source=x")
    collision = _rel(f"auto-origin-{digest}", "snap-b", "snap-c")
    c = _descriptor("snap-c")
    with pytest.raises(InvestigationRelationError, match="relation_id collision"):
        analyze_sources([a, b, c], (collision,))


def test_ambiguous_quote_across_multiple_primaries_stays_unknown() -> None:
    shared = b"<html><body>Standard boilerplate activation clause shared by notices.</body></html>"
    p1 = _descriptor(
        "snap-p1", payload=shared, kind="primary", category="live_original", excerpt="clause"
    )
    p2 = _descriptor(
        "snap-p2",
        payload=shared + b" ",
        kind="primary",
        category="live_original",
        excerpt="clause",
    )
    quoter = _descriptor(
        "snap-q",
        kind="secondary",
        excerpt="Standard boilerplate activation clause shared by notices.",
    )
    analysis = analyze_sources([p1, p2, quoter])
    assert analysis.article_count == 3
    # p1 and p2 are independent primaries with no declared relation; quoter
    # matches both, so it must not be arbitrarily merged into either.
    assert analysis.independent_group_count == 1
    assert analysis.unknown_group_count == 2


def test_declared_same_entity_original_merges_without_independent_vote() -> None:
    a = _descriptor("snap-a", kind="primary")
    b = _descriptor("snap-b", kind="primary").with_declaration(
        kind="original", target="snap-a", independence="same_entity"
    )
    assert classify_relation(b, a).kind == "original"
    assert classify_relation(b, a).independence == "same_entity"
    analysis = analyze_sources([a, b])
    assert analysis.article_count == 2
    assert analysis.independent_group_count == 1
    assert analysis.same_origin_copy_count == 1


def test_snapshot_excerpt_substring_and_quote_scan_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary = _snapshot(
        "snap-primary",
        kind="primary",
        content=b"<html>full body</html>",
        excerpt="The committee approved the upgraded protocol specification on Tuesday.",
    )
    quoter = _snapshot(
        "snap-quoter",
        kind="secondary",
        content=b"<html>different body</html>",
        excerpt="approved the upgraded protocol specification",
    )
    assert classify_relation(quoter, primary).kind == "quote"
    assert analyze_sources([primary, quoter]).independent_group_count == 1

    # Payload-backed quote whose pair budget is exceeded fails closed (never
    # silently skipped).
    payload = b"<html>The committee approved the upgraded protocol specification on Tuesday.</html>"
    p_payload = _descriptor("snap-pp", payload=payload, kind="primary")
    q_payload = _descriptor(
        "snap-qp",
        payload=b"<html>approved the upgraded protocol specification</html>",
        kind="secondary",
        excerpt="approved the upgraded protocol specification",
    )
    assert analyze_sources([p_payload, q_payload]).independent_group_count == 1
    monkeypatch.setattr("trustforge.investigation_relations.MAX_QUOTE_SCAN_PAIRS", 0)
    with pytest.raises(InvestigationRelationError, match="MAX_QUOTE_SCAN_PAIRS=0"):
        analyze_sources([p_payload, q_payload])


# ---------------------------------------------------------------------------
# Review round 2 regressions (#1461): fail-closed scan, static Phase B,
# poison-pill contradictions, semantic anchors, full-report equivalence,
# symmetric disputes, N=2000 serialization
# ---------------------------------------------------------------------------


def test_quote_scan_limit_fails_closed_at_225_by_225() -> None:
    assert 225 * 225 > MAX_QUOTE_SCAN_PAIRS
    primaries = tuple(
        _descriptor(f"snap-prim-{i:03d}", payload=f"<p>primary {i}</p>".encode(), kind="primary")
        for i in range(225)
    )
    singletons = tuple(
        _descriptor(f"snap-solo-{i:03d}", kind="secondary", excerpt=QUOTE_TEXT)
        for i in range(225)
    )
    with pytest.raises(InvestigationRelationError, match="MAX_QUOTE_SCAN_PAIRS=50000"):
        analyze_sources((*primaries, *singletons))

    # Short excerpts (<20 chars) never enter the quote scan and stay cheap.
    short = tuple(replace(d, snapshot=replace(d.snapshot, excerpt="short")) for d in singletons)
    ok = analyze_sources((*primaries, *short))
    assert ok.article_count == 450
    assert ok.independent_group_count == 1


def test_quote_quota_counts_distinct_primary_roots_not_mirror_captures() -> None:
    # N1 case A: 1 live_original + 223 official mirrors share ONE Phase A
    # primary root; 225 secondary singletons must cost 225 x 1 = 225 pairs,
    # not 225 x 224 = 50,400.
    live_body = (FIXTURE_DIR / "relation_sources" / "live_original.html").read_bytes()
    live = _descriptor(
        "snap-live",
        payload=live_body,
        category="live_original",
        kind="primary",
        source_id="src-team",
        uri="https://team.fixture.invalid/notice",
        excerpt=QUOTE_TEXT,
    )
    mirrors = tuple(
        _descriptor(
            f"snap-mirror-{i:03d}",
            payload=live_body,
            category="official_mirror",
            kind="primary",
            source_id=f"src-mirror-{i:03d}",
            uri=f"https://mirror-{i:03d}.fixture.invalid/notice",
            canonical_url="https://team.fixture.invalid/notice",
            excerpt=QUOTE_TEXT,
        )
        for i in range(223)
    )
    singletons = tuple(
        _descriptor(
            f"snap-solo-{i:03d}",
            kind="secondary",
            excerpt="Unrelated community discussion about validator rewards next year.",
        )
        for i in range(225)
    )
    analysis = analyze_sources((live, *mirrors, *singletons))
    assert analysis.article_count == 449
    assert analysis.independent_group_count == 1
    assert analysis.origin_group_count == 226
    assert analysis.unknown_group_count == 225
    assert analysis.group_for_snapshot("snap-live").article_count == 224

    # The 225 distinct-root pairs really are scanned: quoting singletons merge.
    quoting = tuple(
        _descriptor(f"snap-quote-{i:03d}", kind="secondary", excerpt=QUOTE_TEXT)
        for i in range(225)
    )
    merged = analyze_sources((live, *mirrors, *quoting))
    assert merged.article_count == 449
    assert merged.origin_group_count == 1
    assert merged.independent_group_count == 1


def test_quote_quota_scopes_to_cited_claim_snapshots() -> None:
    # N1 case B: a 450-snapshot report whose unscoped analysis exceeds the
    # quota must still allow small cited claims (no cross-claim DoS), while
    # unscoped or genuinely oversized scoped analyses still fail closed.
    live_body = (FIXTURE_DIR / "relation_sources" / "live_original.html").read_bytes()
    live = _descriptor(
        "snap-live",
        payload=live_body,
        category="live_original",
        kind="primary",
        source_id="src-team",
        uri="https://team.fixture.invalid/notice",
        excerpt=QUOTE_TEXT,
    )
    outlet = _descriptor(
        "snap-outlet",
        payload=b"<html>Independent validator telemetry report body.</html>",
        excerpt="Independent validator telemetry report body.",
    )
    quoted = _descriptor(
        "snap-quoted",
        payload=f"<html>Outlet commentary: {QUOTE_TEXT}</html>".encode(),
        excerpt=QUOTE_TEXT,
    )
    other_primaries = tuple(
        _descriptor(f"snap-prim-{i:03d}", payload=f"<p>primary {i}</p>".encode(), kind="primary")
        for i in range(224)
    )
    other_singletons = tuple(
        _descriptor(f"snap-solo-{i:03d}", kind="secondary", excerpt=QUOTE_TEXT)
        for i in range(223)
    )
    all_desc = (live, outlet, quoted, *other_primaries, *other_singletons)
    assert len(all_desc) == 450
    rel = _rel("rel-outlet-live", "snap-outlet", "snap-live", independence="independent")
    snapshots = tuple(d.snapshot for d in all_desc)
    report = InvestigationReport(
        report_id="r-large",
        investigation_id="inv-i4",
        request=_request(),
        claims=(
            Claim(claim_id="c-small", investigation_id="inv-i4", text="small", status="unverified", evidence_ids=("ev-s",)),
            Claim(claim_id="c-quoted", investigation_id="inv-i4", text="quoted", status="unverified", evidence_ids=("ev-q",)),
            Claim(claim_id="c-big", investigation_id="inv-i4", text="big", status="unverified", evidence_ids=("ev-b",)),
        ),
        evidences=(
            Evidence(evidence_id="ev-s", claim_id="c-small", level="E1", snapshot_ids=("snap-live", "snap-outlet")),
            Evidence(evidence_id="ev-q", claim_id="c-quoted", level="E1", snapshot_ids=("snap-live", "snap-quoted")),
            Evidence(evidence_id="ev-b", claim_id="c-big", level="E1", snapshot_ids=tuple(s.snapshot_id for s in snapshots)),
        ),
        snapshots=snapshots,
        relations=(rel,),
        generated_at="2026-10-03T01:00:00Z",
    )
    small = analyze_report(report, claim_id="c-small", descriptors=all_desc)
    assert small.article_count == 2
    assert small.independent_group_count == 2

    quoted_scope = analyze_report(report, claim_id="c-quoted", descriptors=all_desc)
    assert quoted_scope.article_count == 2
    assert quoted_scope.independent_group_count == 1
    assert quoted_scope.same_origin_copy_count == 1

    with pytest.raises(InvestigationRelationError, match="MAX_QUOTE_SCAN_PAIRS"):
        analyze_report(report, descriptors=all_desc)
    with pytest.raises(InvestigationRelationError, match="MAX_QUOTE_SCAN_PAIRS"):
        analyze_report(report, claim_id="c-big", descriptors=all_desc)


def test_scoped_quote_scan_includes_uncited_text_carrier_in_active_root() -> None:
    # N2: uncited original O (with payload) shares a Phase A root with cited
    # RSS B (no payload/excerpt).  Cited verbatim repost R must still merge
    # into O/B's root under claim scope, matching unscoped analysis.
    body = (FIXTURE_DIR / "relation_sources" / "live_original.html").read_bytes()
    origin = _descriptor(
        "snap-origin", payload=body, kind="primary", category="live_original",
        source_id="src-team", uri="https://team.fixture.invalid/notice", excerpt=QUOTE_TEXT,
    )
    rss = SourceDescriptor.from_snapshot(
        _snapshot("snap-rss", kind="tertiary", content=b"<rss>metadata only</rss>")
    ).with_declaration(kind="syndicated_copy", target="snap-origin")
    repost = _descriptor("snap-repost", kind="secondary", excerpt=QUOTE_TEXT)
    ev_r = Evidence(
        evidence_id="ev-r", claim_id="c-rr", level="E1",
        snapshot_ids=("snap-rss", "snap-repost"),
    )
    report = InvestigationReport(
        report_id="r-n2", investigation_id="inv-i4", request=_request(),
        claims=(Claim(
            claim_id="c-rr", investigation_id="inv-i4", text="t",
            status="unverified", evidence_ids=("ev-r",),
        ),),
        evidences=(ev_r,), snapshots=(origin.snapshot, rss.snapshot, repost.snapshot),
        generated_at="2026-10-03T01:00:00Z",
    )
    scoped = analyze_report(report, claim_id="c-rr", descriptors=(origin, rss, repost))
    assert scoped.article_count == 2
    assert scoped.independent_group_count == 1
    assert scoped.same_origin_copy_count == 1
    assert scoped.groups[0].snapshot_ids == ("snap-repost", "snap-rss")
    unscoped = analyze_report(report, descriptors=(origin, rss, repost))
    assert unscoped.independent_group_count == 1
    assert unscoped.group_for_snapshot("snap-repost").snapshot_ids == (
        "snap-origin", "snap-repost", "snap-rss",
    )

    # Scoped relations feed I1 E2 gate: citing B and R cannot corroborate.
    fake_e2 = replace(ev_r, level="E2", independence="independent")
    fake_claim = Claim(
        claim_id="c-rr", investigation_id="inv-i4", text="t",
        status="corroborated", evidence_ids=("ev-r",),
    )
    with pytest.raises(InvestigationContractError, match="same source group"):
        InvestigationReport(
            report_id="r-n2-e2", investigation_id="inv-i4", request=_request(),
            claims=(fake_claim,), evidences=(fake_e2,),
            snapshots=(origin.snapshot, rss.snapshot, repost.snapshot),
            relations=scoped.effective_relations(), generated_at="2026-10-03T01:00:00Z",
        )

    # Variant R -> B corroborates(independent): fail closed once R joins O/B.
    fake_ind = _rel("rel-fake-rb", "snap-repost", "snap-rss", independence="independent")
    with pytest.raises(InvestigationRelationError, match="same-origin snapshots"):
        analyze_report(replace(report, relations=(fake_ind,)), claim_id="c-rr", descriptors=(origin, rss, repost))
    with pytest.raises(InvestigationRelationError, match="same-origin snapshots"):
        analyze_sources((origin, rss, repost), (fake_ind,))


def test_quote_comparison_hard_cap_and_mirror_short_circuit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # P2: mirrors in one root short-circuit on first hit; actual comparison
    # budget fails closed when exceeded even if distinct-root quota is tiny.
    assert MAX_QUOTE_COMPARISONS == 1_000_000
    body = b"<html>shared verbatim sentence for comparison cap testing</html>"
    excerpt = "shared verbatim sentence for comparison cap testing"
    origin = _descriptor("snap-origin", payload=body, kind="primary", excerpt=excerpt)
    mirrors = tuple(
        _descriptor(
            f"snap-m-{i:03d}", payload=body, kind="primary", category="official_mirror",
            canonical_url="https://snap-origin.fixture.invalid/story", excerpt=excerpt,
        )
        for i in range(20)
    )
    hitters = tuple(
        _descriptor(f"snap-h-{i:03d}", kind="secondary", excerpt=excerpt) for i in range(10)
    )
    monkeypatch.setattr("trustforge.investigation_relations.MAX_QUOTE_COMPARISONS", 10)
    assert analyze_sources((origin, *mirrors, *hitters)).origin_group_count == 1

    missers = tuple(
        _descriptor(
            f"snap-x-{i:03d}", kind="secondary",
            excerpt="completely unrelated excerpt text here",
        )
        for i in range(10)
    )
    with pytest.raises(InvestigationRelationError, match="MAX_QUOTE_COMPARISONS=10"):
        analyze_sources((origin, *mirrors, *missers))


def test_primary_snapshots_never_soft_merge_as_quotes() -> None:
    body_a = f"<html>Primary A states: {QUOTE_TEXT}</html>".encode()
    body_b = f"<html>Primary B states: {QUOTE_TEXT}</html>".encode()
    p1 = _descriptor("snap-p1", payload=body_a, kind="primary", excerpt=QUOTE_TEXT)
    p2 = _descriptor("snap-p2", payload=body_b, kind="primary", excerpt=QUOTE_TEXT)
    assert classify_relation(p2, p1).kind == "unknown"
    analysis = analyze_sources([p1, p2])
    assert analysis.article_count == 2
    assert analysis.independent_group_count == 1
    assert analysis.unknown_group_count == 1


def test_phase_b_uses_static_phase_a_snapshot_regardless_of_id_order() -> None:
    body1 = b"<p>Alpha unique sentence one two three four.</p><p>Shared boilerplate sentence five six seven.</p>"
    body2 = b"<p>Beta unique sentence eight nine ten.</p><p>Shared boilerplate sentence five six seven.</p>"
    for first_id, last_id in (("snap-a-first", "snap-z-last"), ("snap-z-last", "snap-a-first")):
        p1 = _descriptor("snap-p1", payload=body1, kind="primary")
        p2 = _descriptor("snap-p2", payload=body2, kind="primary")
        r_p1 = _descriptor(
            first_id,
            kind="secondary",
            excerpt="Alpha unique sentence one two three four.",
        )
        q_both = _descriptor(
            last_id,
            kind="secondary",
            excerpt="Shared boilerplate sentence five six seven.",
        )
        analysis = analyze_sources([p1, p2, q_both, r_p1])
        assert analysis.article_count == 4
        assert analysis.origin_group_count == 3
        assert analysis.unknown_group_count == 2
        assert analysis.group_for_snapshot("snap-p1").snapshot_ids == tuple(
            sorted(("snap-p1", first_id))
        )
        assert analysis.group_for_snapshot(last_id).article_count == 1


def test_same_origin_contradiction_poison_pill_rejected() -> None:
    bundle = replace(_relation_bundle(), relations=())
    poison = SourceRelation(
        relation_id="rel-poison",
        from_snapshot="snap-rel-official-mirror",
        to_snapshot="snap-rel-live-original",
        relation="contradicts",
    )
    with pytest.raises(InvestigationRelationError, match="contradiction between same-origin"):
        analyze_bundle(bundle, extra_relations=(poison,))

    a = _descriptor("snap-a", uri="https://example.invalid/s?utm_source=x")
    b = _descriptor("snap-b", uri="https://example.invalid/s")
    with pytest.raises(InvestigationRelationError, match="contradiction between same-origin"):
        analyze_sources([a, b], (replace(poison, from_snapshot="snap-a", to_snapshot="snap-b"),))

    mirror = SourceDescriptor.from_fixture(bundle.get("fix-rel-official-mirror"))
    live = SourceDescriptor.from_fixture(bundle.get("fix-rel-live-original"))
    critic_mirror = mirror.with_declaration(kind="contradiction", target="snap-rel-live-original")
    with pytest.raises(InvestigationRelationError, match="contradiction between same-origin"):
        analyze_sources([live, critic_mirror])


def test_declared_contradiction_never_soft_merges_as_quote() -> None:
    critic_text = "Anonymous traders claim the activation has been cancelled entirely."
    primary_body = f"<html>Official notice refuting rumor: {critic_text}</html>".encode()
    primary = _descriptor("snap-primary", payload=primary_body, kind="primary", excerpt=critic_text)
    critic = _descriptor(
        "snap-critic",
        payload=f"<html>{critic_text}</html>".encode(),
        kind="secondary",
        excerpt=critic_text,
    ).with_declaration(kind="contradiction", target="snap-primary")
    analysis = analyze_sources([primary, critic])
    assert analysis.article_count == 2
    assert analysis.independent_group_count == 1
    assert analysis.contradicting_group_count == 1
    assert analysis.group_for_snapshot("snap-critic").role == "contradicting"
    assert classify_relation(critic, primary).kind == "contradiction"


def test_semantic_query_keys_and_rfc3986_urls_in_grouping() -> None:
    ref_a = _descriptor("snap-ref-a", uri="https://docs.fixture.invalid/spec?ref=101")
    ref_b = _descriptor("snap-ref-b", uri="https://docs.fixture.invalid/spec?ref=202")
    mc_a = _descriptor("snap-mc-a", uri="https://docs.fixture.invalid/spec?ref=101&mc_cid=abc")
    mc_b = _descriptor("snap-mc-b", uri="https://docs.fixture.invalid/spec?ref=101&mc_version=2")
    rfc_a = _descriptor("snap-rfc-a", uri="https://example.invalid/a/../%7Euser?utm_source=x")
    rfc_b = _descriptor("snap-rfc-b", uri="https://example.invalid/~user")
    v6_a = _descriptor("snap-v6-a", uri="https://[2001:0db8:0:0:0:0:0:1]:443/doc")
    v6_b = _descriptor("snap-v6-b", uri="https://[2001:db8::1]/doc")

    analysis = analyze_sources([ref_a, ref_b, mc_a, mc_b, rfc_a, rfc_b, v6_a, v6_b])
    assert analysis.article_count == 8
    assert analysis.independent_group_count == 1
    assert analysis.origin_group_count == 5
    assert analysis.group_for_snapshot("snap-ref-a").snapshot_ids == ("snap-mc-a", "snap-ref-a")
    assert analysis.group_for_snapshot("snap-ref-b").article_count == 1
    assert analysis.group_for_snapshot("snap-mc-b").article_count == 1
    assert analysis.group_for_snapshot("snap-rfc-a").snapshot_ids == ("snap-rfc-a", "snap-rfc-b")
    assert analysis.group_for_snapshot("snap-v6-a").snapshot_ids == ("snap-v6-a", "snap-v6-b")


def test_update_bidirectional_classification_and_semantic_anchor() -> None:
    orig = _descriptor(
        "snap-z-original",
        payload=b"<p>v1 notice body</p>",
        category="live_original",
        kind="primary",
        source_id="src-team",
        uri="https://team.fixture.invalid/notice",
        excerpt="v1 notice body",
        captured_at="2026-10-01T09:00:00Z",
    )
    upd = _descriptor(
        "snap-a-update",
        payload=b"<p>v2 updated notice body</p>",
        category="live_original",
        kind="primary",
        source_id="src-team",
        uri="https://team.fixture.invalid/notice?utm_source=email",
        excerpt="v2 updated notice body",
        captured_at="2026-10-02T09:00:00Z",
    )
    assert classify_relation(upd, orig).kind == "update"
    reverse = classify_relation(orig, upd)
    assert (reverse.kind, reverse.independence) == ("original", "same_entity")
    analysis = analyze_sources([upd, orig])
    assert analysis.independent_group_count == 1
    assert analysis.groups[0].anchor_snapshot_id == "snap-z-original"


def test_classify_relation_fail_closed_and_symmetric_edges() -> None:
    a = _descriptor("snap-a", payload=b"<p>alpha body text</p>", kind="primary")
    b = _descriptor("snap-b", payload=b"<p>beta body text</p>", kind="secondary")
    corrob = _rel("rel-ab-ind", "snap-b", "snap-a", independence="independent")
    quote_decl = b.with_declaration(kind="quote", target="snap-a")
    with pytest.raises(InvestigationRelationError, match="conflicting explicit"):
        classify_relation(quote_decl, a, relations=(corrob,))

    ind_decl = b.with_declaration(kind="original", target="snap-a", independence="independent")
    same_edge = _rel("rel-ba-same", "snap-a", "snap-b", "same_source_group")
    with pytest.raises(InvestigationRelationError, match="conflicting explicit"):
        classify_relation(ind_decl, a, relations=(same_edge,))

    identical = _descriptor("snap-c", payload=b"<p>alpha body text</p>")
    with pytest.raises(InvestigationRelationError, match="same-origin"):
        classify_relation(
            identical.with_declaration(kind="original", target="snap-a", independence="independent"),
            a,
        )

    # Backward symmetric same_source_group edge is honored even with distinct URLs/hashes.
    cls = classify_relation(b, a, relations=(same_edge,))
    assert (cls.kind, cls.independence) == ("syndicated_copy", "same_entity")
    assert analyze_sources([a, b], (same_edge,)).independent_group_count == 1


def test_analyze_report_full_origin_equivalence_with_induced_independent_bfs() -> None:
    bundle = _subset_bundle(
        _relation_bundle(),
        {
            "fix-rel-live-original",
            "fix-rel-official-mirror",
            "fix-rel-quote",
            "fix-rel-independent-outlet",
        },
    )
    descriptors = [
        SourceDescriptor.from_fixture(f) for f in bundle.fixtures if f.snapshot is not None
    ]
    rel_q_a = _rel("rel-q-a", "snap-rel-quote", "snap-rel-live-original", "derives_from")
    rel_b_q = _rel(
        "rel-b-q", "snap-rel-independent-outlet", "snap-rel-quote", independence="independent"
    )
    ev_a = Evidence(evidence_id="ev-a", claim_id="c1", level="E3", snapshot_ids=("snap-rel-live-original",))
    ev_b = Evidence(evidence_id="ev-b", claim_id="c1", level="E1", snapshot_ids=("snap-rel-independent-outlet",))
    ev_q = Evidence(evidence_id="ev-q", claim_id="c2", level="E1", snapshot_ids=("snap-rel-live-original", "snap-rel-quote", "snap-rel-independent-outlet"))
    c1 = Claim(claim_id="c1", investigation_id="inv-i4", text="c1", status="unverified", evidence_ids=("ev-a", "ev-b"))
    c2 = Claim(claim_id="c2", investigation_id="inv-i4", text="c2", status="unverified", evidence_ids=("ev-q",))
    report = replace(
        bundle,
        relations=(rel_q_a, rel_b_q),
    ).to_report(
        report_id="r-equiv",
        investigation_id="inv-i4",
        request=_request(),
        claims=(c1, c2),
        evidences=(ev_a, ev_b, ev_q),
        generated_at="2026-10-03T01:00:00Z",
    )
    # Cited {A, B}: uncited bridge Q keeps {A, Q} equivalent, but independent
    # BFS is restricted to the induced subgraph over {A, B}.
    scoped = analyze_report(report, claim_id="c1", descriptors=descriptors)
    assert scoped.article_count == 2
    assert scoped.origin_group_count == 2
    assert scoped.same_origin_copy_count == 0
    assert scoped.independent_group_count == 1
    assert scoped.unknown_group_count == 1

    bridged = analyze_report(report, claim_id="c2", descriptors=descriptors)
    assert bridged.article_count == 3
    assert bridged.same_origin_copy_count == 1
    assert bridged.independent_group_count == 2

    # An uncited mirror M of A contradicting B propagates to A's origin group
    # through full-report equivalence (matching I1's forbidden_group_pairs).
    rel_m_b = _rel("rel-m-b", "snap-rel-official-mirror", "snap-rel-independent-outlet", "contradicts")
    report_m = replace(bundle, relations=(rel_q_a, rel_b_q, rel_m_b)).to_report(
        report_id="r-equiv-m",
        investigation_id="inv-i4",
        request=_request(),
        claims=(replace(c1, status="unresolved"),),
        evidences=(ev_a, ev_b),
        generated_at="2026-10-03T01:00:00Z",
    )
    scoped_m = analyze_report(report_m, claim_id="c1", descriptors=descriptors)
    assert scoped_m.independent_group_count == 1
    assert scoped_m.contradicting_group_count == 1


def test_relation_analysis_rejects_cross_group_duplicate_membership() -> None:
    g1 = SourceGroup("grp-1", "snap-a", ("snap-a",), (), (), "corroborating")
    g2 = SourceGroup("grp-2", "snap-b", ("snap-b", "snap-a"), (), (), "corroborating")
    with pytest.raises(InvestigationRelationError, match="multiple origin groups"):
        RelationAnalysis(
            article_count=2,
            independent_group_count=2,
            contradicting_group_count=0,
            unknown_group_count=0,
            same_origin_copy_count=0,
            groups=(g1, g2),
        )


def test_source_descriptor_with_payload_and_serialization_boundary() -> None:
    body = b"<html>verified capture body</html>"
    snap = _snapshot("snap-p", content=body, excerpt="verified capture")
    desc = SourceDescriptor.from_snapshot(snap)
    restored = SourceDescriptor.from_dict(desc.to_dict())
    assert restored.payload == b""
    attached = restored.with_payload(body)
    assert attached.payload == body
    with pytest.raises(InvestigationRelationError, match="sha256 mismatch"):
        restored.with_payload(b"tampered body")
    with pytest.raises(InvestigationRelationError, match="1..1048576 bytes"):
        restored.with_payload(b"")


def test_mutually_contradicting_corroborators_are_symmetric_dispute() -> None:
    for b_id, c_id in (("snap-a-outlet", "snap-z-outlet"), ("snap-z-outlet", "snap-a-outlet")):
        anchor = _descriptor("snap-anchor", kind="primary", category="live_original")
        b = _descriptor(b_id)
        c = _descriptor(c_id)
        rels = (
            _rel("rel-b-a", b_id, "snap-anchor", independence="independent"),
            _rel("rel-c-a", c_id, "snap-anchor", independence="independent"),
            _rel("rel-b-c", b_id, c_id, "contradicts"),
        )
        analysis = analyze_sources([anchor, b, c], rels)
        assert analysis.independent_group_count == 1
        assert analysis.contradicting_group_count == 2
        assert analysis.unknown_group_count == 0
        assert analysis.group_for_snapshot(b_id).role == "contradicting"
        assert analysis.group_for_snapshot(c_id).role == "contradicting"

    # Explicit adjudication via claim scoping: a claim citing only A and B
    # resolves to 2 corroborating groups.
    snaps = tuple(d.snapshot for d in (anchor, b, c))
    report = InvestigationReport(
        report_id="r-dispute",
        investigation_id="inv-i4",
        request=_request(),
        claims=(
            Claim(
                claim_id="c-ab", investigation_id="inv-i4", text="A and B agree",
                status="corroborated", evidence_ids=("ev-ab",),
            ),
        ),
        evidences=(
            Evidence(
                evidence_id="ev-ab", claim_id="c-ab", level="E2",
                snapshot_ids=("snap-anchor", b_id), independence="independent",
            ),
        ),
        snapshots=snaps,
        relations=rels,
        generated_at="2026-10-03T01:00:00Z",
    )
    adjudicated = analyze_report(report, claim_id="c-ab")
    assert adjudicated.article_count == 2
    assert adjudicated.independent_group_count == 2


# ---------------------------------------------------------------------------
# Linear scaling + offline boundary
# ---------------------------------------------------------------------------


def test_url_grouping_is_linear_for_2000_tracked_url_variants() -> None:
    n = 2_000
    sources = tuple(
        _descriptor(
            f"snap-bulk-{i:04d}",
            source_id=f"src-bulk-{i:04d}",
            uri=f"https://Example.Invalid:443/story/aurora?utm_source=feed-{i}&id=1#{i}",
        )
        for i in range(n)
    )
    start = time.perf_counter()
    analysis = analyze_sources(sources)
    elapsed = time.perf_counter() - start
    print(f"\nN={n} tracked-URL variants grouped in {elapsed * 1000:.2f} ms")
    assert analysis.article_count == n
    assert analysis.independent_group_count == 1
    assert analysis.origin_group_count == 1
    assert len(analysis.effective_relations()) == n - 1
    assert elapsed < 0.5, f"canonical URL grouping took {elapsed:.3f}s (expected < 0.5s)"

    # N=2000 self-produced analysis must round-trip through canonical bytes.
    payload = analysis.to_canonical_bytes()
    assert RelationAnalysis.from_canonical_bytes(payload) == analysis


def test_module_imports_no_network_stack() -> None:
    text = MODULE_PATH.read_text(encoding="utf-8")
    for banned in ("socket", "urllib", "requests", "httpx", "aiohttp", "http.client", "ssl"):
        assert f"import {banned}" not in text and f"from {banned}" not in text


def test_analyze_bundle_stays_offline_in_fresh_interpreter() -> None:
    repo_root = pathlib.Path(__file__).parent.parent
    code = (
        "import sys\n"
        "class _Blocker:\n"
        "    BANNED = {'socket', 'urllib', 'requests', 'httpx', 'urllib3', 'aiohttp', 'ssl'}\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        if fullname.split('.')[0] in self.BANNED:\n"
        "            raise ImportError('network import blocked: ' + fullname)\n"
        "        return None\n"
        "sys.meta_path.insert(0, _Blocker()); "
        "from trustforge.investigation_fixtures import load_fixture_bundle; "
        "from trustforge.investigation_relations import analyze_bundle; "
        f"b = load_fixture_bundle({str(RELATION_BUNDLE_PATH)!r}); "
        "a = analyze_bundle(b); "
        "assert 'socket' not in sys.modules and 'urllib' not in sys.modules; "
        "print(f'{a.article_count}:{a.independent_group_count}')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=str(repo_root),
        env={"PYTHONPATH": str(repo_root / "src"), "PATH": "/usr/bin:/bin"},
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "8:2" in result.stdout
