"""Investigation Mode I3 source recovery ladder tests (#1460, offline-only).

Acceptance criteria covered:
- fixed ladder order live -> official_mirror -> index_cache -> archive ->
  secondary_quote -> inference -> unresolved wired into the I1 contract;
- six I2 fixture categories plus inference/unresolved/E4 paths produce the
  correct evidence level and claim status;
- E2/E3/E4 never mark mirrors, archives, snippets, quotes, reproductions, or
  inference as the live original source;
- missing sources output ``unresolved`` and never a settled conclusion;
- every rung records retrieval method, availability, snapshot reference, and
  structured failure reasons without swallowing provider or contract errors;
- core orchestration is pure, offline, and deterministic across processes.
"""

from __future__ import annotations

import builtins
import json
import pathlib
import socket
import subprocess
import sys
import urllib.request
from dataclasses import replace
from typing import Any, Sequence

import pytest

from trustforge import investigation_recovery as recovery_mod
from trustforge import investigation_recovery_models as models_mod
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
    RECOVERY_LADDER_ORDER,
    FixtureBundle,
    InvestigationFixtureError,
    SourceFixture,
    load_fixture_bundle,
    parse_fixture_bundle,
    sha256_digest,
)
from trustforge.investigation_recovery import (
    RECOVERY_RUNGS,
    RECOVERY_SCHEMA,
    REPRODUCTION_RUNG,
    RETRIEVAL_RUNGS,
    RUNG_CATEGORIES,
    ClaimRecoveryResult,
    FixtureRecoveryProvider,
    InferenceInput,
    InvestigationRecoveryError,
    ProviderRetrieval,
    RecoveryAttempt,
    RecoveryBatchResult,
    RecoveryFailure,
    ReproductionInput,
    recover_claim,
    recover_request,
    recover_with_providers,
)

FIXTURE_DIR = pathlib.Path(__file__).parent / "fixtures" / "investigation"
GOLDEN_I2 = FIXTURE_DIR / "source_fixtures_v1.json"
GOLDEN_I3 = FIXTURE_DIR / "recovery_fixtures_v1.json"
MODULE_PATH = (
    pathlib.Path(__file__).parent.parent / "src" / "trustforge" / "investigation_recovery.py"
)

LIVE_URL = "https://aurora.fixture.invalid/announcements/2026-09-25-upgrade"
LEGACY_URL = "https://aurora.fixture.invalid/announcements/2026-08-01-legacy-notice"
DRAFT_URL = "https://aurora.fixture.invalid/announcements/2026-09-10-draft"
DRAFT_B_URL = "https://critique.fixture.invalid/articles/aurora-draft-nov"
AUDIT_URL = "https://validators.fixture.invalid/reports/aurora-independent-audit"
CONTRA_URL = "https://critique.fixture.invalid/aurora-delay"
STATUS_URL = "https://status.aurora-fixture.invalid/incidents/2026-09-20"
ARTIFACT_DIGEST = "sha256:" + "34" * 32


# ---------------------------------------------------------------------------
# Offline guard: any real socket / DNS / urllib call fails immediately
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("network access is forbidden in investigation recovery tests")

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


def test_module_imports_no_network_or_filesystem_stack() -> None:
    text = MODULE_PATH.read_text(encoding="utf-8")
    for banned in (
        "socket",
        "urllib",
        "requests",
        "httpx",
        "aiohttp",
        "http.client",
        "ssl",
        "pathlib",
    ):
        assert f"import {banned}" not in text and f"from {banned}" not in text


def test_recovery_stays_offline_in_fresh_interpreter() -> None:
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
        "from trustforge.investigation_contract import Claim, InvestigationRequest; "
        "from trustforge.investigation_fixtures import load_fixture_bundle; "
        "from trustforge.investigation_recovery import recover_claim, FixtureRecoveryProvider, recover_with_providers; "
        f"b = load_fixture_bundle({str(GOLDEN_I3)!r}); "
        "req = InvestigationRequest(request_id='req-sub', subject='s', question='q?', created_at='2026-09-26T01:00:00Z'); "
        "c = Claim(claim_id='c-sub', investigation_id='inv-sub', text='legacy maintenance'); "
        f"r = recover_claim(c, request=req, bundle=b, target_urls=({LEGACY_URL!r},)); "
        "assert r.claim.status == 'verified' and r.evidence_level == 'E3' and not r.is_original_source; "
        f"r2 = recover_with_providers(req, c, providers=[FixtureRecoveryProvider(rung='official_mirror', fixtures=b.by_category('official_mirror')), FixtureRecoveryProvider(rung='unresolved', fixtures=b.by_category('unresolved_source'))], target_urls=({LEGACY_URL!r},)); "
        "assert r2.claim.status == 'verified'; "
        "assert 'socket' not in sys.modules and 'urllib' not in sys.modules; "
        "print('DIGEST=' + __import__('hashlib').sha256(r.to_canonical_bytes()).hexdigest())"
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
    sub_req = InvestigationRequest(
        request_id="req-sub", subject="s", question="q?", created_at="2026-09-26T01:00:00Z"
    )
    sub_claim = Claim(claim_id="c-sub", investigation_id="inv-sub", text="legacy maintenance")
    expected = recover_claim(
        sub_claim, request=sub_req, bundle=_i3(), target_urls=(LEGACY_URL,)
    ).to_canonical_bytes()
    assert f"DIGEST={sha256_digest(expected).split(':', 1)[1]}" in result.stdout


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _i2() -> FixtureBundle:
    return load_fixture_bundle(GOLDEN_I2, require_full_coverage=True)


def _i3() -> FixtureBundle:
    return load_fixture_bundle(GOLDEN_I3)


def _request(request_id: str = "req-i3-test") -> InvestigationRequest:
    return InvestigationRequest(
        request_id=request_id,
        subject="Aurora Protocol upgrade investigation",
        question="What is the verified source status of the claim?",
        created_at="2026-09-26T02:00:00Z",
    )


def _claim(claim_id: str = "c-i3", text: str = "Aurora upgrade activates 2026-10-15") -> Claim:
    return Claim(claim_id=claim_id, investigation_id="inv-i3", text=text)


def _recover(
    bundle: FixtureBundle,
    *target_urls: str,
    claim: Claim | None = None,
    inference: InferenceInput | None = None,
    reproductions: Sequence[ReproductionInput] = (),
) -> ClaimRecoveryResult:
    return recover_claim(
        claim or _claim(),
        request=_request(),
        bundle=bundle,
        target_urls=target_urls,
        inference=inference,
        reproductions=reproductions,
    )


def _without(bundle: FixtureBundle, *fixture_ids: str) -> FixtureBundle:
    """Drop fixtures + dangling explicit relations (auto-origin edges remain)."""
    dropped_sids = {
        f.snapshot.snapshot_id
        for f in bundle.fixtures
        if f.fixture_id in fixture_ids and f.snapshot is not None
    }
    return replace(
        bundle,
        fixtures=tuple(f for f in bundle.fixtures if f.fixture_id not in fixture_ids),
        relations=tuple(
            r
            for r in bundle.relations
            if r.from_snapshot not in dropped_sids and r.to_snapshot not in dropped_sids
        ),
    )


def _attempts_for(result: ClaimRecoveryResult, rung: str) -> tuple[RecoveryAttempt, ...]:
    return tuple(a for a in result.attempts if a.rung == rung)


def _single_attempt(result: ClaimRecoveryResult, rung: str) -> RecoveryAttempt:
    attempts = _attempts_for(result, rung)
    assert len(attempts) == 1, f"expected 1 attempt for {rung}, got {attempts}"
    return attempts[0]


# ---------------------------------------------------------------------------
# Ladder order, golden fixtures, and cross-process determinism
# ---------------------------------------------------------------------------


def test_ladder_order_matches_issue_and_preserves_i2_category_order() -> None:
    assert RECOVERY_RUNGS == (
        "live",
        "official_mirror",
        "index_cache",
        "archive",
        "secondary_quote",
        "inference",
        "unresolved",
    )
    fixture_rungs = tuple(r for r in RECOVERY_RUNGS if r in RUNG_CATEGORIES)
    assert tuple(RUNG_CATEGORIES[r] for r in fixture_rungs) == RECOVERY_LADDER_ORDER


def test_recovery_bundle_round_trips_byte_identical() -> None:
    raw = GOLDEN_I3.read_bytes().strip()
    parsed = parse_fixture_bundle(raw)
    assert parsed.to_canonical_bytes() == raw
    loaded = _i3()
    assert loaded.to_canonical_bytes() == raw
    assert FixtureBundle.from_dict(loaded.to_dict()).to_canonical_bytes() == raw


@pytest.mark.parametrize("seed", ["0", "1", "424242"])
def test_canonical_result_stable_across_hash_seeds_and_fixture_order(seed: str) -> None:
    bundle = _i3()
    reversed_bundle = replace(bundle, fixtures=tuple(reversed(bundle.fixtures)))
    expected = _recover(bundle, LEGACY_URL).to_canonical_bytes()
    assert _recover(reversed_bundle, LEGACY_URL).to_canonical_bytes() == expected

    repo_root = pathlib.Path(__file__).parent.parent
    code = (
        "from trustforge.investigation_contract import Claim, InvestigationRequest; "
        "from trustforge.investigation_fixtures import load_fixture_bundle, sha256_digest; "
        "from trustforge.investigation_recovery import recover_claim; "
        f"b = load_fixture_bundle({str(GOLDEN_I3)!r}); "
        "req = InvestigationRequest(request_id='req-i3-test', subject='Aurora Protocol upgrade investigation', "
        "question='What is the verified source status of the claim?', created_at='2026-09-26T02:00:00Z'); "
        "c = Claim(claim_id='c-i3', investigation_id='inv-i3', text='Aurora upgrade activates 2026-10-15'); "
        f"r = recover_claim(c, request=req, bundle=b, target_urls=({LEGACY_URL!r},)); "
        "print(sha256_digest(r.to_canonical_bytes()))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=str(repo_root),
        env={"PYTHONPATH": str(repo_root / "src"), "PATH": "/usr/bin:/bin", "PYTHONHASHSEED": seed},
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == sha256_digest(expected)


def test_repeated_recovery_is_byte_identical() -> None:
    bundle = _i3()
    first = _recover(bundle, DRAFT_URL)
    for _ in range(5):
        again = _recover(bundle, DRAFT_URL)
        assert again == first
        assert again.to_canonical_bytes() == first.to_canonical_bytes()


# ---------------------------------------------------------------------------
# Acceptance: six fixture categories + inference/unresolved/E4 -> E0-E4
# ---------------------------------------------------------------------------


def test_live_original_recovers_e3_verified_as_original_source() -> None:
    result = _recover(_i2(), LIVE_URL)
    assert result.claim.status == "verified"
    assert result.evidence_level == "E3"
    assert result.settled_rung == "live"
    assert result.is_original_source is True
    assert result.is_settled is True
    assert [s.snapshot_id for s in result.snapshots] == ["snap-live-original"]
    assert [(e.level, e.snapshot_ids) for e in result.evidences] == [
        ("E3", ("snap-live-original",))
    ]
    assert _single_attempt(result, "live").is_original_source is True
    for rung in RECOVERY_RUNGS[1:]:
        assert _single_attempt(result, rung).outcome == "skipped"
    assert result.failures == ()


def test_410_original_recovers_official_mirror_e3_not_original_source() -> None:
    result = _recover(_i3(), LEGACY_URL)
    assert result.claim.status == "verified"
    assert result.evidence_level == "E3"
    assert result.settled_rung == "official_mirror"
    assert result.is_original_source is False

    live_attempt = _single_attempt(result, "live")
    assert live_attempt.outcome == "failed"
    assert live_attempt.retrieval_method == "live_http"
    assert live_attempt.availability == "deleted"
    assert live_attempt.http_status == 410
    assert live_attempt.failure_reason == "http_410_gone"
    assert live_attempt.fixture_id == "fix-rec-legacy-gone"

    mirror_attempt = _single_attempt(result, "official_mirror")
    assert mirror_attempt.outcome == "selected"
    assert mirror_attempt.snapshot_id == "snap-rec-legacy-mirror"
    assert mirror_attempt.is_original_source is False
    assert [s.snapshot_id for s in result.snapshots] == ["snap-rec-legacy-mirror"]


def test_410_original_recovers_primary_archive_e3_not_original_source() -> None:
    bundle = _without(_i3(), "fix-rec-legacy-mirror")
    result = _recover(bundle, LEGACY_URL)
    assert result.claim.status == "verified"
    assert result.evidence_level == "E3"
    assert result.settled_rung == "archive"
    assert result.is_original_source is False
    archive_attempt = _single_attempt(result, "archive")
    assert archive_attempt.outcome == "selected"
    assert archive_attempt.retrieval_method == "web_archive"
    assert archive_attempt.snapshot_id == "snap-rec-legacy-archive"
    assert archive_attempt.is_original_source is False
    assert _single_attempt(result, "secondary_quote").outcome == "skipped"


def test_index_metadata_continues_to_archive_and_combines_timeline() -> None:
    bundle = _without(_i3(), "fix-rec-legacy-mirror")
    # Add an index fixture anchored on LEGACY_URL to prove index E1 does not
    # short-circuit primary archive recovery.
    i2 = _i2()
    rss = replace(
        i2.get("fix-index-rss"),
        fixture_id="fix-rec-legacy-rss",
        canonical_url=LEGACY_URL,
        snapshot=replace(i2.get("fix-index-rss").snapshot, snapshot_id="snap-rec-legacy-rss"),
    )
    with_index = replace(bundle, fixtures=bundle.fixtures + (rss,))
    index_only = _recover(_without(with_index, "fix-rec-legacy-archive"), LEGACY_URL)
    assert index_only.claim.status == "unverified"
    assert index_only.evidence_level == "E1"
    assert index_only.settled_rung == "index_cache"
    assert _single_attempt(index_only, "index_cache").outcome == "partial"

    recovered = _recover(with_index, LEGACY_URL)
    assert recovered.claim.status == "verified"
    assert recovered.evidence_level == "E3"
    assert recovered.settled_rung == "archive"
    assert recovered.is_original_source is False
    assert [(e.level, e.snapshot_ids) for e in recovered.evidences] == [
        ("E1", ("snap-rec-legacy-rss",)),
        ("E3", ("snap-rec-legacy-archive",)),
    ]


def test_index_only_bundle_is_e1_unverified_with_both_methods_recorded() -> None:
    bundle = replace(_i2(), fixtures=_i2().by_category("index_metadata"), relations=())
    result = _recover(bundle)
    assert result.claim.status == "unverified"
    assert result.evidence_level == "E1"
    assert result.settled_rung == "index_cache"
    assert result.is_original_source is False
    methods = {a.retrieval_method for a in _attempts_for(result, "index_cache")}
    assert methods == {"rss_feed", "search_index"}
    assert all(a.outcome == "partial" for a in _attempts_for(result, "index_cache"))
    assert all(s.kind == "tertiary" for s in result.snapshots)


def test_toolbar_archive_is_secondary_e1_and_same_origin_quote_cannot_e2() -> None:
    # Drop the independent audit so LIVE_URL only has a toolbar-injected
    # (secondary) archive plus a quotation declaring LIVE_URL as canonical.
    result = _recover(_without(_i3(), "fix-rec-independent-audit"), LIVE_URL)
    assert result.claim.status == "unverified"
    assert result.evidence_level == "E1"
    assert result.is_original_source is False
    archive_attempt = _single_attempt(result, "archive")
    assert archive_attempt.outcome == "partial"
    assert archive_attempt.evidence_level == "E1"
    assert archive_attempt.is_original_source is False
    assert len(_attempts_for(result, "secondary_quote")) == 1
    assert _single_attempt(result, "secondary_quote").outcome == "partial"


def test_independent_secondary_quotes_form_e2_corroborated_not_original() -> None:
    bundle = _i3()
    result = _recover(bundle, LIVE_URL, AUDIT_URL)
    assert result.claim.status == "corroborated"
    assert result.evidence_level == "E2"
    assert result.settled_rung == "secondary_quote"
    assert result.is_original_source is False
    e2 = [e for e in result.evidences if e.level == "E2"]
    assert len(e2) == 1
    assert e2[0].independence == "independent"
    assert set(e2[0].snapshot_ids) == {"snap-rec-toolbar-quote", "snap-rec-independent-audit"}
    report = result.to_report(report_id="r-e2-quotes")
    assert report.claims[0].status == "corroborated"


def test_single_secondary_quote_is_e1_unverified() -> None:
    bundle = replace(_i2(), fixtures=( _i2().get("fix-secondary-quote"),), relations=())
    result = _recover(bundle)
    assert result.claim.status == "unverified"
    assert result.evidence_level == "E1"
    assert result.settled_rung == "secondary_quote"
    assert result.is_original_source is False


def test_unresolved_deleted_and_timeout_fixtures_output_unresolved_e0() -> None:
    deleted = _recover(_i3(), DRAFT_URL, DRAFT_B_URL)
    # DRAFT_URL has index + contradictory quotes, so test the pure deleted
    # record in isolation as well.
    deleted_only = replace(_i3(), fixtures=(_i3().get("fix-rec-legacy-gone"),), relations=())
    gone = _recover(deleted_only)
    assert gone.claim.status == "unresolved"
    assert gone.evidence_level == "E0"
    assert gone.settled_rung == "unresolved"
    assert gone.is_original_source is False
    terminal = _single_attempt(gone, "unresolved")
    assert terminal.availability == "deleted"
    assert terminal.http_status == 410
    assert terminal.failure_reason == "http_410_gone"
    assert terminal.snapshot_id == ""
    assert gone.failures[-1].failure_reason == "http_410_gone"

    timeout_bundle = replace(_i3(), fixtures=(_i3().get("fix-rec-status-timeout"),), relations=())
    timeout = _recover(timeout_bundle, STATUS_URL)
    assert timeout.claim.status == "unresolved"
    assert timeout.evidence_level == "E0"
    terminal_t = _single_attempt(timeout, "unresolved")
    assert terminal_t.availability == "unresolved"
    assert terminal_t.http_status is None
    assert terminal_t.failure_reason == "retrieval_timeout"
    assert deleted.claim.status == "unresolved"  # contradictory draft quotes below


def test_empty_candidate_pool_outputs_unresolved_without_evidence() -> None:
    empty = replace(_i3(), fixtures=(), relations=())
    result = _recover(empty, LIVE_URL)
    assert result.claim.status == "unresolved"
    assert result.evidences == ()
    assert result.claim.evidence_ids == ()
    assert result.evidence_level == ""
    assert result.settled_rung == "unresolved"
    assert _single_attempt(result, "unresolved").failure_reason == "no_source_found"
    assert result.failures[-1].failure_reason == "no_source_found"
    report = result.to_report(report_id="r-empty-unresolved")
    assert report.claims[0].status == "unresolved"
    assert report.unresolved_claim_ids() == ("c-i3",)
    with pytest.raises(InvestigationContractError):
        replace(result.claim, status="verified").to_dict()


def test_inference_path_outputs_e0_unverified_and_never_settles() -> None:
    empty = replace(_i3(), fixtures=(_i3().get("fix-rec-status-timeout"),), relations=())
    inference = InferenceInput(rationale="Derived from protocol v2.3 schedule plus 30-day cadence")
    result = _recover(empty, STATUS_URL, inference=inference)
    assert result.claim.status == "unverified"
    assert result.evidence_level == "E0"
    assert result.settled_rung == "inference"
    assert result.is_original_source is False
    assert len(result.evidences) == 1
    ev = result.evidences[0]
    assert ev.level == "E0" and ev.snapshot_ids == ()
    assert "30-day cadence" in ev.note
    assert _single_attempt(result, "inference").outcome == "selected"
    assert _single_attempt(result, "unresolved").outcome == "skipped"
    # Timeout failure is still traceable on the live rung.
    assert _single_attempt(result, "live").failure_reason == "retrieval_timeout"
    assert result.to_report(report_id="r-inference").claims[0].status == "unverified"


def test_e4_reproduction_verifies_without_marking_original_source() -> None:
    bundle = replace(_i2(), fixtures=(_i2().get("fix-index-rss"),), relations=())
    rep = ReproductionInput(
        reproduced_from=ARTIFACT_DIGEST,
        snapshot_ids=("snap-index-rss",),
        note="recomputed activation timestamp from raw chain config and verified RSS entry",
    )
    result = _recover(bundle, reproductions=(rep,))
    assert result.claim.status == "verified"
    assert result.evidence_level == "E4"
    assert result.settled_rung == REPRODUCTION_RUNG
    assert result.is_original_source is False
    assert result.artifact_digests == (ARTIFACT_DIGEST,)
    e4 = [e for e in result.evidences if e.level == "E4"]
    assert len(e4) == 1 and e4[0].reproduced_from == ARTIFACT_DIGEST
    report = result.to_report(report_id="r-e4")
    assert report.claims[0].status == "verified"
    assert report.artifact_digests == (ARTIFACT_DIGEST,)


def test_e4_reproduction_complements_live_original_without_losing_provenance() -> None:
    rep = ReproductionInput(
        reproduced_from=ARTIFACT_DIGEST,
        snapshot_ids=("snap-live-original",),
        note="independently recomputed block 8,400,000 activation timestamp",
    )
    result = _recover(_i2(), LIVE_URL, reproductions=(rep,))
    assert result.claim.status == "verified"
    assert result.evidence_level == "E4"
    assert result.settled_rung == "live"
    assert result.is_original_source is True


# ---------------------------------------------------------------------------
# Anti-inflation, unverified payloads, and contradiction handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fixture_id",
    [
        "fix-official-mirror",
        "fix-archive-snapshot",
        "fix-index-rss",
        "fix-index-search",
        "fix-secondary-quote",
        "fix-secondary-corroboration",
    ],
)
def test_no_non_live_fixture_can_ever_mark_original_source(fixture_id: str) -> None:
    bundle = _i2()
    target = bundle.get(fixture_id)
    others = tuple(
        f for f in bundle.fixtures if f.fixture_id == fixture_id or f.category == "unresolved_source"
    )
    # Keep only the target fixture (plus an unresolved anchor if mirror/primary archive).
    if target.category in {"official_mirror", "archive_snapshot"}:
        anchor = replace(bundle.get("fix-unresolved-deleted"), requested_url=LIVE_URL)
        others = (target, anchor)
    else:
        others = (target,)
    sub = replace(bundle, fixtures=others, relations=())
    result = _recover(sub)
    assert result.is_original_source is False
    assert all(not a.is_original_source for a in result.attempts)


def test_same_origin_reposts_cannot_form_e2() -> None:
    i2 = _i2()
    q1 = i2.get("fix-secondary-quote")
    q2 = replace(
        i2.get("fix-secondary-corroboration"),
        canonical_url=q1.requested_url,
    )
    bundle = replace(i2, fixtures=(q1, q2), relations=())
    result = _recover(bundle)
    assert result.claim.status == "unverified"
    assert result.evidence_level == "E1"
    assert all(e.level == "E1" for e in result.evidences)


def test_contradictory_quotes_force_unresolved() -> None:
    result = _recover(_i3(), DRAFT_URL, DRAFT_B_URL)
    assert result.claim.status == "unresolved"
    assert result.settled_rung == "unresolved"
    assert result.is_original_source is False
    assert _single_attempt(result, "live").failure_reason == "http_404_not_found"
    quote_attempts = _attempts_for(result, "secondary_quote")
    assert len(quote_attempts) == 2
    assert all(a.outcome == "partial" for a in quote_attempts)
    assert any("contradicts recovered source group" in a.detail for a in quote_attempts)
    assert {s.snapshot_id for s in result.snapshots} >= {
        "snap-rec-draft-quote-a",
        "snap-rec-draft-quote-b",
    }
    # I1 report accepts contradictory evidence only under unresolved status.
    assert result.to_report(report_id="r-contra").claims[0].status == "unresolved"


def _contra_quote(
    fixture_id: str = "fix-contra-live",
    snapshot_id: str = "snap-contra-live",
    relation_id: str = "rel-contra-live",
) -> tuple[SourceFixture, SourceRelation]:
    payload = b"<p>Activation delayed to November.</p>"
    digest = sha256_digest(payload)
    fixture = SourceFixture(
        fixture_id=fixture_id, category="secondary_quotation", retrieval_method="secondary_quote",
        availability="available", evidence_level="E1", requested_url=CONTRA_URL,
        retrieved_at="2026-09-26T00:40:00Z", http_status=200, content_type="text/html",
        content_file=f"sources/{fixture_id}.html", content_sha256=digest,
        snapshot=SourceSnapshot(
            snapshot_id=snapshot_id, source_id=f"src-{fixture_id}", uri=CONTRA_URL,
            captured_at="2026-09-26T00:40:00Z", content_hash=digest,
            kind="secondary", excerpt="Activation delayed to November.",
        ),
    ).with_payload(payload)
    rel = SourceRelation(
        relation_id=relation_id, from_snapshot=snapshot_id, to_snapshot="snap-live-original",
        relation="contradicts", independence="independent",
    )
    return fixture, rel


def test_contradiction_against_live_original_is_not_skipped() -> None:
    i2 = _i2()
    contra, rel = _contra_quote()
    bundle = replace(i2, fixtures=i2.fixtures + (contra,), relations=i2.relations + (rel,))
    result = _recover(bundle, LIVE_URL, CONTRA_URL)
    assert result.claim.status == "unresolved"
    assert result.settled_rung == "unresolved"
    assert result.is_original_source is True  # live original WAS recovered, but contested
    quote_attempts = _attempts_for(result, "secondary_quote")
    assert len(quote_attempts) == 1  # not skipped despite live E3
    assert result.to_report(report_id="r-contra-live").claims[0].status == "unresolved"


def test_unverified_payloads_never_mint_sourced_evidence() -> None:
    parsed = parse_fixture_bundle(GOLDEN_I2.read_bytes())
    assert not parsed.get("fix-live-original").has_verified_payload
    result = recover_claim(_claim(), request=_request(), bundle=parsed, target_urls=(LIVE_URL,))
    assert result.claim.status == "unresolved"
    assert result.evidence_level == ""
    assert all(e.level == "E0" for e in result.evidences)
    live_attempt = _single_attempt(result, "live")
    assert live_attempt.outcome == "failed"
    assert live_attempt.failure_reason == "payload_unverified"
    assert live_attempt.snapshot_id == "snap-live-original"
    assert "payload_unverified" in {f.failure_reason for f in result.failures}


# ---------------------------------------------------------------------------
# Structured attempt/failure trace and provider boundary
# ---------------------------------------------------------------------------


def test_attempts_record_method_availability_snapshot_and_failures() -> None:
    result = _recover(_i3(), LEGACY_URL)
    assert [a.rung for a in result.attempts] == [
        "live",
        "official_mirror",
        "index_cache",
        "archive",
        "secondary_quote",
        "inference",
        "unresolved",
    ]
    for attempt in result.attempts:
        assert attempt.retrieval_method
        assert attempt.availability
        if attempt.outcome in {"failed", "error"}:
            assert attempt.failure_reason
            assert attempt.failures
            assert attempt.evidence_id == ""
    payload = result.to_dict()
    assert payload["attempts"][0]["failure_reason"] == "http_410_gone"
    assert payload["attempts"][1]["snapshot_id"] == "snap-rec-legacy-mirror"


class _StaticProvider:
    def __init__(self, rung: str, fixtures: Any = (), name: str = "") -> None:
        self.rung = rung
        self._fixtures = fixtures if isinstance(fixtures, ProviderRetrieval) else tuple(fixtures)
        self.calls = 0
        if name:
            self.name = name

    def retrieve(self, request: InvestigationRequest, claim: Claim) -> Sequence[SourceFixture]:
        self.calls += 1
        return self._fixtures


class _RaisingProvider:
    def __init__(self, rung: str, exc: Exception, name: str = "flaky-provider") -> None:
        self.rung = rung
        self._exc = exc
        self.name = name
        self.calls = 0

    def retrieve(self, request: InvestigationRequest, claim: Claim) -> Sequence[SourceFixture]:
        self.calls += 1
        raise self._exc


def test_fixture_recovery_provider_filters_by_target_and_rung() -> None:
    bundle = _i3()
    provider = FixtureRecoveryProvider(
        rung="official_mirror",
        fixtures=bundle.by_category("official_mirror"),
        target_urls=(LEGACY_URL,),
    )
    assert [f.fixture_id for f in provider.retrieve(_request(), _claim())] == [
        "fix-rec-legacy-mirror"
    ]
    empty_provider = FixtureRecoveryProvider(
        rung="official_mirror",
        fixtures=bundle.by_category("official_mirror"),
        target_urls=(STATUS_URL,),
    )
    assert empty_provider.retrieve(_request(), _claim()) == ()
    with pytest.raises(InvestigationRecoveryError, match="cannot serve category"):
        FixtureRecoveryProvider(rung="live", fixtures=bundle.by_category("official_mirror"))


def test_recover_with_providers_queries_all_then_adjudicates() -> None:
    i2 = _i2()
    live = _StaticProvider("live", (i2.get("fix-live-original"),))
    mirror = _StaticProvider("official_mirror", (i2.get("fix-official-mirror"),))
    archive = _StaticProvider("archive", (i2.get("fix-archive-snapshot"),))
    quote = _StaticProvider("secondary_quote", (i2.get("fix-secondary-quote"),))
    result = recover_with_providers(
        _request(), _claim(), providers=(quote, archive, mirror, live), target_urls=(LIVE_URL,)
    )
    assert result.claim.status == "verified"
    assert result.settled_rung == "live"
    assert result.is_original_source is True
    # Every registered provider is queried so none can hide a contradiction;
    # pure adjudication still skips non-contradicting lower rungs.
    assert (live.calls, mirror.calls, archive.calls, quote.calls) == (1, 1, 1, 1)
    assert all(_single_attempt(result, r).outcome == "skipped" for r in RECOVERY_RUNGS[1:])


def test_recover_with_providers_falls_back_and_index_does_not_block_archive() -> None:
    i3 = _i3()
    live = _RaisingProvider("live", TimeoutError("live connect timed out"))
    mirror = _StaticProvider("official_mirror", (), name="mirror-empty")
    rss = _i2().get("fix-index-rss")
    legacy_search = replace(
        rss,
        fixture_id="fix-legacy-search",
        retrieval_method="search_index",
        canonical_url=LEGACY_URL,
        snapshot=replace(rss.snapshot, snapshot_id="snap-legacy-search"),
    )
    index = _StaticProvider("index_cache", (legacy_search,))
    index.retrieval_method = "search_index"  # type: ignore[attr-defined]
    legacy_archive = _without(i3, "fix-rec-legacy-mirror").get("fix-rec-legacy-archive")
    archive = _StaticProvider("archive", (legacy_archive,))
    quote = _StaticProvider("secondary_quote", (i3.get("fix-rec-independent-audit"),))
    result = recover_with_providers(
        _request(),
        _claim(),
        providers=(live, mirror, index, archive, quote),
        fixtures=(i3.get("fix-rec-legacy-gone"),),
        target_urls=(LEGACY_URL,),
    )
    assert result.claim.status == "verified"
    assert result.settled_rung == "archive"
    assert result.is_original_source is False
    assert live.calls == 1 and mirror.calls == 1 and index.calls == 1
    assert archive.calls == 1 and quote.calls == 1
    assert _single_attempt(result, "index_cache").retrieval_method == "search_index"
    by_reason = {f.failure_reason: f for f in result.failures}
    assert "http_410_gone" in by_reason
    assert "provider_exception" in by_reason
    assert by_reason["provider_exception"].error_type == "TimeoutError"
    assert "live connect timed out" in by_reason["provider_exception"].detail


def test_all_providers_failing_outputs_unresolved_with_full_error_trace() -> None:
    live = _RaisingProvider("live", TimeoutError("dns timeout"), name="live-http")
    mirror = _RaisingProvider("official_mirror", OSError("connection refused"), name="mirror")
    result = recover_with_providers(_request(), _claim(), providers=(live, mirror))
    assert result.claim.status == "unresolved"
    assert result.evidences == ()
    error_attempts = [a for a in result.attempts if a.outcome == "error"]
    assert [a.rung for a in error_attempts] == ["live", "official_mirror"]
    assert error_attempts[0].failures[0].provider == "live-http"
    assert error_attempts[1].failures[0].error_type == "OSError"
    assert "connection refused" in error_attempts[1].detail


def test_provider_partial_failure_alongside_success_is_still_recorded() -> None:
    i2 = _i2()
    bad = _RaisingProvider("live", RuntimeError("primary endpoint reset"), name="live-backup")
    good = _StaticProvider("live", (i2.get("fix-live-original"),), name="live-primary")
    result = recover_with_providers(_request(), _claim(), providers=(bad, good))
    assert result.claim.status == "verified"
    assert result.is_original_source is True
    live_attempts = _attempts_for(result, "live")
    assert [a.outcome for a in live_attempts] == ["selected", "error"]
    assert result.failures[0].error_type == "RuntimeError"


def test_provider_contract_violations_abort_loudly() -> None:
    i2 = _i2()
    index = i2.get("fix-index-rss")
    wrong_category = _StaticProvider("live", (index,))
    with pytest.raises(InvestigationRecoveryError, match="returned category"):
        recover_with_providers(_request(), _claim(), providers=(wrong_category,))

    bad_shape = _StaticProvider("live", ())  # type: ignore[arg-type]
    bad_shape._fixtures = "not-a-sequence"  # type: ignore[assignment]
    with pytest.raises(InvestigationRecoveryError, match="must return SourceFixture sequence"):
        recover_with_providers(_request(), _claim(), providers=(bad_shape,))

    bad_item = _StaticProvider("live", ("fix-live-original",))  # type: ignore[arg-type]
    with pytest.raises(InvestigationRecoveryError, match="non-SourceFixture"):
        recover_with_providers(_request(), _claim(), providers=(bad_item,))

    integrity = _RaisingProvider("live", InvestigationFixtureError("sha256 mismatch"))
    with pytest.raises(InvestigationRecoveryError, match="violated contract") as exc_info:
        recover_with_providers(_request(), _claim(), providers=(integrity,))
    assert isinstance(exc_info.value.__cause__, InvestigationFixtureError)

    live = i2.get("fix-live-original")
    tampered = replace(live, content_type="text/plain")
    with pytest.raises(InvestigationRecoveryError, match="conflicting fixture_id"):
        recover_with_providers(
            _request(), _claim(), providers=(_StaticProvider("live", (live, tampered)),)
        )

    with pytest.raises(InvestigationRecoveryError, match="invalid RecoveryProvider"):
        recover_with_providers(_request(), _claim(), providers=(object(),))  # type: ignore[arg-type]


def test_provider_exception_detail_is_bounded_and_utf8_safe() -> None:
    huge_message = "x" * 10_000 + "\ud800"
    provider = _RaisingProvider("live", RuntimeError(huge_message))
    result = recover_with_providers(_request(), _claim(), providers=(provider,))
    detail = result.failures[0].detail
    assert len(detail.encode("utf-8")) <= 4096
    assert detail.endswith("...")
    assert result.to_canonical_bytes()


# ---------------------------------------------------------------------------
# Multi-claim recover_request + I5/I6 report bridge
# ---------------------------------------------------------------------------


def test_recover_request_builds_multi_claim_i1_report() -> None:
    bundle = _i3()
    claims = (
        _claim("c-legacy", "legacy maintenance starts 2026-08-15"),
        _claim("c-live-e2", "v2.4 activates 2026-10-15"),
        _claim("c-timeout", "status incident resolved"),
    )
    batch = recover_request(
        _request(),
        claims,
        bundle=bundle,
        target_urls_by_claim={
            "c-legacy": (LEGACY_URL,),
            "c-live-e2": (LIVE_URL, AUDIT_URL),
            "c-timeout": (STATUS_URL,),
        },
        inferences={"c-timeout": InferenceInput(rationale="no public postmortem captured")},
    )
    assert [r.claim.status for r in batch.results] == ["verified", "corroborated", "unverified"]
    assert [r.evidence_level for r in batch.results] == ["E3", "E2", "E0"]
    report = batch.to_report(report_id="r-batch-i3", generated_at="2026-09-26T03:00:00Z")
    assert isinstance(report, InvestigationReport)
    assert [c.status for c in report.claims] == ["verified", "corroborated", "unverified"]
    # Auto-derived same-origin edges from effective_relations() are preserved.
    assert any(r.relation_id.startswith("auto-origin-") for r in report.relations)
    restored = InvestigationReport.from_canonical_bytes(report.to_canonical_bytes())
    assert restored == report
    assert RecoveryBatchResult.from_dict(batch.to_dict()) == batch
    assert batch.to_canonical_bytes()


def test_recover_request_empty_and_duplicate_guards() -> None:
    empty_batch = recover_request(_request(), (), bundle=_i3())
    assert empty_batch.claims == ()
    assert empty_batch.to_report(report_id="r-empty-batch", generated_at="2026-09-26T03:00:00Z")
    with pytest.raises(InvestigationRecoveryError, match="duplicate claim_id"):
        recover_request(_request(), (_claim("c-dup"), _claim("c-dup")), bundle=_i3())
    foreign = replace(_claim("c-foreign"), investigation_id="inv-other")
    with pytest.raises(InvestigationRecoveryError, match="share investigation_id"):
        recover_request(_request(), (_claim("c-1"), foreign), bundle=_i3())


def test_single_and_batch_canonical_round_trip_and_json_guards() -> None:
    result = _recover(_i3(), DRAFT_URL, DRAFT_B_URL)
    raw = result.to_canonical_bytes()
    assert ClaimRecoveryResult.from_canonical_bytes(raw) == result
    assert ClaimRecoveryResult.from_dict(result.to_dict()).to_canonical_bytes() == raw

    text = raw.decode("utf-8")
    dup = text.replace('"evidence_level":"E1"', '"evidence_level":"E1","evidence_level":"E1"', 1)
    with pytest.raises(InvestigationRecoveryError, match="duplicate JSON key"):
        ClaimRecoveryResult.from_canonical_bytes(dup.encode("utf-8"))
    with pytest.raises(InvestigationRecoveryError, match="JSON object"):
        ClaimRecoveryResult.from_canonical_bytes(b"[1,2]")
    with pytest.raises(InvestigationRecoveryError, match="not valid JSON"):
        ClaimRecoveryResult.from_canonical_bytes(b"{bad")
    with pytest.raises(InvestigationRecoveryError, match="size limit"):
        ClaimRecoveryResult.from_canonical_bytes(b" " * 4_194_305)
    with pytest.raises(InvestigationRecoveryError, match="unknown fields"):
        ClaimRecoveryResult.from_dict({**result.to_dict(), "extra": True})
    with pytest.raises(InvestigationRecoveryError, match="schema"):
        ClaimRecoveryResult.from_dict({**result.to_dict(), "schema": "v0"})


def test_long_ids_produce_bounded_deterministic_evidence_ids() -> None:
    long_claim_id = "c-" + "x" * 125
    long_fixture = replace(
        _i2().get("fix-live-original"), fixture_id="fix-" + "y" * 124
    )
    bundle = replace(_i2(), fixtures=(long_fixture,), relations=())
    result = _recover(bundle, claim=_claim(long_claim_id))
    assert result.claim.status == "verified"
    for ev in result.evidences:
        assert len(ev.evidence_id) <= 128
    again = _recover(bundle, claim=_claim(long_claim_id))
    assert again.claim.evidence_ids == result.claim.evidence_ids


# ---------------------------------------------------------------------------
# Defensive input and invariant validation
# ---------------------------------------------------------------------------


def test_recover_claim_rejects_invalid_arguments() -> None:
    bundle = _i2()
    pre = Claim(
        claim_id="c-pre2", investigation_id="inv-i3", text="t", evidence_ids=("ev-old",)
    )
    with pytest.raises(InvestigationRecoveryError, match="already links evidence_ids"):
        recover_claim(pre, bundle=bundle)
    with pytest.raises(InvestigationRecoveryError, match="either bundle or"):
        recover_claim(_claim(), bundle=bundle, fixtures=bundle.fixtures)
    with pytest.raises(InvestigationRecoveryError, match="claim must be"):
        recover_claim("c-bad", bundle=bundle)  # type: ignore[arg-type]
    with pytest.raises(InvestigationRecoveryError, match="request must be"):
        recover_claim(_claim(), request={}, bundle=bundle)  # type: ignore[arg-type]
    with pytest.raises(InvestigationFixtureError):
        recover_claim(_claim(), bundle=bundle, target_urls=("not-a-url",))
    with pytest.raises(InvestigationRecoveryError, match="target_urls must be"):
        recover_claim(_claim(), bundle=bundle, target_urls=LIVE_URL)
    with pytest.raises(InvestigationRecoveryError, match="InferenceInput"):
        recover_claim(_claim(), bundle=bundle, inference="guess")  # type: ignore[arg-type]
    with pytest.raises(InvestigationRecoveryError, match="generated_at"):
        recover_claim(_claim(), bundle=bundle, generated_at="2026-13-01T00:00:00Z")


def test_reproduction_input_validation_and_scope_checks() -> None:
    with pytest.raises(InvestigationRecoveryError, match="sha256"):
        ReproductionInput(reproduced_from="md5:abcd", snapshot_ids=("s1",), note="n")
    with pytest.raises(InvestigationRecoveryError, match="must not be empty"):
        ReproductionInput(reproduced_from=ARTIFACT_DIGEST, snapshot_ids=(), note="n")
    with pytest.raises(InvestigationRecoveryError, match="duplicates"):
        ReproductionInput(reproduced_from=ARTIFACT_DIGEST, snapshot_ids=("s1", "s1"), note="n")
    with pytest.raises(InvestigationRecoveryError, match="note"):
        ReproductionInput(reproduced_from=ARTIFACT_DIGEST, snapshot_ids=("s1",), note=" ")
    with pytest.raises(InvestigationRecoveryError, match="unknown, out-of-scope, or unverified"):
        _recover(_i2(), LIVE_URL, reproductions=(ReproductionInput(ARTIFACT_DIGEST, ("snap-missing",), "recompute"),))
    with pytest.raises(InvestigationRecoveryError, match="unknown, out-of-scope, or unverified"):
        _recover(_i3(), LEGACY_URL, reproductions=(ReproductionInput(ARTIFACT_DIGEST, ("snap-rec-independent-audit",), "recompute"),))
    parsed = parse_fixture_bundle(GOLDEN_I2.read_bytes())
    with pytest.raises(InvestigationRecoveryError, match="unverified"):
        recover_claim(_claim(), bundle=parsed, reproductions=(ReproductionInput(ARTIFACT_DIGEST, ("snap-live-original",), "recompute"),))


def test_inference_and_attempt_invariants_reject_impersonation() -> None:
    with pytest.raises(InvestigationRecoveryError, match="method"):
        InferenceInput(rationale="r", method="live_http")
    with pytest.raises(InvestigationRecoveryError, match="non-empty"):
        InferenceInput(rationale="  ")
    with pytest.raises(InvestigationRecoveryError, match="surrogates"):
        InferenceInput(rationale="bad \ud800")

    base = dict(rung="live", retrieval_method="live_http", outcome="selected", availability="available")
    with pytest.raises(InvestigationRecoveryError, match="reserved for a selected live_original"):
        RecoveryAttempt(rung="official_mirror", retrieval_method="official_mirror", outcome="selected", availability="available", fixture_id="f1", snapshot_id="s1", evidence_id="ev-1", evidence_level="E3", is_original_source=True)
    with pytest.raises(InvestigationRecoveryError, match="index_cache metadata"):
        RecoveryAttempt(rung="index_cache", retrieval_method="rss_feed", outcome="selected", availability="metadata_only", fixture_id="f1", evidence_id="ev-1", evidence_level="E3")
    with pytest.raises(InvestigationRecoveryError, match="inference can only produce E0"):
        RecoveryAttempt(rung="inference", retrieval_method="inference", outcome="selected", availability="not_found", evidence_id="ev-1", evidence_level="E1")
    with pytest.raises(InvestigationRecoveryError, match="requires failure_reason"):
        RecoveryAttempt(rung="live", retrieval_method="live_http", outcome="failed", availability="not_found")
    with pytest.raises(InvestigationRecoveryError, match="must not link evidence"):
        RecoveryAttempt(rung="live", retrieval_method="live_http", outcome="error", availability="not_found", failure_reason="provider_exception", evidence_id="ev-1")
    with pytest.raises(InvestigationRecoveryError, match="skipped attempt"):
        RecoveryAttempt(rung="live", retrieval_method="live_http", outcome="skipped", availability="available")
    with pytest.raises(InvestigationRecoveryError, match="carries failure for rung"):
        RecoveryAttempt(rung="live", retrieval_method="live_http", outcome="failed", availability="not_found", failure_reason="no_candidate", failures=(RecoveryFailure(rung="archive", retrieval_method="web_archive", failure_reason="no_candidate", availability="not_found"),))


def test_result_invariants_reject_tampered_status_and_order() -> None:
    weak = _recover(_without(_i3(), "fix-rec-independent-audit"), LIVE_URL)
    assert weak.evidence_level == "E1"
    weak_data = weak.to_dict()
    weak_data["claim"]["status"] = "verified"
    with pytest.raises(InvestigationRecoveryError, match="verified claim requires E3 or E4"):
        ClaimRecoveryResult.from_dict(weak_data)
    e2_data = _recover(_i3(), LIVE_URL, AUDIT_URL).to_dict()
    e2_data["claim"]["status"] = "verified"
    with pytest.raises(InvestigationRecoveryError, match="verified claim requires E3 or E4"):
        ClaimRecoveryResult.from_dict(e2_data)
    # E3 evidence satisfies both verified and corroborated thresholds in I1.
    result = _recover(_i2(), LIVE_URL)
    ok_data = result.to_dict()
    ok_data["claim"]["status"] = "corroborated"
    assert ClaimRecoveryResult.from_dict(ok_data).claim.status == "corroborated"
    data2 = result.to_dict()
    data2["is_original_source"] = False
    with pytest.raises(InvestigationRecoveryError, match="is_original_source"):
        ClaimRecoveryResult.from_dict(data2)
    data3 = result.to_dict()
    data3["attempts"] = list(reversed(data3["attempts"]))
    with pytest.raises(InvestigationRecoveryError, match="RECOVERY_RUNGS order"):
        ClaimRecoveryResult.from_dict(data3)
    data4 = result.to_dict()
    data4["attempts"] = data4["attempts"][1:]
    with pytest.raises(InvestigationRecoveryError, match="missing ladder rungs"):
        ClaimRecoveryResult.from_dict(data4)
    no_req = recover_claim(_claim(), bundle=_i2(), target_urls=(LIVE_URL,))
    with pytest.raises(InvestigationRecoveryError, match="requires request"):
        no_req.to_report(report_id="r-no-req")


def test_pure_core_performs_no_file_io(monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = _i3()
    req = _request()
    claim = _claim()

    def _no_io(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("file IO inside pure recovery core")

    for method in ("read_bytes", "read_text", "open", "stat", "is_file"):
        monkeypatch.setattr(pathlib.Path, method, _no_io)
    monkeypatch.setattr(builtins, "open", _no_io)

    result = recover_claim(claim, request=req, bundle=bundle, target_urls=(LEGACY_URL,))
    assert result.to_canonical_bytes()
    batch = recover_request(req, (claim,), bundle=bundle, target_urls_by_claim={claim.claim_id: (LEGACY_URL,)})
    assert batch.to_report(report_id="r-pure-io", generated_at="2026-09-26T03:00:00Z")


# ---------------------------------------------------------------------------
# Serialization round-trips and defensive validator branches
# ---------------------------------------------------------------------------


def test_input_and_failure_records_round_trip() -> None:
    inf = InferenceInput(rationale="derived cadence")
    assert InferenceInput.from_dict(inf.to_dict()) == inf
    with pytest.raises(InvestigationRecoveryError, match="missing field"):
        InferenceInput.from_dict({})

    rep = ReproductionInput(ARTIFACT_DIGEST, ("snap-a",), "recompute from raw config")
    assert ReproductionInput.from_dict(rep.to_dict()) == rep
    with pytest.raises(InvestigationRecoveryError, match="missing field"):
        ReproductionInput.from_dict({})
    with pytest.raises(InvestigationRecoveryError, match="sequence of str"):
        ReproductionInput(ARTIFACT_DIGEST, "snap-a", "n")  # type: ignore[arg-type]

    failure = RecoveryFailure(
        rung="live", retrieval_method="live_http", failure_reason="http_410_gone",
        availability="deleted", fixture_id="fix-gone", provider="live-http",
        error_type="TimeoutError", http_status=410, detail="gone",
    )
    assert RecoveryFailure.from_dict(failure.to_dict()) == failure
    with pytest.raises(InvestigationRecoveryError, match="missing field"):
        RecoveryFailure.from_dict({})

    attempt = _single_attempt(_recover(_i3(), LEGACY_URL), "live")
    assert RecoveryAttempt.from_dict(attempt.to_dict()) == attempt
    with pytest.raises(InvestigationRecoveryError, match="missing field"):
        RecoveryAttempt.from_dict({})


def test_field_validators_reject_malformed_values() -> None:
    with pytest.raises(InvestigationRecoveryError, match="1-128 char id"):
        RecoveryFailure(rung="live", retrieval_method="live_http", failure_reason="x", availability="not_found", fixture_id="-bad")
    with pytest.raises(InvestigationRecoveryError, match="exceeds 4096 bytes"):
        RecoveryFailure(rung="live", retrieval_method="live_http", failure_reason="x", availability="not_found", detail="x" * 4097)
    with pytest.raises(InvestigationRecoveryError, match="rung must be one of"):
        RecoveryFailure(rung="bad-rung", retrieval_method="live_http", failure_reason="x", availability="not_found")
    with pytest.raises(InvestigationRecoveryError, match="http_status"):
        RecoveryAttempt(rung="live", retrieval_method="live_http", outcome="failed", availability="not_found", failure_reason="x", http_status=True)
    with pytest.raises(InvestigationRecoveryError, match="target_urls exceeds 10000"):
        FixtureRecoveryProvider(rung="live", fixtures=(), target_urls=("https://a.invalid/x",) * 10_001)
    with pytest.raises(InvestigationRecoveryError, match="must be a JSON object"):
        InferenceInput.from_dict([])  # type: ignore[arg-type]
    with pytest.raises(InvestigationRecoveryError, match="must be a list"):
        ClaimRecoveryResult.from_dict({**_recover(_i3(), LEGACY_URL).to_dict(), "evidences": "bad"})
    with pytest.raises(InvestigationRecoveryError, match="exceeds 10000 items"):
        models_mod.require_object_list("T", "f", [{}] * 10_001)
    with pytest.raises(InvestigationRecoveryError, match="list of objects"):
        models_mod.require_object_list("T", "f", [1])
    with pytest.raises(InvestigationRecoveryError, match="must be a sequence"):
        models_mod.check_sequence("f", "bad", Claim)
    with pytest.raises(InvestigationRecoveryError, match="exceeds 10000 items"):
        models_mod.check_sequence("f", [None] * 10_001, Claim)
    with pytest.raises(InvestigationRecoveryError, match="entries must be"):
        models_mod.check_sequence("f", ("bad",), Claim)
    with pytest.raises(InvestigationRecoveryError, match="non-finite JSON number"):
        ClaimRecoveryResult.from_canonical_bytes(b'{"v": NaN}')
    with pytest.raises(InvestigationRecoveryError, match="generated_at"):
        replace(_recover(_i3(), LEGACY_URL), generated_at="2026-09-26 02:00:00Z")


def test_attempt_and_result_invariant_edges() -> None:
    base = dict(rung="live", retrieval_method="live_http", outcome="selected", availability="available")
    with pytest.raises(InvestigationRecoveryError, match="is_original_source must be a bool"):
        RecoveryAttempt(**{**base, "fixture_id": "f1", "is_original_source": "yes"})
    with pytest.raises(InvestigationRecoveryError, match="skipped attempt"):
        RecoveryAttempt(
            rung="live", retrieval_method="live_http", outcome="skipped",
            availability="not_attempted", failure_reason="no_candidate",
        )
    with pytest.raises(InvestigationRecoveryError, match="requires a fixture_id"):
        RecoveryAttempt(**{**base, "outcome": "partial", "evidence_id": "ev-1", "evidence_level": "E3"})

    good = _recover(_i2(), LIVE_URL)
    with pytest.raises(InvestigationRecoveryError, match="claim must be"):
        replace(good, claim="bad")
    with pytest.raises(InvestigationRecoveryError, match="request must be"):
        replace(good, request="bad")
    with pytest.raises(InvestigationRecoveryError, match="is_original_source must be a bool"):
        replace(good, is_original_source=1)
    with pytest.raises(InvestigationRecoveryError, match="invalid artifact digest"):
        replace(good, artifact_digests=("sha256:bad",))
    with pytest.raises(InvestigationRecoveryError, match="artifact_digests contains duplicates"):
        replace(good, artifact_digests=(ARTIFACT_DIGEST, ARTIFACT_DIGEST))
    with pytest.raises(InvestigationRecoveryError, match="must match evidences order"):
        replace(good, evidences=())
    other_ev = replace(good.evidences[0], claim_id="c-other")
    with pytest.raises(InvestigationRecoveryError, match="different claim"):
        replace(good, evidences=(other_ev,))
    with pytest.raises(InvestigationRecoveryError, match="duplicate snapshot_id"):
        replace(good, snapshots=good.snapshots * 2)
    with pytest.raises(InvestigationRecoveryError, match="unknown snapshot"):
        replace(good, snapshots=())
    with pytest.raises(InvestigationRecoveryError, match="highest linked"):
        replace(good, evidence_level="E1")


def test_status_gate_blocks_corroborated_e1_and_refuted_e0() -> None:
    weak = _recover(_without(_i3(), "fix-rec-independent-audit"), LIVE_URL)
    corrob_claim = Claim(
        claim_id=weak.claim.claim_id, investigation_id="inv-i3", text=weak.claim.text,
        status="corroborated", evidence_ids=weak.claim.evidence_ids,
    )
    with pytest.raises(InvestigationRecoveryError, match="corroborated claim requires E2"):
        replace(weak, claim=corrob_claim)

    inferred = _recover(
        replace(_i3(), fixtures=(), relations=()),
        inference=InferenceInput(rationale="unverified cadence guess"),
    )
    refuted_claim = Claim(
        claim_id=inferred.claim.claim_id, investigation_id="inv-i3", text=inferred.claim.text,
        status="refuted", evidence_ids=inferred.claim.evidence_ids,
    )
    with pytest.raises(InvestigationRecoveryError, match="refuted claim requires E1"):
        replace(inferred, claim=refuted_claim)


def test_serialization_and_report_error_wrapping(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _recover(_i3(), LEGACY_URL)
    with pytest.raises(InvestigationRecoveryError, match="request must be a JSON object"):
        ClaimRecoveryResult.from_dict({**result.to_dict(), "request": []})
    missing = result.to_dict()
    del missing["claim"]
    with pytest.raises(InvestigationRecoveryError, match="missing field"):
        ClaimRecoveryResult.from_dict(missing)
    bad_nested = result.to_dict()
    bad_nested["claim"]["status"] = "not-a-status"
    with pytest.raises(InvestigationRecoveryError, match="invalid nested recovery field") as exc_info:
        ClaimRecoveryResult.from_dict(bad_nested)
    assert isinstance(exc_info.value.__cause__, InvestigationContractError)

    with pytest.raises(InvestigationRecoveryError, match="cannot assemble valid I1 report"):
        result.to_report(report_id="-bad-report")

    batch = recover_request(_request(), (_claim(),), bundle=_i3())
    with pytest.raises(InvestigationRecoveryError, match="request must be"):
        replace(batch, request={})
    with pytest.raises(InvestigationRecoveryError, match="duplicate claim_id"):
        replace(batch, results=batch.results * 2)

    # Construct a second claim result reusing the same evidence id.
    copied = ClaimRecoveryResult(
        claim=Claim(
            claim_id="c-i3-copy", investigation_id="inv-i3", text="copy",
            status=result.claim.status,
            evidence_ids=tuple(e.evidence_id for e in result.evidences),
        ),
        evidences=tuple(replace(e, claim_id="c-i3-copy") for e in result.evidences),
        snapshots=result.snapshots,
        attempts=result.attempts,
        evidence_level=result.evidence_level,
        settled_rung=result.settled_rung,
        target_urls=result.target_urls,
        is_original_source=result.is_original_source,
    )
    with pytest.raises(InvestigationRecoveryError, match="duplicate evidence_id"):
        replace(batch, results=(result, copied))

    with pytest.raises(InvestigationRecoveryError, match="schema"):
        RecoveryBatchResult.from_dict({**batch.to_dict(), "schema": "bad"})
    batch_missing = batch.to_dict()
    del batch_missing["request"]
    with pytest.raises(InvestigationRecoveryError, match="missing field"):
        RecoveryBatchResult.from_dict(batch_missing)
    bad_batch = batch.to_dict()
    bad_batch["request"]["created_at"] = "bad-time"
    with pytest.raises(InvestigationRecoveryError, match="invalid nested batch field"):
        RecoveryBatchResult.from_dict(bad_batch)

    def _boom(value: Any) -> bytes:
        raise InvestigationContractError("encoder failure")

    monkeypatch.setattr(models_mod, "canonical_json_bytes", _boom)
    with pytest.raises(InvestigationRecoveryError, match="not canonically serializable"):
        result.to_canonical_bytes()
    with pytest.raises(InvestigationRecoveryError, match="not canonically serializable"):
        batch.to_canonical_bytes()


def test_batch_dedupes_shared_artifact_digests_and_exposes_failures() -> None:
    bundle = _i2()
    rep = ReproductionInput(ARTIFACT_DIGEST, ("snap-live-original",), "recompute timestamp")
    batch = recover_request(
        _request(), (_claim("c-1"), _claim("c-2")), bundle=bundle,
        reproductions_by_claim={"c-1": (rep,), "c-2": (rep,)},
    )
    assert batch.artifact_digests == (ARTIFACT_DIGEST,)
    assert batch.failures == ()
    assert len(batch.to_report(report_id="r-shared-artifact", generated_at="2026-09-26T03:00:00Z").artifact_digests) == 1

    unresolved_batch = recover_request(
        _request(), (_claim("c-gone"),), bundle=_i3(),
        target_urls_by_claim={"c-gone": (STATUS_URL,)},
    )
    assert len(unresolved_batch.failures) >= 6


def test_scope_and_orchestration_argument_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(InvestigationRecoveryError, match="bundle must be"):
        recover_claim(_claim(), bundle="bad")  # type: ignore[arg-type]
    mirror_only = (_i2().get("fix-official-mirror"),)
    with pytest.raises(InvestigationRecoveryError, match="invalid recovery fixture set"):
        recover_claim(_claim(), fixtures=mirror_only)

    def _fail_to_evidence(self: SourceFixture, **kwargs: Any) -> Evidence:
        raise InvestigationFixtureError("evidence boom")

    monkeypatch.setattr(SourceFixture, "to_evidence", _fail_to_evidence)
    with pytest.raises(InvestigationRecoveryError, match="cannot mint live evidence"):
        recover_claim(_claim(), bundle=_i2(), target_urls=(LIVE_URL,))
    monkeypatch.undo()

    bounded = recover_claim(
        _claim(), fixtures=(), inference=InferenceInput(rationale="x" * 4090)
    )
    assert bounded.claim.status == "unverified"
    assert len(bounded.evidences[0].note.encode("utf-8")) <= 4096
    with pytest.raises(InvestigationRecoveryError, match="request must be"):
        recover_request({}, ())  # type: ignore[arg-type]
    with pytest.raises(InvestigationRecoveryError, match="target_urls_by_claim"):
        recover_request(_request(), (), target_urls_by_claim=[])  # type: ignore[arg-type]
    with pytest.raises(InvestigationRecoveryError, match="inferences must be"):
        recover_request(_request(), (), inferences=[])  # type: ignore[arg-type]
    with pytest.raises(InvestigationRecoveryError, match="request must be"):
        recover_with_providers({}, _claim())  # type: ignore[arg-type]
    with pytest.raises(InvestigationRecoveryError, match="claim must be"):
        recover_with_providers(_request(), "bad")  # type: ignore[arg-type]
    with pytest.raises(InvestigationRecoveryError, match="providers must be"):
        recover_with_providers(_request(), _claim(), providers="bad")  # type: ignore[arg-type]

    # Reproduction referencing an unknown snapshot still fails at final validation.
    with pytest.raises(InvestigationRecoveryError, match="unknown, out-of-scope"):
        recover_with_providers(
            _request(),
            _claim(),
            providers=(_StaticProvider("live", (_i2().get("fix-live-original"),)),),
            reproductions=(ReproductionInput(ARTIFACT_DIGEST, ("snap-missing",), "n"),),
        )

    # Identical duplicate fixture returned by two providers is deduplicated.
    live = _i2().get("fix-live-original")
    result = recover_with_providers(
        _request(),
        _claim(),
        providers=(_StaticProvider("live", (live,)), _StaticProvider("live", (live,))),
    )
    assert result.claim.status == "verified"
    assert len(result.evidences) == 1

    weird = _StaticProvider("live", (live,), name="!!!")
    err = recover_with_providers(
        _request(), _claim(), providers=(_RaisingProvider("live", TimeoutError("t"), name="!!!"),)
    )
    assert err.failures[0].provider.startswith("provider-")
    assert weird.name == "!!!"


# ---------------------------------------------------------------------------
# Review round 2 regressions (#1460): P1 critical + P2 warnings
# ---------------------------------------------------------------------------


def _synthetic_quote(
    fixture_id: str,
    url: str,
    *,
    retrieved_at: str = "2026-09-26T00:20:00Z",
    canonical_url: str = "",
    text: str | None = None,
) -> SourceFixture:
    body = f"<html><body>{text or (fixture_id + ' unique body')}</body></html>".encode()
    digest = sha256_digest(body)
    return SourceFixture(
        fixture_id=fixture_id,
        category="secondary_quotation",
        retrieval_method="secondary_quote",
        availability="available",
        evidence_level="E1",
        requested_url=url,
        retrieved_at=retrieved_at,
        canonical_url=canonical_url,
        http_status=200,
        content_type="text/html; charset=utf-8",
        content_file=f"sources/{fixture_id}.html",
        content_sha256=digest,
        snapshot=SourceSnapshot(
            snapshot_id="snap-" + fixture_id.removeprefix("fix-"),
            source_id="src-" + fixture_id,
            uri=url,
            captured_at=retrieved_at,
            content_hash=digest,
            kind="secondary",
            excerpt=fixture_id,
        ),
    ).with_payload(body)


def test_p1_provider_supplied_contradiction_forces_unresolved() -> None:
    i2 = _i2()
    contra, rel = _contra_quote("fix-prov-contra", "snap-prov-contra", "rel-prov-contra")
    live = _StaticProvider("live", (i2.get("fix-live-original"),))
    # 1) Relations bundled with the lower-rung provider's retrieval envelope.
    quote = _StaticProvider("secondary_quote", ProviderRetrieval((contra,), (rel,)))  # type: ignore[arg-type]
    result = recover_with_providers(
        _request(), _claim(), providers=(live, quote), target_urls=(LIVE_URL, CONTRA_URL)
    )
    assert live.calls == 1 and quote.calls == 1
    assert result.claim.status == "unresolved"
    assert result.settled_rung == "unresolved"
    assert {e.level for e in result.evidences} == {"E3", "E1"}

    # 2) Deferred relations= passed before the provider snapshot exists.
    deferred = recover_with_providers(
        _request(), _claim(),
        providers=(live, _StaticProvider("secondary_quote", (contra,))),
        relations=(rel,), target_urls=(LIVE_URL, CONTRA_URL),
    )
    assert deferred.claim.status == "unresolved"
    assert deferred.to_report(report_id="r-deferred-contra").claims[0].status == "unresolved"

    # 3) Unresolvable deferred relation endpoints still fail strictly at the end.
    dangling = SourceRelation(
        relation_id="rel-dangling-provider", from_snapshot="snap-prov-contra",
        to_snapshot="snap-never-returned", relation="contradicts",
    )
    with pytest.raises(InvestigationRecoveryError, match="unknown snapshot"):
        recover_with_providers(
            _request(), _claim(), providers=(live,), relations=(dangling,)
        )


def test_p1_e4_can_reference_later_provider_snapshot_and_e2_e4_verifies() -> None:
    i3 = _i3()
    audit = i3.get("fix-rec-independent-audit")
    rep = ReproductionInput(
        reproduced_from=ARTIFACT_DIGEST,
        snapshot_ids=("snap-rec-independent-audit",),
        note="recomputed activation timestamp from raw validator audit inputs",
    )
    result = recover_with_providers(
        _request(), _claim(),
        providers=(_StaticProvider("secondary_quote", (audit,)),),
        fixtures=(),
        reproductions=(rep,),
    )
    assert result.claim.status == "verified"
    assert result.evidence_level == "E4"
    assert result.settled_rung == REPRODUCTION_RUNG
    assert result.is_original_source is False

    # When a primary archive E3 is also recovered, the retrieval rung stays primary.
    legacy_archive = _without(i3, "fix-rec-legacy-mirror").get("fix-rec-legacy-archive")
    both = recover_with_providers(
        _request(), _claim(),
        providers=(_StaticProvider("archive", (legacy_archive,)),),
        fixtures=(i3.get("fix-rec-legacy-gone"),),
        target_urls=(LEGACY_URL,),
        reproductions=(ReproductionInput(ARTIFACT_DIGEST, ("snap-rec-legacy-archive",), "recompute"),),
    )
    assert both.claim.status == "verified" and both.evidence_level == "E4"
    assert both.settled_rung == "archive"

    # E2 + E4 without E3 must settle as verified (not corroborated).
    i2 = _i2()
    quotes = (i2.get("fix-secondary-quote"), i2.get("fix-secondary-corroboration"))
    e2e4 = recover_claim(
        _claim(),
        fixtures=quotes,
        reproductions=(ReproductionInput(ARTIFACT_DIGEST, ("snap-secondary-quote",), "recompute"),),
    )
    assert {e.level for e in e2e4.evidences} == {"E1", "E2", "E4"} or {e.level for e in e2e4.evidences} == {"E2", "E4"}
    assert e2e4.claim.status == "verified"
    assert e2e4.settled_rung == REPRODUCTION_RUNG
    assert e2e4.is_original_source is False


def test_p1_recover_request_dispatches_reproductions_per_claim() -> None:
    i2 = _i2()
    quotes = (i2.get("fix-secondary-quote"), i2.get("fix-secondary-corroboration"))
    batch = recover_request(
        _request(), (_claim("c-a"), _claim("c-b")),
        fixtures=quotes,
        reproductions_by_claim={
            "c-a": (ReproductionInput(ARTIFACT_DIGEST, ("snap-secondary-quote",), "recompute A"),),
        },
    )
    by_id = {r.claim.claim_id: r for r in batch.results}
    assert by_id["c-a"].claim.status == "verified"
    assert by_id["c-a"].evidence_level == "E4"
    assert by_id["c-b"].claim.status == "corroborated"
    assert by_id["c-b"].evidence_level == "E2"
    assert all(e.level != "E4" for e in by_id["c-b"].evidences)
    assert by_id["c-b"].artifact_digests == ()


def test_p1_url_scope_never_merges_corroborates_or_contradicts() -> None:
    url_a, url_b = "https://a.fixture.invalid/notice", "https://b.fixture.invalid/notice"
    live_a = replace(
        _i2().get("fix-live-original"), fixture_id="fix-live-a", requested_url=url_a,
        canonical_url=url_a, snapshot=replace(_i2().get("fix-live-original").snapshot, snapshot_id="snap-live-a", source_id="src-a", uri=url_a),
    )
    body_b = b"<html><body>Independent original B with distinct bytes</body></html>"
    live_b = replace(
        _i2().get("fix-live-original"), fixture_id="fix-live-b", requested_url=url_b,
        canonical_url=url_b, content_sha256=sha256_digest(body_b), payload=body_b,
        snapshot=replace(_i2().get("fix-live-original").snapshot, snapshot_id="snap-live-b", source_id="src-b", uri=url_b, content_hash=sha256_digest(body_b), excerpt="Independent original B"),
    )
    for rel_kind in ("contradicts", "corroborates"):
        rel = SourceRelation(
            relation_id=f"rel-ab-{rel_kind}", from_snapshot="snap-live-a",
            to_snapshot="snap-live-b", relation=rel_kind, independence="independent",
        )
        bundle = FixtureBundle(
            bundle_id=f"b-scope-{rel_kind}", description="two independent live originals",
            created_at="2026-09-26T01:00:00Z", fixtures=(live_a, live_b), relations=(rel,),
        )
        result = _recover(bundle, url_a)
        assert [s.snapshot_id for s in result.snapshots] == ["snap-live-a"]
        assert result.is_original_source is True
        provider = FixtureRecoveryProvider(rung="live", fixtures=(live_a, live_b), target_urls=(url_a,))
        assert [f.fixture_id for f in provider.retrieve(_request(), _claim())] == ["fix-live-a"]


def test_p1_deserialization_enforces_rung_caps_and_attempt_links() -> None:
    with pytest.raises(InvestigationRecoveryError, match="secondary_quote allows evidence levels"):
        RecoveryAttempt(rung="secondary_quote", retrieval_method="secondary_quote", outcome="selected", availability="available", fixture_id="f1", evidence_id="ev1", evidence_level="E3")
    with pytest.raises(InvestigationRecoveryError, match="official_mirror allows evidence levels"):
        RecoveryAttempt(rung="official_mirror", retrieval_method="official_mirror", outcome="partial", availability="available", fixture_id="f1", evidence_id="ev1", evidence_level="E1")
    with pytest.raises(InvestigationRecoveryError, match="retrieval_method must be one of"):
        RecoveryAttempt(rung="live", retrieval_method="web_archive", outcome="selected", availability="available", fixture_id="f1", evidence_id="ev1", evidence_level="E3", is_original_source=True)

    good = _recover(_i2(), LIVE_URL)
    bad_ref = good.to_dict()
    bad_ref["attempts"][0]["evidence_id"] = "ev-missing"
    with pytest.raises(InvestigationRecoveryError, match="unknown evidence_id"):
        ClaimRecoveryResult.from_dict(bad_ref)
    bad_level = _recover(_i3(), LIVE_URL, AUDIT_URL).to_dict()
    next(a for a in bad_level["attempts"] if a["evidence_level"] == "E2")["evidence_level"] = "E1"
    with pytest.raises(InvestigationRecoveryError, match="does not match linked evidence"):
        ClaimRecoveryResult.from_dict(bad_level)
    dup_ev = good.to_dict()
    dup_ev["evidences"].append(dict(dup_ev["evidences"][0]))
    with pytest.raises(InvestigationRecoveryError, match="duplicate evidence_id"):
        ClaimRecoveryResult.from_dict(dup_ev)
    orphan = good.to_dict()
    orphan["attempts"][0]["evidence_id"] = ""
    with pytest.raises(InvestigationRecoveryError, match="requires linked evidence|has no backing attempt"):
        ClaimRecoveryResult.from_dict(orphan)
    bad_e4 = _recover(_i2(), LIVE_URL, reproductions=(ReproductionInput(ARTIFACT_DIGEST, ("snap-live-original",), "recompute"),)).to_dict()
    bad_e4["artifact_digests"] = []
    with pytest.raises(InvestigationRecoveryError, match="digest not in artifact_digests"):
        ClaimRecoveryResult.from_dict(bad_e4)
    bad_req = good.to_dict()
    bad_req["request"] = {}
    with pytest.raises(InvestigationRecoveryError):
        ClaimRecoveryResult.from_dict(bad_req)

    same_origin = _i2()
    ev_fake = Evidence(evidence_id="ev-same", claim_id="c-i3", level="E2", snapshot_ids=("snap-live-original", "snap-official-mirror"), independence="independent")
    def _skip(rung: str, method: str) -> RecoveryAttempt:
        return RecoveryAttempt(rung=rung, retrieval_method=method, outcome="skipped", availability="not_attempted")
    def _sel(fid: str, sid: str) -> RecoveryAttempt:
        return RecoveryAttempt(rung="secondary_quote", retrieval_method="secondary_quote", outcome="selected", availability="available", fixture_id=fid, snapshot_id=sid, evidence_id="ev-same", evidence_level="E2")
    fake_attempts = (
        _skip("live", "live_http"), _skip("official_mirror", "official_mirror"),
        _skip("index_cache", "rss_feed"), _skip("archive", "web_archive"),
        _sel("fix-live-original", "snap-live-original"), _sel("fix-official-mirror", "snap-official-mirror"),
        _skip("inference", "inference"), _skip("unresolved", "unresolved"),
    )
    with pytest.raises(InvestigationRecoveryError, match="same origin group"):
        ClaimRecoveryResult(
            claim=Claim(claim_id="c-i3", investigation_id="inv-i3", text="t", status="corroborated", evidence_ids=("ev-same",)),
            evidences=(ev_fake,), snapshots=(same_origin.get("fix-live-original").snapshot, same_origin.get("fix-official-mirror").snapshot),
            attempts=fake_attempts, evidence_level="E2", settled_rung="secondary_quote", target_urls=(LIVE_URL,), is_original_source=False,
            relations=tuple(r for r in same_origin.effective_relations() if {r.from_snapshot, r.to_snapshot} <= {"snap-live-original", "snap-official-mirror"}),
        )


def test_p1_batch_integrity_checks() -> None:
    batch = recover_request(_request(), (_claim(),), bundle=_i3(), target_urls_by_claim={"c-i3": (LEGACY_URL,)})
    with pytest.raises(InvestigationRecoveryError, match="duplicate snapshot_id"):
        replace(batch, snapshots=batch.snapshots * 2)
    dangling = SourceRelation(relation_id="rel-batch-dangling", from_snapshot="snap-rec-legacy-mirror", to_snapshot="snap-missing", relation="contradicts")
    with pytest.raises(InvestigationRecoveryError, match="unknown snapshot"):
        replace(batch, relations=batch.relations + (dangling,))
    with pytest.raises(InvestigationRecoveryError, match="missing child snapshot"):
        replace(batch, snapshots=(), relations=())
    other_req = replace(_request(), question="different?")
    child = replace(batch.results[0], request=other_req)
    with pytest.raises(InvestigationRecoveryError, match="request does not match"):
        replace(batch, results=(child,))


def test_p2_evidence_id_namespaces_and_full_digest() -> None:
    q1 = _synthetic_quote("fix-q1", "https://one.fixture.invalid/a")
    q2 = _synthetic_quote("fix-q2", "https://two.fixture.invalid/b", retrieved_at="2026-09-26T00:22:00Z")
    q_e2 = _synthetic_quote("fix-e2", "https://critique.fixture.invalid/c", retrieved_at="2026-09-26T00:25:00Z")
    contra = SourceRelation(
        relation_id="rel-e2-contra", from_snapshot=q_e2.snapshot.snapshot_id,
        to_snapshot=q1.snapshot.snapshot_id, relation="contradicts", independence="independent",
    )
    # q1+q2 form E2 while blocked q_e2 (fixture_id='fix-e2') mints standalone E1:
    # previously both used ev-c1-secondary_quote-e2 and collided.
    result = recover_claim(_claim("c1"), fixtures=(q1, q2, q_e2), relations=(contra,))
    assert result.claim.status == "unresolved"
    ids = [e.evidence_id for e in result.evidences]
    assert len(ids) == len(set(ids))
    assert "ev-c1-secondary_quote-fix-e2" in ids
    assert any(i.startswith("ev-c1-e2-") for i in ids)

    e4 = recover_claim(_claim("c1"), fixtures=(q1,), reproductions=(ReproductionInput(ARTIFACT_DIGEST, (q1.snapshot.snapshot_id,), "recompute"),))
    e4_ids = [e.evidence_id for e in e4.evidences if e.level == "E4"]
    assert len(e4_ids) == 1 and len(e4_ids[0]) <= 128
    assert ARTIFACT_DIGEST.split(":", 1)[1] in e4_ids[0]  # full 64-hex digest preserved


def test_p2_same_origin_non_representative_quote_is_skipped() -> None:
    q1 = _synthetic_quote("fix-q1", "https://one.fixture.invalid/a", retrieved_at="2026-09-26T00:20:00Z")
    q1_dup = _synthetic_quote("fix-q1-dup", "https://one.fixture.invalid/a-copy", retrieved_at="2026-09-26T00:21:00Z", canonical_url=q1.requested_url)
    q2 = _synthetic_quote("fix-q2", "https://two.fixture.invalid/b", retrieved_at="2026-09-26T00:22:00Z")
    result = recover_claim(_claim(), fixtures=(q1, q1_dup, q2))
    assert result.claim.status == "corroborated"
    e2 = next(e for e in result.evidences if e.level == "E2")
    assert e2.snapshot_ids == (q1.snapshot.snapshot_id, q2.snapshot.snapshot_id)
    dup_attempt = next(a for a in _attempts_for(result, "secondary_quote") if a.fixture_id == "fix-q1-dup")
    assert dup_attempt.outcome == "skipped"
    assert dup_attempt.evidence_id == ""
    assert dup_attempt.snapshot_id == q1_dup.snapshot.snapshot_id
    assert dup_attempt.detail == f"deduplicated_same_origin:{q1.snapshot.snapshot_id}"


def test_p2_provider_validation_limits_and_unloaded_payload_upgrade() -> None:
    bad_rung = _StaticProvider("bogus-rung", ())
    with pytest.raises(InvestigationRecoveryError, match="provider.rung"):
        recover_with_providers(_request(), _claim(), providers=(bad_rung,))
    bad_method = _StaticProvider("index_cache", ())
    bad_method.retrieval_method = "live_http"  # type: ignore[attr-defined]
    with pytest.raises(InvestigationRecoveryError, match="provider.retrieval_method"):
        recover_with_providers(_request(), _claim(), providers=(bad_method,))
    assert FixtureRecoveryProvider(rung="index_cache", fixtures=(), retrieval_method="search_index").retrieval_method == "search_index"

    live = _i2().get("fix-live-original")
    flood = _StaticProvider("live", [live] * 10_001)
    with pytest.raises(InvestigationRecoveryError, match="too many fixtures"):
        recover_with_providers(_request(), _claim(), providers=(flood,))

    # Unloaded manifest fixture + provider returning verified payload with same metadata.
    unloaded = parse_fixture_bundle(GOLDEN_I2.read_bytes()).get("fix-live-original")
    assert not unloaded.has_verified_payload
    upgraded = recover_with_providers(
        _request(), _claim(), fixtures=(unloaded,), providers=(_StaticProvider("live", (live,)),),
    )
    assert upgraded.claim.status == "verified"
    assert upgraded.is_original_source is True


def test_p2_round_trip_size_cap_is_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _recover(_i3(), LEGACY_URL)
    batch = recover_request(_request(), (_claim(),), bundle=_i3())
    monkeypatch.setattr(models_mod, "MAX_RECOVERY_PAYLOAD_BYTES", 256)
    with pytest.raises(InvestigationRecoveryError, match="round-trip limit"):
        result.to_canonical_bytes()
    with pytest.raises(InvestigationRecoveryError, match="round-trip limit"):
        batch.to_canonical_bytes()
    with pytest.raises(InvestigationRecoveryError, match="size limit"):
        ClaimRecoveryResult.from_canonical_bytes(b" " * 257)


def test_p2_earliest_snapshot_key_orders_groups_chronologically() -> None:
    q_late = _synthetic_quote("fix-a-late", "https://late.fixture.invalid/a", retrieved_at="2026-09-26T05:00:00Z")
    q_early = _synthetic_quote("fix-z-early", "https://early.fixture.invalid/b", retrieved_at="2026-09-26T01:00:00Z")
    assert recovery_mod._earliest_snapshot_key((q_late, q_early)) == ("2026-09-26T01:00:00Z", "snap-z-early")
    result = recover_claim(_claim(), fixtures=(q_late, q_early))
    e2 = next(e for e in result.evidences if e.level == "E2")
    assert e2.snapshot_ids == ("snap-z-early", "snap-a-late")


# ---------------------------------------------------------------------------
# Adversarial review round 3 regressions (#1460): deserialization & provider
# ---------------------------------------------------------------------------


def test_r3_cross_rung_snapshot_claim_and_live_impersonation_blocked() -> None:
    mirror_result = _recover(_i3(), LEGACY_URL)
    mirror_ev = mirror_result.evidences[0]
    mirror_sid = mirror_result.snapshots[0].snapshot_id
    forged_live = RecoveryAttempt(
        rung="live", retrieval_method="live_http", outcome="selected",
        availability="available", fixture_id="fix-rec-legacy-mirror",
        snapshot_id=mirror_sid, evidence_id=mirror_ev.evidence_id,
        evidence_level="E3", http_status=200, is_original_source=True,
        detail="forged live claim over mirror snapshot",
    )
    with pytest.raises(InvestigationRecoveryError, match="must not appear in any mirror/archive/index/quote"):
        replace(mirror_result, attempts=(forged_live, *mirror_result.attempts), is_original_source=True)
    with pytest.raises(InvestigationRecoveryError, match="claimed by multiple rungs"):
        replace(mirror_result, attempts=(replace(forged_live, is_original_source=False), *mirror_result.attempts))

    # A live snapshot must never appear even in a non-live skipped/dedup attempt.
    live_result = _recover(_i2(), LIVE_URL)
    fake_quote_attempts = tuple(
        RecoveryAttempt(
            rung="secondary_quote", retrieval_method="secondary_quote", outcome="skipped",
            availability="available", fixture_id="fix-fake-dup", snapshot_id="snap-live-original",
            detail="deduplicated_same_origin:snap-live-original",
        ) if a.rung == "secondary_quote" else a
        for a in live_result.attempts
    )
    with pytest.raises(InvestigationRecoveryError, match="must not appear in any mirror/archive/index/quote"):
        replace(live_result, attempts=fake_quote_attempts)


def test_r3_settled_rung_availability_snapshot_and_full_coverage() -> None:
    mirror_result = _recover(_i3(), LEGACY_URL)
    with pytest.raises(InvestigationRecoveryError, match="reproduction requires E4"):
        replace(mirror_result, settled_rung=REPRODUCTION_RUNG)
    with pytest.raises(InvestigationRecoveryError, match="settled_rung=live requires"):
        replace(mirror_result, settled_rung="live")
    with pytest.raises(InvestigationRecoveryError, match="unresolved requires unresolved claim"):
        replace(mirror_result, settled_rung="unresolved")

    with pytest.raises(InvestigationRecoveryError, match="requires availability in"):
        RecoveryAttempt(rung="index_cache", retrieval_method="rss_feed", outcome="partial", availability="available", fixture_id="f1", snapshot_id="s1", evidence_id="ev1", evidence_level="E1")
    with pytest.raises(InvestigationRecoveryError, match="requires a snapshot_id"):
        RecoveryAttempt(rung="archive", retrieval_method="web_archive", outcome="selected", availability="available", fixture_id="f1", evidence_id="ev1", evidence_level="E3")

    # Deleting E2's second representative attempt must fail full snapshot coverage.
    e2_result = _recover(_i3(), LIVE_URL, AUDIT_URL)
    e2_attempts = [a for a in e2_result.attempts if a.evidence_level == "E2"]
    assert len(e2_attempts) == 2
    dropped_sid = e2_attempts[1].snapshot_id
    thinned = tuple(a for a in e2_result.attempts if a is not e2_attempts[1])
    with pytest.raises(InvestigationRecoveryError, match="lack backing attempts"):
        replace(e2_result, attempts=thinned)
    assert dropped_sid in e2_result.evidences[-1].snapshot_ids


def test_r3_fixture_provider_filters_dangling_relations() -> None:
    q_a = _synthetic_quote("fix-qa", "https://a.fixture.invalid/q")
    q_b = _synthetic_quote("fix-qb", "https://b.fixture.invalid/q")
    rel = SourceRelation(
        relation_id="rel-qa-qb", from_snapshot=q_a.snapshot.snapshot_id,
        to_snapshot=q_b.snapshot.snapshot_id, relation="corroborates", independence="independent",
    )
    scoped = FixtureRecoveryProvider(rung="secondary_quote", fixtures=(q_a, q_b), target_urls=(q_a.requested_url,), relations=(rel,))
    returned = scoped.retrieve(_request(), _claim())
    assert isinstance(returned, tuple) and [f.fixture_id for f in returned] == ["fix-qa"]
    result = recover_with_providers(_request(), _claim(), providers=(scoped,))
    assert result.claim.status == "unverified"  # owned out-of-scope q_b relation omitted
    both = FixtureRecoveryProvider(rung="secondary_quote", fixtures=(q_a, q_b), target_urls=(q_a.requested_url, q_b.requested_url), relations=(rel,)).retrieve(_request(), _claim())
    assert isinstance(both, ProviderRetrieval) and both.relations == (rel,)


def test_r3_inference_provider_rejected() -> None:
    assert "inference" not in recovery_mod.PROVIDER_RUNGS
    with pytest.raises(InvestigationRecoveryError, match="provider.rung"):
        recover_with_providers(_request(), _claim(), providers=(_StaticProvider("inference", ()),))
    with pytest.raises(InvestigationRecoveryError, match="rung must be one of"):
        FixtureRecoveryProvider(rung="inference", fixtures=())


def test_r4_fixture_provider_preserves_external_endpoint_relations() -> None:
    i2 = _i2()
    live = i2.get("fix-live-original")
    contra, rel = _contra_quote()
    quote_provider = FixtureRecoveryProvider(rung="secondary_quote", fixtures=(contra,), relations=(rel,))
    live_provider = FixtureRecoveryProvider(rung="live", fixtures=(live,))
    # 1) Live supplied via fixtures= with target_urls left empty -> relation kept.
    unscoped = recover_with_providers(_request(), _claim(), providers=(quote_provider,), fixtures=(live,))
    assert unscoped.claim.status == "unresolved"
    assert any(r.relation_id == rel.relation_id for r in unscoped.relations)
    # 2) Live supplied by another provider with both URLs in target_urls -> unresolved.
    scoped = recover_with_providers(_request(), _claim(), providers=(live_provider, quote_provider), target_urls=(LIVE_URL, CONTRA_URL))
    assert scoped.claim.status == "unresolved"
    assert any(r.relation_id == rel.relation_id for r in scoped.relations)
    # 3) External endpoint absent entirely -> fail-closed on dangling relation.
    with pytest.raises(InvestigationRecoveryError, match="unknown snapshot"):
        recover_with_providers(_request(), _claim(), providers=(quote_provider,))
    # 4) Contra owned by the same provider but filtered out by target_urls -> omitted.
    same_owner = FixtureRecoveryProvider(rung="secondary_quote", fixtures=(contra,), target_urls=(LIVE_URL,), relations=(rel,))
    filtered = recover_with_providers(_request(), _claim(), providers=(live_provider, same_owner), target_urls=(LIVE_URL,))
    assert filtered.claim.status == "verified"
    assert all(r.relation_id != rel.relation_id for r in filtered.relations)


# ---------------------------------------------------------------------------
# Adversarial review round 4: shared relation dedup + scoped union pruning
# ---------------------------------------------------------------------------


def test_r5_shared_identical_relations_dedup_and_conflict_rejected() -> None:
    i2 = _i2()
    contra, rel = _contra_quote()
    live_env = _StaticProvider("live", ProviderRetrieval((i2.get("fix-live-original"),), (rel,)))
    quote_env = _StaticProvider("secondary_quote", ProviderRetrieval((contra,), (rel,)))
    result = recover_with_providers(_request(), _claim(), providers=(live_env, quote_env), target_urls=(LIVE_URL, CONTRA_URL))
    assert result.claim.status == "unresolved"
    assert [r.relation_id for r in result.relations].count(rel.relation_id) == 1
    top = recover_with_providers(_request(), _claim(), providers=(live_env, quote_env), relations=(rel, rel), target_urls=(LIVE_URL, CONTRA_URL))
    assert top.claim.status == "unresolved"
    conflicting = replace(rel, note="different provenance note")
    with pytest.raises(InvestigationRecoveryError, match="conflicting relation_id"):
        recover_with_providers(_request(), _claim(), providers=(live_env, _StaticProvider("secondary_quote", ProviderRetrieval((contra,), (conflicting,)))), target_urls=(LIVE_URL, CONTRA_URL))
    with pytest.raises(InvestigationRecoveryError, match="conflicting relation_id"):
        recover_with_providers(_request(), _claim(), relations=(rel, conflicting))


def test_r5_split_bundle_with_shared_relations_and_target_scope() -> None:
    i3 = _i3()
    providers = tuple(
        FixtureRecoveryProvider(rung=rung, fixtures=i3.by_category(cat), target_urls=(LIVE_URL,), relations=i3.relations)
        for rung, cat in (("official_mirror", "official_mirror"), ("archive", "archive_snapshot"), ("secondary_quote", "secondary_quotation"), ("unresolved", "unresolved_source"))
    )
    result = recover_with_providers(_request(), _claim(), providers=providers, target_urls=(LIVE_URL,))
    assert result.claim.status in {"verified", "corroborated", "unverified"}
    sids = {s.snapshot_id for s in result.snapshots}
    assert all(r.from_snapshot in sids and r.to_snapshot in sids for r in result.relations)


def test_r5_top_level_dangling_relation_still_fails_closed() -> None:
    dangling = SourceRelation(
        relation_id="rel-top-dangling", from_snapshot="snap-live-original",
        to_snapshot="snap-never-provided", relation="contradicts",
    )
    with pytest.raises(InvestigationRecoveryError, match="unknown snapshot"):
        recover_with_providers(_request(), _claim(), providers=(FixtureRecoveryProvider(rung="live", fixtures=(_i2().get("fix-live-original"),)),), relations=(dangling,), target_urls=(LIVE_URL,))
