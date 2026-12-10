"""Investigation Mode I7 golden-set acceptance, QA, and operator guide tests (#1464).

Locks 20/20 golden cases (5 live / 5 deleted-archive / 3 duplicated / 3
contradictory / 2 insufficient / 2 unresolved), 100% citation validity,
zero original-source mislabels, zero unsupported affirmative conclusions,
cross-PYTHONHASHSEED determinism, offline-only execution, fail-closed QA
auditors, and the operator runbook's fixed CLI commands.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest

from trustforge.investigation_cli import (
    ClaimTarget,
    InvestigationSpec,
    build_report,
    build_request_and_claims,
)
from trustforge.investigation_fixtures import FixtureBundle, load_fixture_bundle, sha256_digest
from trustforge.investigation_golden_qa import (
    CATEGORY_TARGETS,
    GOLDEN_SET_SCHEMA,
    MIN_CITATION_VALIDITY,
    QA_JSON_FILENAME,
    QA_MARKDOWN_FILENAME,
    GoldenCase,
    GoldenSetManifest,
    InvestigationGoldenQAError,
    _execute_case,
    audit_citations,
    audit_original_source_mislabels,
    audit_timeline_closure,
    audit_unsupported_affirmatives,
    compute_golden_set_digest,
    load_golden_manifest,
    main as qa_main,
    render_qa_markdown,
    run_golden_qa,
    write_qa_evidence,
)
from trustforge.investigation_recovery import (
    InferenceInput,
    ReproductionInput,
    recover_request,
    recover_with_providers,
)
from trustforge.investigation_report import build_report_from_recovery
from trustforge.investigation_report_models import UNKNOWN_REASONS, UnknownItem
from trustforge.safe_fs import write_atomic

ROOT = pathlib.Path(__file__).resolve().parents[1]
FIXTURE_DIR = ROOT / "tests" / "fixtures" / "investigation"
GOLDEN_MANIFEST = FIXTURE_DIR / "golden_set_v1" / "manifest.json"
SRC_QA = ROOT / "src" / "trustforge" / "investigation_golden_qa.py"
SRC_AUDIT = ROOT / "src" / "trustforge" / "investigation_golden_audit.py"
SCRIPT_QA = ROOT / "scripts" / "run_investigation_golden_qa.py"
OPERATOR_GUIDE = ROOT / "docs" / "runbooks" / "INVESTIGATION-MODE-OPERATOR-GUIDE.md"
I3_BUNDLE = FIXTURE_DIR / "recovery_fixtures_v1.json"
AS_OF = "2026-12-11T01:00:00Z"

EXPECTED_CASE_IDS = (
    "live-01", "live-02", "live-03", "live-04", "live-05",
    "arch-01", "arch-02", "arch-03", "arch-04", "arch-05",
    "dup-01", "dup-02", "dup-03",
    "contra-01", "contra-02", "contra-03",
    "insuf-01", "insuf-02",
    "unres-01", "unres-02",
)


def _subprocess_env(**extra: str) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": f"{ROOT / 'src'}:{ROOT}",
        "PYTHONHASHSEED": "0",
    }
    env.update(extra)
    return env


def _run_py(*args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *args], cwd=str(ROOT), env=_subprocess_env(**(env_extra or {})),
        capture_output=True, text=True, timeout=90,
    )


def _load_case(manifest, case_id: str):
    return next(c for c in manifest.cases if c.case_id == case_id)


def _raw_manifest() -> dict:
    return json.loads(GOLDEN_MANIFEST.read_text(encoding="utf-8"))


def _tl_doc(doc, timeline):
    return SimpleNamespace(claims=doc.claims, timeline=tuple(timeline), effective_relations=doc.effective_relations, as_of=doc.as_of, groups=doc.groups)


def _audit(claim, bundle, fx_map, expected, *, doc=None, **kw):
    kw.setdefault("as_of", AS_OF)
    if doc is not None:
        kw.setdefault("timeline_by_sid", {t.snapshot_id: t for t in doc.timeline})
    return audit_citations(claim, bundle=bundle, fixture_by_sid=fx_map, expected=expected, **kw)


# ---------------------------------------------------------------------------
# Golden-set structure and 20/20 acceptance gates
# ---------------------------------------------------------------------------


def test_manifest_exact_twenty_case_distribution_and_isolated_bundles() -> None:
    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    assert GOLDEN_SET_SCHEMA == "trustforge.investigation.golden_set/v1"
    assert tuple(c.case_id for c in manifest.cases) == EXPECTED_CASE_IDS
    counts = {cat: sum(1 for c in manifest.cases if c.category == cat) for cat in CATEGORY_TARGETS}
    assert counts == {"live_source": 5, "deleted_archive_source": 5, "duplicated_coverage": 3,
                      "contradictory": 3, "insufficient_evidence": 2, "unresolved": 2}
    bundles = [c.bundle for c in manifest.cases if c.bundle is not None]
    assert len(bundles) == len(set(bundles)) == 19
    assert _load_case(manifest, "unres-01").bundle is None
    assert compute_golden_set_digest({c.case_id: c.expected["report_digest"] for c in manifest.cases}) == manifest.golden_set_digest


def test_golden_qa_twenty_of_twenty_pass_and_acceptance_gates() -> None:
    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    report = run_golden_qa(manifest)
    assert report.passed is True, [c.failures for c in report.cases if not c.passed]
    assert (report.total_cases, report.passed_cases, report.failed_cases) == (20, 20, 0)
    assert report.citation_validity == 1.0 >= MIN_CITATION_VALIDITY
    assert (report.citations_valid, report.citations_total) == (32, 32)
    assert report.original_source_mislabels == 0
    assert report.unsupported_affirmative_conclusions == 0
    assert all(report.gates.values()) and len(report.gates) == 6
    assert report.golden_set_digest == manifest.golden_set_digest
    assert all(r.latency_ms >= 0.0 for r in report.cases)

    by_id = {c.case_id: c for c in report.cases}
    for cid in ("live-01", "live-02", "live-03", "live-04", "live-05"):
        assert (by_id[cid].status, by_id[cid].evidence_level) == ("verified", "E3" if cid != "live-05" else "E4")
        assert by_id[cid].is_original_source is True
    for cid in ("arch-01", "arch-02", "arch-04", "arch-05"):
        assert (by_id[cid].status, by_id[cid].evidence_level) == ("verified", "E3")
        assert by_id[cid].is_original_source is False
    assert (by_id["arch-03"].status, by_id["arch-03"].evidence_level) == ("unverified", "E1")
    assert by_id["dup-01"].group_summary["same_origin_copy_count"] >= 1
    assert by_id["dup-02"].group_summary["same_origin_copy_count"] >= 1
    assert by_id["dup-03"].group_summary["same_origin_copy_count"] >= 1
    assert by_id["dup-03"].status == "unverified" and by_id["dup-03"].conclusion_affirmative is False
    for cid in ("contra-01", "contra-02", "contra-03"):
        assert by_id[cid].status == "unresolved" and by_id[cid].exit_code == 3
        assert "unresolved_contradiction" in by_id[cid].unknown_reasons
    for cid in ("insuf-01", "insuf-02"):
        assert by_id[cid].status == "unverified" and by_id[cid].conclusion_affirmative is False
    for cid in ("unres-01", "unres-02"):
        assert by_id[cid].status == "unresolved" and by_id[cid].conclusion_affirmative is False

    # Timeline narrowing: Python API E4 case excludes an unrelated bundle fixture,
    # while arch-04 retains skipped toolbar archive in same-origin closure only.
    live05 = _load_case(manifest, "live-05")
    assert len(load_fixture_bundle(manifest.resolve_bundle(live05)).fixtures) == 2
    assert live05.expected["expected_timeline"] == ["snap-g-live05-origin"]
    arch04 = _load_case(manifest, "arch-04")
    assert arch04.expected["expected_timeline"] == ["snap-g-arch04-mirror", "snap-g-arch04-toolbar"]
    assert arch04.expected["group_summary"]["article_count"] == 1

    # Canonical QA comparison bytes exclude volatile latency and stay identical across runs.
    assert report.to_canonical_bytes() == run_golden_qa(manifest).to_canonical_bytes()


def test_qa_markdown_and_json_evidence_cover_every_category_and_case(tmp_path: pathlib.Path) -> None:
    report = run_golden_qa(load_golden_manifest(GOLDEN_MANIFEST))
    json_path, md_path = write_qa_evidence(report, tmp_path / "qa")
    assert json_path.name == QA_JSON_FILENAME and md_path.name == QA_MARKDOWN_FILENAME
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["passed"] is True and payload["passed_cases"] == 20
    assert len(payload["category_summaries"]) == 6 and len(payload["cases"]) == 20
    assert payload["latency_ms"]["max"] >= payload["latency_ms"]["mean"] > 0

    md = md_path.read_text(encoding="utf-8")
    assert md == render_qa_markdown(report)
    for summary in report.category_summaries:
        assert f"`{summary.category}` | {summary.passed}/{summary.total}" in md
    for case in report.cases:
        assert f"`{case.case_id}`" in md and f"### {case.case_id} —" in md
    for gate in report.gates:
        assert f"| `{gate}` | PASS |" in md
    assert "Citation validity**: 100.00% (32/32" in md


# ---------------------------------------------------------------------------
# Reproducibility: cross-PYTHONHASHSEED, CLI script, and offline guarantee
# ---------------------------------------------------------------------------


@pytest.mark.subprocess
def test_golden_qa_deterministic_across_pythonhashseed() -> None:
    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    expected_lines = [f"{c.case_id} {c.expected['report_digest']}" for c in manifest.cases]
    expected_lines.append(f"golden_set_digest {manifest.golden_set_digest}")
    outputs: list[str] = []
    for seed in ("0", "1", "42", "random"):
        res = _run_py(str(SCRIPT_QA), "--print-digests", "--quiet", env_extra={"PYTHONHASHSEED": seed})
        assert res.returncode == 0, res.stderr
        outputs.append(res.stdout)
    assert len(set(outputs)) == 1
    assert outputs[0].splitlines() == expected_lines


@pytest.mark.subprocess
def test_qa_script_cli_writes_evidence_and_maps_input_errors(tmp_path: pathlib.Path) -> None:
    out_dir = tmp_path / "evidence"
    ok = _run_py(str(SCRIPT_QA), "--out", str(out_dir))
    assert ok.returncode == 0, ok.stderr
    assert "PASS (20/20 cases)" in ok.stdout
    assert (out_dir / QA_JSON_FILENAME).is_file() and (out_dir / QA_MARKDOWN_FILENAME).is_file()

    missing = _run_py(str(SCRIPT_QA), "--golden-set", str(tmp_path / "missing.json"))
    assert missing.returncode == 2 and "error:" in missing.stderr


@pytest.mark.subprocess
def test_golden_qa_runs_offline_with_network_calls_blocked() -> None:
    code = (
        "import socket, urllib.request\n"
        "def _blocked(*a, **k): raise AssertionError('network access attempted')\n"
        "socket.socket.connect = _blocked\n"
        "socket.create_connection = _blocked\n"
        "socket.getaddrinfo = _blocked\n"
        "urllib.request.urlopen = _blocked\n"
        "from trustforge.investigation_golden_qa import load_golden_manifest, run_golden_qa\n"
        f"report = run_golden_qa(load_golden_manifest({str(GOLDEN_MANIFEST)!r}))\n"
        "assert report.passed and report.citation_validity == 1.0, report.to_dict()\n"
        "print('OFFLINE_OK', report.passed_cases, report.citations_total)\n"
    )
    res = _run_py("-c", code)
    assert res.returncode == 0, res.stderr
    assert "OFFLINE_OK 20 32" in res.stdout


def test_module_has_no_network_imports_and_platform_ownership() -> None:
    text = SRC_QA.read_text(encoding="utf-8")
    for banned in ("socket", "urllib", "requests", "httpx", "aiohttp", "http.client", "ssl", "boto3"):
        assert f"import {banned}" not in text and f"from {banned}" not in text

    spec = importlib.util.spec_from_file_location("build_package_inventory_i7", ROOT / "scripts" / "build_package_inventory.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    rules = mod._rules(mod.load_manifest(ROOT / "qa" / "package-ownership.json"))
    assert mod.classify("src/trustforge/investigation_golden_qa.py", rules)[0] == "platform"
    assert "platform" in mod.classify_test("tests/test_investigation_golden_qa.py", rules)[0]


# ---------------------------------------------------------------------------
# Python API boundaries: all providers failing, E0 inference, E4-only reproduction
# ---------------------------------------------------------------------------


class _FailingProvider:
    def __init__(self, rung: str) -> None:
        self.rung = rung
        self.name = f"down-{rung}"

    def retrieve(self, request, claim):
        raise RuntimeError(f"upstream {self.rung} unavailable")


def test_all_providers_failing_yield_unresolved_with_provider_exception() -> None:
    from trustforge.investigation_recovery import PROVIDER_RUNGS

    spec = InvestigationSpec(claims=("Aurora unannounced upgrade exists.",), as_of=AS_OF)
    req, claims, _ = build_request_and_claims(spec, as_of=AS_OF)
    result = recover_with_providers(
        req, claims[0], providers=tuple(_FailingProvider(r) for r in PROVIDER_RUNGS), generated_at=AS_OF
    )
    assert result.claim.status == "unresolved" and result.evidence_level == ""
    assert result.evidences == ()
    errors = [a for a in result.attempts if a.outcome == "error"]
    assert len(errors) == 6
    assert all(a.failure_reason == "provider_exception" for a in errors)
    assert all(a.failures[0].provider == f"down-{a.rung}" for a in errors)


def test_e4_reproduction_only_settles_reproduction_and_never_marks_original(tmp_path: pathlib.Path) -> None:
    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    case = _load_case(manifest, "insuf-01")
    bundle = load_fixture_bundle(manifest.resolve_bundle(case))
    snap = bundle.fixtures[0].snapshot
    assert snap is not None
    spec = InvestigationSpec(claims=("Aurora v2.4 activates on 2026-10-15.",), target_urls=(bundle.fixtures[0].requested_url,), as_of=AS_OF)
    req, claims, targets = build_request_and_claims(spec, as_of=AS_OF)
    artifact = sha256_digest(b"independent-replay-of-aurora-v24-telemetry")
    batch = recover_request(
        req, claims, bundle=bundle, target_urls_by_claim=targets,
        reproductions_by_claim={claims[0].claim_id: (ReproductionInput(
            reproduced_from=artifact, snapshot_ids=(snap.snapshot_id,),
            note="Independently recomputed validator activation Merkle proof from raw telemetry.",
        ),)},
        generated_at=AS_OF,
    )
    doc = build_report_from_recovery(batch, report_id="rep-golden-e4-only", as_of=AS_OF, fixtures=bundle.fixtures)
    claim = doc.claims[0]
    assert (claim.status, claim.evidence_level) == ("verified", "E4")
    assert claim.recovery is not None and claim.recovery.settled_rung == "reproduction"
    assert claim.recovery.is_original_source is False
    assert all(not ev.is_original_source for ev in claim.evidences)
    assert all(not entry.is_original_source for entry in doc.timeline)
    fixture_by_sid = {f.snapshot.snapshot_id: f for f in bundle.fixtures if f.snapshot is not None}
    assert audit_original_source_mislabels(doc, fixture_by_sid) == (0, ())
    assert audit_unsupported_affirmatives(doc, fixture_by_sid) == (0, ())

    # E0 inference on an empty bundle is unverified and never affirmative.
    empty = FixtureBundle(bundle_id="bundle-empty-e0", description="empty", created_at=AS_OF, fixtures=())
    batch_e0 = recover_request(
        req, claims, bundle=empty, target_urls_by_claim=targets,
        inferences={claims[0].claim_id: InferenceInput(rationale="Cadence extrapolation only; no source.")},
        generated_at=AS_OF,
    )
    doc_e0 = build_report_from_recovery(batch_e0, report_id="rep-golden-e0-only", as_of=AS_OF, fixtures=())
    assert (doc_e0.claims[0].status, doc_e0.claims[0].evidence_level) == ("unverified", "E0")
    assert doc_e0.claims[0].conclusion.is_affirmative is False
    assert audit_unsupported_affirmatives(doc_e0, {}) == (0, ())


# ---------------------------------------------------------------------------
# I6 claim–URL binding, timeline narrowing, and atomic export alignment
# ---------------------------------------------------------------------------


@pytest.mark.subprocess
def test_multi_claim_interleaved_cli_and_unbound_claim_isolation(tmp_path: pathlib.Path) -> None:
    legacy_url = "https://aurora.fixture.invalid/announcements/2026-08-01-legacy-notice"
    draft_url = "https://aurora.fixture.invalid/announcements/2026-09-10-draft"
    critique_url = "https://critique.fixture.invalid/articles/aurora-draft-nov"
    out = tmp_path / "multi"
    res = _run_py(
        "-m", "trustforge.cli", "investigate",
        "--claim", "Aurora draft schedule activates on 2026-10-15.",
        "--url", draft_url, "--url", critique_url,
        "--claim", "Aurora Protocol legacy v1.9 maintenance window starts on 2026-08-15T02:00:00Z.",
        "--url", legacy_url,
        "--claim", "Unbound claim without any URL.",
        "--fixtures", str(I3_BUNDLE), "--as-of", AS_OF,
        "--fail-on-unresolved", "--out", str(out),
    )
    assert res.returncode == 3, res.stderr
    doc = json.loads((out / "investigation_report.json").read_text(encoding="utf-8"))
    by_text = {c["text"]: c for c in doc["claims"]}
    assert by_text["Aurora draft schedule activates on 2026-10-15."]["status"] == "unresolved"
    assert by_text["Aurora Protocol legacy v1.9 maintenance window starts on 2026-08-15T02:00:00Z."]["status"] == "verified"
    unbound = by_text["Unbound claim without any URL."]
    assert unbound["status"] == "unresolved" and unbound["evidences"] == []
    assert unbound["recovery"]["target_urls"] == []
    assert {t["snapshot_id"] for t in doc["timeline"]} == {
        "snap-rec-draft-search", "snap-rec-draft-quote-a", "snap-rec-draft-quote-b",
        "snap-rec-legacy-mirror", "snap-rec-legacy-archive",
    }

    leading = _run_py("-m", "trustforge.cli", "investigate", "--url", legacy_url, "--claim", "A")
    assert leading.returncode == 2 and "before the first --claim" in leading.stderr

    # Trailing --url binds only to claim B; claim A stays unbound (exit 0, not broadcast).
    trailing_out = tmp_path / "trailing"
    trailing = _run_py(
        "-m", "trustforge.cli", "investigate", "--claim", "A", "--claim", "B",
        "--url", legacy_url, "--fixtures", str(I3_BUNDLE), "--as-of", AS_OF, "--out", str(trailing_out),
    )
    assert trailing.returncode == 0, trailing.stderr
    tdoc = json.loads((trailing_out / "investigation_report.json").read_text(encoding="utf-8"))
    tby = {c["text"]: c for c in tdoc["claims"]}
    assert tby["A"]["status"] == "unresolved" and tby["A"]["recovery"]["target_urls"] == []
    assert tby["B"]["status"] == "verified" and tby["B"]["recovery"]["target_urls"] == [legacy_url]

    from trustforge.investigation_cli import InvestigationInputError
    with pytest.raises(InvestigationInputError, match="explicit per-claim URL bindings"):
        InvestigationSpec(claims=("A", "B"), target_urls=(legacy_url,))


def test_contradiction_scope_requires_all_contradicting_urls_bound() -> None:
    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    case = _load_case(manifest, "contra-02")
    bundle = load_fixture_bundle(manifest.resolve_bundle(case))
    live_url, critique_url = case.spec["target_urls"]
    only_live = build_report(
        InvestigationSpec(cases=(ClaimTarget(text=case.spec["claims"][0], target_urls=(live_url,)),), as_of=AS_OF),
        bundle=bundle,
    )
    assert only_live.claims[0].status == "verified"
    both = build_report(
        InvestigationSpec(cases=(ClaimTarget(text=case.spec["claims"][0], target_urls=(live_url, critique_url)),), as_of=AS_OF),
        bundle=bundle,
    )
    assert both.claims[0].status == "unresolved"
    assert audit_timeline_closure(both, bundle, (live_url, critique_url)) == ()


# ---------------------------------------------------------------------------
# Adversarial QA auditor checks: tampering must fail closed
# ---------------------------------------------------------------------------


def test_audit_citations_detects_missing_bundle_out_of_scope_and_dropped_required() -> None:
    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    case = _load_case(manifest, "live-01")
    bundle = load_fixture_bundle(manifest.resolve_bundle(case))
    doc = build_report(case.build_spec(bundle_path=manifest.resolve_bundle(case), as_of=AS_OF, out_dir=pathlib.Path("unused")), bundle=bundle)
    claim = doc.claims[0]
    fixture_by_sid = {f.snapshot.snapshot_id: f for f in bundle.fixtures if f.snapshot is not None}

    missing = _audit(claim, FixtureBundle(bundle_id="b-empty", description="e", created_at=AS_OF, fixtures=()), {}, case.expected)
    assert missing and all(not c.valid and not c.exists_in_bundle for c in missing)

    out_of_scope = replace(claim, recovery=replace(claim.recovery, target_urls=("https://unrelated.fixture.invalid/x",)))
    scoped = _audit(out_of_scope, bundle, fixture_by_sid, case.expected)
    assert any("citation_outside_target_url_scope" in c.failures for c in scoped)

    entry = doc.timeline[0]
    tampered_timeline = {entry.snapshot_id: replace(entry, content_hash="sha256:" + "0" * 64)}
    tl_bad = _audit(claim, bundle, fixture_by_sid, case.expected, timeline_by_sid=tampered_timeline)
    assert any("timeline_hash_or_group_mismatch" in c.failures and not c.valid for c in tl_bad)
    tl_missing = _audit(claim, bundle, fixture_by_sid, case.expected, timeline_by_sid={})
    assert any("snapshot_missing_from_timeline" in c.failures and not c.valid for c in tl_missing)
    assert all(c.exists_in_bundle and not c.exists_in_timeline for c in tl_missing)

    extra_req = {
        **case.expected,
        "required_citations": (*case.expected["required_citations"], {
            "snapshot_id": "snap-g-live01-dropped", "uri": "https://aurora.fixture.invalid/dropped",
            "captured_at": "2026-12-11T00:01:00Z", "stance": "supporting",
            "is_original_source": False, "excerpt_contains": ["dropped"],
        }),
    }
    dropped = _audit(claim, bundle, fixture_by_sid, extra_req)
    assert any("required_citation_not_cited_by_claim" in c.failures for c in dropped)


def test_audit_original_source_mislabels_and_unsupported_affirmatives_catch_tampering() -> None:
    manifest = load_golden_manifest(GOLDEN_MANIFEST)

    def _doc(case_id: str):
        case = _load_case(manifest, case_id)
        bundle_path = manifest.resolve_bundle(case)
        bundle = load_fixture_bundle(bundle_path) if bundle_path is not None else None
        spec = case.build_spec(bundle_path=bundle_path, as_of=AS_OF, out_dir=pathlib.Path("unused"))
        doc = build_report(spec, bundle=bundle)
        fx_map = {f.snapshot.snapshot_id: f for f in bundle.fixtures if f.snapshot is not None} if bundle else {}
        return doc, fx_map

    # Mirror E3 must never be marked as original on evidence, attempt, recovery, or timeline.
    arch_doc, arch_fx = _doc("arch-01")
    assert audit_original_source_mislabels(arch_doc, arch_fx) == (0, ())
    claim = arch_doc.claims[0]
    bad_ev = replace(claim.evidences[0], is_original_source=True)
    bad_att = replace(claim.recovery.attempts[1], is_original_source=True)
    tampered_claim = replace(
        claim, evidences=(bad_ev, *claim.evidences[1:]),
        recovery=replace(claim.recovery, is_original_source=True, attempts=(claim.recovery.attempts[0], bad_att, *claim.recovery.attempts[2:])),
    )
    bad_entry = replace(arch_doc.timeline[0], category="unknown", is_original_source=True)
    bad_timeline = tuple(bad_entry if t.snapshot_id == bad_entry.snapshot_id else t for t in arch_doc.timeline)
    tampered_doc = replace(arch_doc, claims=(tampered_claim,), timeline=bad_timeline)
    count, details = audit_original_source_mislabels(tampered_doc, arch_fx)
    assert count == 4 and len(details) == 4

    # No-evidence / E0 / below-threshold claims must never emit affirmative conclusions.
    # I5 DTO constructors already block these states; exercise the QA auditor directly
    # on tampered in-memory shapes to prove defense-in-depth detection.
    no_ev = SimpleNamespace(
        claim_id="claim-no-ev", status="verified", evidence_level="",
        conclusion=SimpleNamespace(is_affirmative=True, headline="Verified"),
        has_sourced_evidence=False, unknowns=(SimpleNamespace(reason="no_evidence"),),
        evidences=(), group_summary={"contradicting_group_count": 0, "independent_group_count": 0},
    )
    assert audit_unsupported_affirmatives(SimpleNamespace(claims=(no_ev,)), {})[0] == 1

    e0_only = SimpleNamespace(
        claim_id="claim-e0", status="corroborated", evidence_level="E0",
        conclusion=SimpleNamespace(is_affirmative=True, headline="Corroborated"),
        has_sourced_evidence=True, unknowns=(),
        evidences=(SimpleNamespace(is_linked=True, is_sourced=False, snapshot_ids=()),),
        group_summary={"contradicting_group_count": 0, "independent_group_count": 2},
    )
    assert audit_unsupported_affirmatives(SimpleNamespace(claims=(e0_only,)), {})[0] == 1

    dup_doc, dup_fx = _doc("dup-01")
    dclaim = dup_doc.claims[0]
    assert audit_unsupported_affirmatives(dup_doc, dup_fx) == (0, ())
    low_group = SimpleNamespace(
        claim_id=dclaim.claim_id, status="corroborated", evidence_level="E2",
        conclusion=dclaim.conclusion, has_sourced_evidence=True, unknowns=(),
        evidences=dclaim.evidences,
        group_summary={**dclaim.group_summary, "independent_group_count": 1},
    )
    assert audit_unsupported_affirmatives(SimpleNamespace(claims=(low_group,)), dup_fx)[0] == 1


def test_digest_and_manifest_tampering_fail_closed(tmp_path: pathlib.Path) -> None:
    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    raw = _raw_manifest()

    # Wrong per-case report_digest (with matching rollup) fails the case and digests_match gate.
    shutil.copytree(GOLDEN_MANIFEST.parent / "bundles", tmp_path / "bundles")
    bad = json.loads(json.dumps(raw))
    bad["cases"][0]["expected"]["report_digest"] = "sha256:" + "f" * 64
    bad["golden_set_digest"] = compute_golden_set_digest({c["case_id"]: c["expected"]["report_digest"] for c in bad["cases"]})
    bad_path = tmp_path / "bad-digest.json"
    bad_path.write_text(json.dumps(bad), encoding="utf-8")
    report = run_golden_qa(load_golden_manifest(bad_path))
    assert report.passed is False and report.gates["digests_match"] is False
    assert report.passed_cases == 19
    assert any(f.startswith("report_digest:") for f in report.cases[0].failures)

    # Dropping a same-origin closure entry from expected_timeline fails that case.
    bad_tl = json.loads(json.dumps(raw))
    arch04_idx = next(i for i, c in enumerate(bad_tl["cases"]) if c["case_id"] == "arch-04")
    bad_tl["cases"][arch04_idx]["expected"]["expected_timeline"] = ["snap-g-arch04-mirror"]
    bad_tl["cases"][arch04_idx]["expected"]["report_digest"] = "sha256:" + "e" * 64
    bad_tl["golden_set_digest"] = compute_golden_set_digest({c["case_id"]: c["expected"]["report_digest"] for c in bad_tl["cases"]})
    tl_path = tmp_path / "bad-timeline.json"
    tl_path.write_text(json.dumps(bad_tl), encoding="utf-8")
    tl_report = run_golden_qa(load_golden_manifest(tl_path))
    assert tl_report.passed is False and tl_report.passed_cases == 19
    assert any(f.startswith("timeline:") for f in tl_report.cases[arch04_idx].failures)

    for mutate, match in (
        (lambda d: d["category_targets"].update({"live_source": 4}), "category_targets"),
        (lambda d: d["cases"].__setitem__(1, {**d["cases"][1], "case_id": "live-01"}), "duplicate case_id"),
        (lambda d: d.update({"golden_set_digest": "sha256:" + "0" * 64}), "golden_set_digest"),
        (lambda d: d.update({"unexpected": True}), "unknown fields"),
    ):
        broken = json.loads(json.dumps(raw))
        mutate(broken)
        target = tmp_path / "broken.json"
        target.write_text(json.dumps(broken), encoding="utf-8")
        with pytest.raises(InvestigationGoldenQAError, match=match):
            load_golden_manifest(target)
    assert manifest.golden_set_digest == raw["golden_set_digest"]


# ---------------------------------------------------------------------------
# Operator documentation: required sections + executable five fixed commands
# ---------------------------------------------------------------------------


def test_operator_guide_covers_required_topics_and_five_fixed_cli_commands(tmp_path: pathlib.Path) -> None:
    assert OPERATOR_GUIDE.is_file(), "missing docs/runbooks/INVESTIGATION-MODE-OPERATOR-GUIDE.md"
    text = OPERATOR_GUIDE.read_text(encoding="utf-8")
    for token in (
        "trustforge.cli investigate", "exit code", "`0`", "`1`", "`2`", "`3`",
        "live", "official_mirror", "index_cache", "archive", "secondary_quote", "inference", "unresolved",
        "E0", "E1", "E2", "E3", "E4", "is_original_source",
        *UNKNOWN_REASONS,
        "Known limitations", "PYTHONHASHSEED", "run_investigation_golden_qa.py",
        "Release checklist", "URL", "Python API", "ML clustering",
        "ClaimTarget", "同源閉包", "write_atomic", "交錯", "read_regular_file",
        "exists_in_timeline", "2026-12-11T01:00:00Z",
    ):
        assert token in text, f"operator guide missing {token!r}"
    assert "/Users/yinghaowang" not in text
    assert "2026-12-11T00:00:00Z" not in text

    # Extract fenced bash blocks tagged `# fixed-case:N` / `# multi-claim-example` and run them.
    lines = text.splitlines()
    commands: list[tuple[str, list[str]]] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if line.strip() == "```bash" and idx + 1 < len(lines) and lines[idx + 1].startswith(("# fixed-case:", "# multi-claim-example")):
            tag = lines[idx + 1].lstrip("# ").strip()
            block: list[str] = []
            idx += 2
            while idx < len(lines) and lines[idx].strip() != "```":
                block.append(lines[idx])
                idx += 1
            commands.append((tag, block))
        idx += 1
    assert [tag for tag, _ in commands] == ["fixed-case:1", "fixed-case:2", "fixed-case:3", "fixed-case:4", "fixed-case:5a", "fixed-case:5b", "multi-claim-example"]

    env = _subprocess_env()
    out_dirs = {"fixed-case:1": "case-1", "fixed-case:2": "case-2", "fixed-case:3": "case-3", "fixed-case:4": "case-4",
                "fixed-case:5a": "case-5a-insufficient", "fixed-case:5b": "case-5b-unresolved", "multi-claim-example": "multi-claim"}
    for tag, block in commands:
        assert len(block) > 0 and sum("trustforge.cli investigate" in ln for ln in block) == 1
        script = "\n".join(block).replace("out/investigation-guide/", str(tmp_path) + "/")
        res = subprocess.run(
            ["/bin/bash", "-c", script], cwd=str(ROOT), env=env,
            capture_output=True, text=True, timeout=60,
        )
        expected_rc = 3 if tag in ("fixed-case:4", "fixed-case:5b", "multi-claim-example") else 0
        assert res.returncode == expected_rc, f"{tag} rc={res.returncode}\n{res.stdout}\n{res.stderr}"
        report = json.loads((tmp_path / out_dirs[tag] / "investigation_report.json").read_text(encoding="utf-8"))
        claims = {c["text"]: c for c in report["claims"]}
        first = report["claims"][0]
        if tag == "fixed-case:1":
            assert (first["status"], first["evidence_level"], first["recovery"]["is_original_source"]) == ("verified", "E3", True)
        elif tag == "fixed-case:2":
            assert (first["status"], first["evidence_level"], first["recovery"]["is_original_source"], first["recovery"]["settled_rung"]) == ("verified", "E3", False, "official_mirror")
        elif tag == "fixed-case:3":
            assert (first["status"], first["evidence_level"]) == ("corroborated", "E2")
            assert first["group_summary"]["independent_group_count"] == 2
            assert first["group_summary"]["same_origin_copy_count"] >= 1
            assert any("deduplicated_same_origin:snap-g-dup01-audit" in a["detail"] for a in first["recovery"]["attempts"])
        elif tag == "fixed-case:4":
            assert first["status"] == "unresolved" and first["conclusion"]["is_affirmative"] is False
            assert "unresolved_contradiction" in {u["reason"] for u in first["unknowns"]}
            assert first["supporting_evidence_ids"] and first["contradicting_evidence_ids"]
        elif tag == "fixed-case:5a":
            assert first["status"] == "unverified"
            assert "insufficient_evidence" in {u["reason"] for u in first["unknowns"]}
        elif tag == "fixed-case:5b":
            assert first["status"] == "unresolved"
            assert {"no_evidence", "unresolved_source"} <= {u["reason"] for u in first["unknowns"]}
        elif tag == "multi-claim-example":
            statuses = {c["status"] for c in claims.values()}
            assert statuses == {"verified", "unresolved"}
            unbound = claims["Unbound claim without any URL."]
            assert unbound["status"] == "unresolved" and unbound["recovery"]["target_urls"] == []


# ---------------------------------------------------------------------------
# Review findings R1/R2/adversarial: regression tests for each fixed bug
# ---------------------------------------------------------------------------


def _build_case_doc(manifest, case_id: str):
    case = _load_case(manifest, case_id)
    bp = manifest.resolve_bundle(case)
    bundle = load_fixture_bundle(bp) if bp is not None else None
    doc = build_report(case.build_spec(bundle_path=bp, as_of=AS_OF, out_dir=pathlib.Path("unused")), bundle=bundle)
    return case, bundle, doc, {f.snapshot.snapshot_id: f for f in bundle.fixtures if f.snapshot is not None} if bundle else {}


def test_finding1_audit_timeline_closure_cross_scope_relation_and_three_branches() -> None:
    from trustforge.investigation_contract import SourceRelation

    base = load_fixture_bundle(I3_BUNDLE)
    draft_url = "https://aurora.fixture.invalid/announcements/2026-09-10-draft"
    cross = SourceRelation(
        relation_id="rel-test-cross-scope", from_snapshot="snap-rec-draft-search",
        to_snapshot="snap-rec-draft-quote-b", relation="same_source_group",
        independence="same_entity", note="Out-of-scope endpoint must be ignored, not crash.",
    )
    bundle = replace(base, relations=(*base.relations, cross))
    doc = build_report(InvestigationSpec(claims=("Aurora draft?",), target_urls=(draft_url,), as_of=AS_OF), bundle=bundle)
    assert audit_timeline_closure(doc, bundle, (draft_url,)) == ()

    # Branch 1: timeline_missing_cited (drop cited search snapshot from timeline).
    t1 = tuple(t for t in doc.timeline if t.snapshot_id != "snap-rec-draft-search")
    d1 = replace(doc, timeline=t1, summary=replace(doc.summary, snapshot_count=1, article_count=1, same_origin_copy_count=0))
    assert any(v.startswith("timeline_missing_cited:") for v in audit_timeline_closure(d1, bundle, (draft_url,)))

    # Branch 2: timeline_unrelated_snapshots (inject out-of-scope toolbar quote).
    extra = next(t for t in build_report(
        InvestigationSpec(claims=("x",), target_urls=("https://aurora.fixture.invalid/announcements/2026-09-25-upgrade",), as_of=AS_OF),
        bundle=base,
    ).timeline if t.snapshot_id == "snap-rec-toolbar-quote")
    t2 = tuple(sorted((*doc.timeline, extra), key=lambda t: t.sort_key))
    d2 = _tl_doc(doc, t2)
    assert any(v.startswith("timeline_unrelated_snapshots:") for v in audit_timeline_closure(d2, bundle, (draft_url,)))

    # Branch 3: timeline_missing_same_origin_closure (drop skipped archive from mirror closure).
    legacy_url = "https://aurora.fixture.invalid/announcements/2026-08-01-legacy-notice"
    ldoc = build_report(InvestigationSpec(claims=("Legacy?",), target_urls=(legacy_url,), as_of=AS_OF), bundle=base)
    assert audit_timeline_closure(ldoc, base, (legacy_url,)) == ()
    t3 = tuple(t for t in ldoc.timeline if t.snapshot_id != "snap-rec-legacy-archive")
    d3 = replace(ldoc, timeline=t3, summary=replace(ldoc.summary, snapshot_count=1, article_count=1, same_origin_copy_count=0))
    assert any(v.startswith("timeline_missing_same_origin_closure:") for v in audit_timeline_closure(d3, base, (legacy_url,)))


def test_finding2_python_api_path_matches_i6_scoping_and_enriches_410_anchor(tmp_path: pathlib.Path) -> None:
    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    arch01 = _load_case(manifest, "arch-01")
    bundle = load_fixture_bundle(manifest.resolve_bundle(arch01))
    api_case = replace(arch01, reproductions=({
        "claim_index": 0, "reproduced_from": sha256_digest(b"arch01-mirror-replay"),
        "snapshot_ids": ["snap-g-arch01-mirror"],
        "note": "Replayed legacy v1.9 maintenance schedule from mirrored notice.",
    },))
    doc, _, _, path, parity = _execute_case(manifest, api_case, work_root=tmp_path)
    assert path == "python_api" and not parity
    cli_doc = build_report(arch01.build_spec(bundle_path=manifest.resolve_bundle(arch01), as_of=AS_OF, out_dir=tmp_path / "c"), bundle=bundle)
    key = lambda a: (a.rung, a.outcome, a.fixture_id)
    api_map = {key(a): (a.requested_url, a.retrieved_at) for a in doc.claims[0].recovery.attempts}
    cli_map = {key(a): (a.requested_url, a.retrieved_at) for a in cli_doc.claims[0].recovery.attempts}
    assert api_map == cli_map
    live_fail = next(a for a in doc.claims[0].recovery.attempts if a.rung == "live")
    assert live_fail.requested_url == "https://aurora.fixture.invalid/announcements/2026-08-01-legacy-notice"
    assert live_fail.retrieved_at == "2026-12-11T00:10:00Z"

    # _verbatim_covers_scope=False branch (uppercase host + fragment) also matches I6.
    live02 = _load_case(manifest, "live-02")
    b2 = load_fixture_bundle(manifest.resolve_bundle(live02))
    api2 = replace(live02, reproductions=({
        "claim_index": 0, "reproduced_from": sha256_digest(b"live02-replay"),
        "snapshot_ids": ["snap-g-live02-origin"], "note": "Replay v2.5 activation state.",
    },))
    d2, _, _, _, _ = _execute_case(manifest, api2, work_root=tmp_path / "n")
    c2 = build_report(live02.build_spec(bundle_path=manifest.resolve_bundle(live02), as_of=AS_OF, out_dir=tmp_path / "nc"), bundle=b2)
    assert d2.claims[0].recovery.target_urls == c2.claims[0].recovery.target_urls
    assert {key(a) for a in d2.claims[0].recovery.attempts} == {key(a) for a in c2.claims[0].recovery.attempts}


def test_finding3_audit_citations_unlisted_keywords_uri_and_captured_at() -> None:
    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    case, bundle, doc, fx_map = _build_case_doc(manifest, "live-01")
    claim = doc.claims[0]
    tl_map = {t.snapshot_id: t for t in doc.timeline}
    cit0 = case.expected["required_citations"][0]

    raw = _raw_manifest()
    raw["cases"][0]["expected"]["required_citations"][0]["excerpt_contains"] = []
    with pytest.raises(InvestigationGoldenQAError, match="excerpt_contains"):
        GoldenSetManifest.from_dict(raw, root_dir=GOLDEN_MANIFEST.parent, manifest_digest="sha256:" + "0" * 64)

    unlisted = _audit(claim, bundle, fx_map, {**case.expected, "required_citations": ()}, doc=doc)
    assert any("unlisted_citation_not_in_required_citations" in c.failures and not c.valid for c in unlisted)

    empty_kw = _audit(claim, bundle, fx_map, {**case.expected, "required_citations": ({**cit0, "excerpt_contains": []},)}, doc=doc)
    assert any("required_citation_missing_excerpt_keywords" in c.failures and not c.valid for c in empty_kw)

    bad_uri = _audit(claim, bundle, fx_map, {**case.expected, "required_citations": ({**cit0, "uri": "https://aurora.fixture.invalid/other"},)}, doc=doc)
    assert any("citation_uri_mismatch" in c.failures and not c.uri_traceable for c in bad_uri)

    bad_ts = _audit(claim, bundle, fx_map, {**case.expected, "required_citations": ({**cit0, "captured_at": "2026-12-11T00:59:00Z"},)}, doc=doc)
    assert any("citation_captured_at_mismatch" in c.failures and not c.timestamp_valid for c in bad_ts)


def test_finding4_audit_original_source_nested_attempts_and_recovery_consistency() -> None:
    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    _, _, doc, fx_map = _build_case_doc(manifest, "live-01")
    assert audit_original_source_mislabels(doc, fx_map) == (0, ())
    claim = doc.claims[0]

    skipped = next(a for a in claim.recovery.attempts if a.outcome == "skipped")
    bad_att = replace(skipped, evidence_id=claim.evidences[0].evidence_id, is_original_source=True)
    bad_ev = replace(claim.evidences[0], attempts=(*claim.evidences[0].attempts, bad_att))
    n1, d1 = audit_original_source_mislabels(replace(doc, claims=(replace(claim, evidences=(bad_ev,)),)), fx_map)
    assert n1 >= 1 and any("evidence_attempt" in d for d in d1)

    false_rec = replace(doc, claims=(replace(claim, recovery=replace(claim.recovery, is_original_source=False)),))
    n2, d2 = audit_original_source_mislabels(false_rec, fx_map)
    assert n2 >= 1 and any("is_original_source_inconsistent" in d for d in d2)

    no_flag = tuple(replace(a, is_original_source=False) for a in claim.recovery.attempts)
    miss_att = replace(doc, claims=(replace(claim, recovery=replace(claim.recovery, attempts=no_flag)),))
    n3, d3 = audit_original_source_mislabels(miss_att, fx_map)
    assert n3 >= 1 and any("recovery_missing_original_attempt" in d for d in d3)


def test_finding5_audit_unsupported_affirmatives_level_e4_and_blocking_unknowns(tmp_path: pathlib.Path) -> None:
    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    _, _, doc1, fx1 = _build_case_doc(manifest, "live-01")
    _, _, doc_ins, _ = _build_case_doc(manifest, "insuf-01")
    e1_ev = doc_ins.claims[0].evidences[0]
    fx_all = {**fx1, e1_ev.snapshot_ids[0]: load_fixture_bundle(manifest.resolve_bundle(_load_case(manifest, "insuf-01"))).fixtures[0]}

    swapped = SimpleNamespace(
        claim_id="c1", status="verified", evidence_level="E3",
        conclusion=doc1.claims[0].conclusion, has_sourced_evidence=True, unknowns=(),
        evidences=(e1_ev,), group_summary={"contradicting_group_count": 0, "independent_group_count": 2},
    )
    assert audit_unsupported_affirmatives(SimpleNamespace(claims=(swapped,), artifact_digests=()), fx_all)[0] == 1

    doc5, _, _, _, _ = _execute_case(manifest, _load_case(manifest, "live-05"), work_root=tmp_path)
    assert audit_unsupported_affirmatives(doc5, {f.snapshot.snapshot_id: f for f in load_fixture_bundle(manifest.resolve_bundle(_load_case(manifest, "live-05"))).fixtures if f.snapshot is not None}) == (0, ())
    assert audit_unsupported_affirmatives(replace(doc5, artifact_digests=()), fx_all)[0] == 1
    e4 = next(ev for ev in doc5.claims[0].evidences if ev.level == "E4")
    blank_note = SimpleNamespace(
        claim_id="c5", status="verified", evidence_level="E4", conclusion=doc5.claims[0].conclusion,
        has_sourced_evidence=True, unknowns=(), group_summary={"contradicting_group_count": 0, "independent_group_count": 1},
        evidences=(SimpleNamespace(is_linked=True, is_sourced=True, level="E4", snapshot_ids=e4.snapshot_ids, reproduced_from=e4.reproduced_from, note=" "),),
    )
    assert audit_unsupported_affirmatives(SimpleNamespace(claims=(blank_note,), artifact_digests=doc5.artifact_digests), fx_all)[0] == 1

    for reason in ("insufficient_evidence", "unresolved_contradiction"):
        bad_u = UnknownItem(claim_id=doc1.claims[0].claim_id, reason=reason, detail="injected unknown")
        with_unknown = replace(doc1.claims[0], unknowns=(bad_u,))
        assert audit_unsupported_affirmatives(SimpleNamespace(claims=(with_unknown,), artifact_digests=()), fx1)[0] == 1


def test_finding6_clean_press_quotes_and_default_as_of_temporal_gate(tmp_path: pathlib.Path) -> None:
    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    assert manifest.default_as_of == "2026-12-11T01:00:00Z"
    for case in manifest.cases:
        bp = manifest.resolve_bundle(case)
        if bp is None:
            continue
        for fx in load_fixture_bundle(bp).fixtures:
            if fx.snapshot is None:
                continue
            assert fx.retrieved_at <= manifest.default_as_of
            if fx.category == "secondary_quotation":
                assert b"archive-toolbar" not in fx.payload
            if fx.category == "index_metadata":
                assert fx.payload.startswith(b"{") or fx.payload.startswith(b"<?xml")

    shutil.copytree(GOLDEN_MANIFEST.parent, tmp_path / "gs")
    bad = _raw_manifest()
    bad["default_as_of"] = "2026-12-11T00:00:00Z"
    (tmp_path / "gs" / "manifest.json").write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(InvestigationGoldenQAError, match="precedes fixture retrieval"):
        load_golden_manifest(tmp_path / "gs" / "manifest.json")


def test_finding7_documented_exit_codes_match_cli_and_qa_runner(tmp_path: pathlib.Path, capsys) -> None:
    from trustforge import cli

    assert cli.main(["investigate", "--claim", "x", "--fixtures", str(tmp_path / "missing.json")]) == 2
    capsys.readouterr()
    secret_url = "https://example.com/hook?access_token=ghp_1234567890abcdefghij"
    assert cli.main(["investigate", "--claim", "x", "--url", secret_url]) == 2
    capsys.readouterr()

    base = load_fixture_bundle(I3_BUNDLE)
    timeout_fx = base.get("fix-rec-status-timeout")
    secret_fx = replace(timeout_fx, requested_url="https://status.aurora-fixture.invalid/x?api_key=sk-abcdef1234567890")
    secret_bundle = tmp_path / "secret-bundle.json"
    secret_bundle.write_bytes(replace(base, fixtures=tuple(secret_fx if f.fixture_id == timeout_fx.fixture_id else f for f in base.fixtures)).to_canonical_bytes())
    assert cli.main(["investigate", "--claim", "x", "--fixtures", str(secret_bundle)]) == 1
    capsys.readouterr()

    assert qa_main(["--golden-set", str(tmp_path / "missing.json")], stdout=io.StringIO(), stderr=io.StringIO()) == 2
    shutil.copytree(GOLDEN_MANIFEST.parent, tmp_path / "gs")
    payload = tmp_path / "gs" / "bundles" / "live-01" / "sources" / "g-live01-origin-capture.html"
    payload.write_bytes(b"tampered")
    assert qa_main(["--golden-set", str(tmp_path / "gs" / "manifest.json"), "--quiet"], stdout=io.StringIO(), stderr=io.StringIO()) == 2


def test_finding8_write_qa_evidence_atomic_preflight_and_module_size(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report = run_golden_qa(load_golden_manifest(GOLDEN_MANIFEST))
    calls: list[str] = []
    real_write = write_atomic

    def _spy(path: pathlib.Path, payload: bytes, *, immutable: bool) -> None:
        calls.append(pathlib.Path(path).name)
        real_write(path, payload, immutable=immutable)

    monkeypatch.setattr("trustforge.investigation_golden_qa.write_atomic", _spy)
    out = tmp_path / "qa"
    write_qa_evidence(report, out)
    assert sorted(calls) == sorted([QA_JSON_FILENAME, QA_MARKDOWN_FILENAME])
    assert sorted(p.name for p in out.iterdir()) == sorted([QA_JSON_FILENAME, QA_MARKDOWN_FILENAME])

    victim = tmp_path / "victim.md"
    victim.write_text("KEEP", encoding="utf-8")
    (out / QA_MARKDOWN_FILENAME).unlink()
    (out / QA_MARKDOWN_FILENAME).symlink_to(victim)
    (out / QA_JSON_FILENAME).write_text("OLD JSON", encoding="utf-8")
    with pytest.raises(OSError, match="non-regular path"):
        write_qa_evidence(report, out)
    assert (out / QA_JSON_FILENAME).read_text(encoding="utf-8") == "OLD JSON"
    assert victim.read_text(encoding="utf-8") == "KEEP"

    assert len(SRC_QA.read_text(encoding="utf-8").splitlines()) < 2000
    assert len(SRC_AUDIT.read_text(encoding="utf-8").splitlines()) < 2000
    src_text = SRC_QA.read_text(encoding="utf-8")
    assert "SourceSnapshot" not in src_text
    for mod_path in (SRC_QA, SRC_AUDIT):
        text = mod_path.read_text(encoding="utf-8")
        for banned in ("socket", "urllib", "requests", "httpx", "aiohttp", "http.client", "ssl", "boto3"):
            assert f"import {banned}" not in text and f"from {banned}" not in text


# ---------------------------------------------------------------------------
# Round-2 review findings (PR #1560): regression tests
# ---------------------------------------------------------------------------


def _write_gs_copy(tmp_path: pathlib.Path, mutate) -> pathlib.Path:
    gs = tmp_path / "gs"
    if not gs.exists():
        shutil.copytree(GOLDEN_MANIFEST.parent, gs)
    doc = _raw_manifest()
    mutate(doc)
    mpath = gs / "manifest.json"
    mpath.write_text(json.dumps(doc, ensure_ascii=True), encoding="utf-8")
    return mpath


def _run_qa_main(mpath: pathlib.Path, out: pathlib.Path) -> tuple[int, str]:
    err = io.StringIO()
    rc = qa_main(["--golden-set", str(mpath), "--out", str(out)], stdout=io.StringIO(), stderr=err)
    return rc, err.getvalue()


def test_r2_finding1_qa_main_exception_boundary_and_markdown_escaping(tmp_path: pathlib.Path) -> None:
    idx_insuf = next(i for i, c in enumerate(_raw_manifest()["cases"]) if c["case_id"] == "insuf-02")
    mutations = [
        lambda d: d["cases"][idx_insuf].update({"inferences": None}),
        lambda d: d["cases"][idx_insuf].update({"reproductions": 123}),
        lambda d: d["cases"][idx_insuf].update({"inferences": [{"claim_index": 0}]}),
        lambda d: d["cases"][0].update({"title": "Lone surrogate \ud800"}),
        lambda d: d["cases"][0]["spec"].update({"subject": "Bad \ud800"}),
        lambda d: d["cases"][0]["expected"]["required_citations"][0].update({"uri": "not-a-url"}),
    ]
    for i, mutate in enumerate(mutations):
        rc, err = _run_qa_main(_write_gs_copy(tmp_path / f"m{i}", mutate), tmp_path / f"out{i}")
        assert rc == 2, f"mutation {i} rc={rc}: {err}"
        assert err.startswith("error: ") and len(err.strip().splitlines()) == 1 and "Traceback" not in err

    huge = tmp_path / "huge.json"
    huge.write_bytes(b" " * (1_048_576 + 1))
    rc, err = _run_qa_main(huge, tmp_path / "out-huge")
    assert rc == 2 and err.startswith("error: ") and "Traceback" not in err

    report = run_golden_qa(load_golden_manifest(GOLDEN_MANIFEST))
    evil = "Evil\n# Forged Heading\n| `forged` | PASS |\x1b[31m"
    bad_report = replace(report, cases=(replace(report.cases[0], title=evil), *report.cases[1:]))
    md = render_qa_markdown(bad_report)
    assert "\n# Forged Heading" not in md and "\x1b" not in md
    assert "\\# Forged Heading" in md and "\\| \\`forged\\` \\| PASS \\|" in md


def test_r2_finding2_python_api_closure_preserves_unresolved_url_bridge(tmp_path: pathlib.Path) -> None:
    from trustforge.investigation_contract import SourceRelation, SourceSnapshot
    from trustforge.investigation_fixtures import SourceFixture
    from trustforge.investigation_golden_audit import same_origin_closure_sids

    p1 = b"<html><p>Mirror primary notice v1.</p></html>\n"
    p2 = b"<html><p>Alias quotation of notice v1.</p></html>\n"
    snap1 = SourceSnapshot(snapshot_id="snap-bridge-mirror", source_id="src-m", uri="https://mirror.fixture.invalid/n", captured_at="2026-12-11T00:01:00Z", content_hash=sha256_digest(p1), kind="primary", excerpt="Mirror primary notice v1.")
    mirror = SourceFixture(fixture_id="fix-bridge-mirror", category="official_mirror", retrieval_method="official_mirror", availability="available", evidence_level="E3", requested_url="https://mirror.fixture.invalid/n", canonical_url="https://origin.fixture.invalid/a", retrieved_at="2026-12-11T00:01:00Z", http_status=200, content_type="text/html", content_file="sources/m.html", content_sha256=sha256_digest(p1), snapshot=snap1).with_payload(p1)
    bridge = SourceFixture(fixture_id="fix-bridge-gone", category="unresolved_source", retrieval_method="unresolved", availability="deleted", evidence_level="E0", requested_url="https://origin.fixture.invalid/a", canonical_url="https://alias.fixture.invalid/a", retrieved_at="2026-12-11T00:00:30Z", http_status=410, failure_reason="http_410_gone")
    snap2 = SourceSnapshot(snapshot_id="snap-bridge-alias", source_id="src-a", uri="https://alias.fixture.invalid/a", captured_at="2026-12-11T00:02:00Z", content_hash=sha256_digest(p2), kind="secondary", excerpt="Alias quotation of notice v1.")
    alias_q = SourceFixture(fixture_id="fix-bridge-alias", category="secondary_quotation", retrieval_method="secondary_quote", availability="available", evidence_level="E1", requested_url="https://alias.fixture.invalid/a", retrieved_at="2026-12-11T00:02:00Z", http_status=200, content_type="text/html", content_file="sources/a.html", content_sha256=sha256_digest(p2), snapshot=snap2).with_payload(p2)

    full = same_origin_closure_sids((mirror, bridge, alias_q), {"snap-bridge-mirror"}, ())
    filtered = same_origin_closure_sids((mirror, alias_q), {"snap-bridge-mirror"}, ())
    assert full == frozenset({"snap-bridge-mirror", "snap-bridge-alias"})
    assert filtered == frozenset({"snap-bridge-mirror"})

    bundle = FixtureBundle(bundle_id="bundle-bridge", description="bridge", created_at=AS_OF, fixtures=(mirror, bridge, alias_q))
    bdir = tmp_path / "bundles" / "bridge"
    (bdir / "sources").mkdir(parents=True)
    (bdir / "sources" / "m.html").write_bytes(p1)
    (bdir / "sources" / "a.html").write_bytes(p2)
    (bdir / "bundle.json").write_bytes(bundle.to_canonical_bytes())
    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    case = GoldenCase(
        case_id="bridge", category="live_source", title="bridge", description="bridge",
        bundle="bundles/bridge/bundle.json",
        spec={"claims": ["Mirror primary notice v1."], "target_urls": ["https://mirror.fixture.invalid/n"]},
        reproductions=({"claim_index": 0, "reproduced_from": sha256_digest(b"r"), "snapshot_ids": ["snap-bridge-mirror"], "note": "Replay notice v1."},),
        expected=_load_case(manifest, "live-05").expected,
    )
    doc, _, _, path, _ = _execute_case(replace(manifest, root_dir=tmp_path), case, work_root=tmp_path / "w")
    assert path == "python_api"
    assert {t.snapshot_id for t in doc.timeline} == {"snap-bridge-mirror", "snap-bridge-alias"}


def test_r2_finding3_audit_citations_bidirectional_original_flag() -> None:
    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    for cid, forged_flag in (("live-01", False), ("arch-01", True)):
        case, bundle, doc, fx_map = _build_case_doc(manifest, cid)
        req = {**case.expected["required_citations"][0], "is_original_source": forged_flag}
        checks = _audit(doc.claims[0], bundle, fx_map, {**case.expected, "required_citations": (req,)}, doc=doc)
        assert any("citation_original_source_mismatch" in c.failures and not c.valid for c in checks), cid


def test_r2_finding4_audit_timeline_closure_without_bundle() -> None:
    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    _, _, doc, _ = _build_case_doc(manifest, "dup-01")
    assert audit_timeline_closure(doc, None, ()) == ()
    _, _, live_doc, _ = _build_case_doc(manifest, "live-01")
    tampered = SimpleNamespace(
        claims=doc.claims, timeline=(*doc.timeline, live_doc.timeline[0]),
        effective_relations=doc.effective_relations, as_of=doc.as_of, groups=doc.groups,
    )
    assert any(v.startswith("timeline_unrelated_snapshots:") for v in audit_timeline_closure(tampered, None, ()))


def test_r2_finding5_manifest_uses_bounded_pinned_read(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from trustforge.investigation_golden_qa import MAX_GOLDEN_MANIFEST_BYTES

    calls: list[int | None] = []
    real_read = __import__("trustforge.investigation_golden_qa", fromlist=["read_regular_file"]).read_regular_file

    def _spy(path: pathlib.Path, *, maximum_bytes: int | None = None):
        calls.append(maximum_bytes)
        return real_read(path, maximum_bytes=maximum_bytes)

    monkeypatch.setattr("trustforge.investigation_golden_qa.read_regular_file", _spy)
    load_golden_manifest(GOLDEN_MANIFEST)
    assert calls == [MAX_GOLDEN_MANIFEST_BYTES]


def test_r2_finding6_case_level_as_of_and_timeline_temporal_bound(tmp_path: pathlib.Path) -> None:
    mpath = _write_gs_copy(tmp_path, lambda d: d["cases"][0]["spec"].update({"as_of": "2026-12-11T00:00:00Z"}))
    with pytest.raises(InvestigationGoldenQAError, match="precedes fixture retrieval"):
        load_golden_manifest(mpath)
    rc, err = _run_qa_main(mpath, tmp_path / "out")
    assert rc == 2 and "precedes fixture retrieval" in err

    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    case, bundle, doc, fx_map = _build_case_doc(manifest, "arch-04")
    future = replace(doc.timeline[0], captured_at="2026-12-11T02:00:00Z")
    tdoc = _tl_doc(doc, (future, *doc.timeline[1:]))
    urls = case.spec["target_urls"]
    assert any(v.startswith("timeline_captured_after_as_of:") for v in audit_timeline_closure(tdoc, bundle, urls))

    with pytest.raises(TypeError):
        audit_citations(doc.claims[0], bundle=bundle, fixture_by_sid=fx_map, expected=case.expected)  # type: ignore[call-arg]


def test_r2_finding7_bundle_and_out_dir_symlink_containment(tmp_path: pathlib.Path) -> None:
    def _noop(d):
        return None

    gs = tmp_path / "gs"
    shutil.copytree(GOLDEN_MANIFEST.parent, gs)
    shutil.move(str(gs / "bundles" / "live-01"), str(tmp_path / "outside-live01"))
    (gs / "bundles" / "live-01").symlink_to(tmp_path / "outside-live01", target_is_directory=True)
    with pytest.raises(InvestigationGoldenQAError, match="escapes golden-set directory"):
        load_golden_manifest(gs / "manifest.json")

    report = run_golden_qa(load_golden_manifest(GOLDEN_MANIFEST))
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        write_qa_evidence(report, tmp_path / "link" / "sub")
    assert not (outside / "sub").exists()

    if sys.platform == "darwin" and pathlib.Path("/var").is_symlink():
        resolved = tmp_path.resolve()
        var_alias = pathlib.Path("/var", *resolved.parts[3:]) if resolved.parts[1] == "private" and resolved.parts[2] == "var" else None
        if var_alias is not None:
            jp, mp = write_qa_evidence(report, var_alias / "qa-var")
            assert jp.is_file() and mp.is_file()


def test_r2_finding8_audit_unsupported_affirmatives_malformed_objects_fail_closed() -> None:
    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    _, _, doc, fx_map = _build_case_doc(manifest, "live-01")
    claim = doc.claims[0]
    ev = claim.evidences[0]
    digest = "sha256:" + "a" * 64
    bad_variants = [
        {"level": "E9"},
        {"level": None},
        {"level": "E4", "reproduced_from": None, "note": "replay"},
        {"level": "E4", "reproduced_from": digest, "note": None},
        {"level": "E3", "snapshot_ids": ()},
    ]
    for override in bad_variants:
        fields = {
            "is_linked": True, "is_sourced": True, "level": ev.level,
            "snapshot_ids": ev.snapshot_ids, "reproduced_from": "", "note": "ok",
        }
        fields.update(override)
        malformed = SimpleNamespace(
            claim_id=claim.claim_id, status="verified", evidence_level="E3",
            conclusion=claim.conclusion, has_sourced_evidence=True, unknowns=(),
            evidences=(SimpleNamespace(**fields),),
            group_summary={"contradicting_group_count": 0, "independent_group_count": 1},
        )
        count, _ = audit_unsupported_affirmatives(SimpleNamespace(claims=(malformed,), artifact_digests=(digest,)), fx_map)
        assert count == 1, override


def test_r2_finding9_uncited_closure_timeline_entry_integrity() -> None:
    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    case, bundle, doc, _ = _build_case_doc(manifest, "arch-04")
    assert audit_timeline_closure(doc, bundle, case.spec["target_urls"]) == ()
    sid = "snap-g-arch04-toolbar"
    assert sid in {t.snapshot_id for t in doc.timeline} and sid not in doc.claims[0].snapshot_ids
    for field, bad_val in (
        ("excerpt", "forged excerpt"),
        ("uri", "https://evil.fixture.invalid/x"),
        ("content_hash", "sha256:" + "0" * 64),
        ("captured_at", "2026-12-11T00:19:01Z"),
        ("group_id", "grp-forged"),
        ("category", "official_mirror"),
        ("availability", "metadata_only"),
        ("canonical_url", "https://other.fixture.invalid/canonical"),
        ("archived_at", "2026-10-01T11:00:00Z"),
        ("retrieval_method", "secondary_quote"),
        ("http_status", 201),
        ("retrieved_at", "2026-12-11T00:19:01Z"),
    ):
        new_tl = tuple(replace(t, **{field: bad_val}) if t.snapshot_id == sid else t for t in doc.timeline)
        violations = audit_timeline_closure(_tl_doc(doc, new_tl), bundle, case.spec["target_urls"])
        assert f"timeline_entry_mismatch:{sid}:{field}" in violations, (field, violations)


def test_r2_finding10_audit_citations_direct_call_hardening() -> None:
    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    case, bundle, doc, fx_map = _build_case_doc(manifest, "live-01")
    claim = doc.claims[0]
    cit0 = case.expected["required_citations"][0]
    tl_map = {t.snapshot_id: t for t in doc.timeline}

    blank = _audit(claim, bundle, fx_map, {**case.expected, "required_citations": ({**cit0, "excerpt_contains": ["   "]},)}, doc=doc)
    assert any("required_citation_missing_excerpt_keywords" in c.failures and not c.valid for c in blank)

    unrelated = _audit(replace(claim, text="Pizza recipe for dinner tonight"), bundle, fx_map, case.expected, doc=doc)
    assert any("claim_text_unrelated_to_citation" in c.failures and not c.valid for c in unrelated)

    blank_claim = SimpleNamespace(**{f: ("" if f == "text" else getattr(claim, f)) for f in claim.__slots__})
    empty_text = _audit(blank_claim, bundle, fx_map, case.expected, doc=doc)
    assert any("empty_or_uninformative_claim_text" in c.failures and not c.valid for c in empty_text)

    bare = _audit(replace(claim, recovery=None), bundle, fx_map, case.expected, doc=doc)
    assert bare and all(c.valid for c in bare), [c.failures for c in bare]
    bare_scoped = _audit(replace(claim, recovery=None), bundle, fx_map, case.expected, doc=doc, target_urls=("https://unrelated.fixture.invalid/x",))
    assert any("citation_outside_target_url_scope" in c.failures for c in bare_scoped)

    # R2-1: explicit empty scope () must reject all citations (never treated as unspecified).
    empty_rec = replace(claim, recovery=replace(claim.recovery, target_urls=()))
    for checks in (_audit(empty_rec, bundle, fx_map, case.expected, doc=doc), _audit(replace(claim, recovery=None), bundle, fx_map, case.expected, doc=doc, target_urls=())):
        assert checks and all("citation_outside_target_url_scope" in c.failures and not c.valid for c in checks)


def test_r3_finding_b_main_oserror_returns_exit_1(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args, **kwargs):
        raise OSError("simulated runtime disk failure")
    monkeypatch.setattr("trustforge.investigation_golden_qa.run_golden_qa", _boom)
    err = io.StringIO()
    rc = qa_main(["--golden-set", str(GOLDEN_MANIFEST), "--quiet"], stdout=io.StringIO(), stderr=err)
    assert rc == 1 and err.getvalue().startswith("error: ") and len(err.getvalue().strip().splitlines()) == 1 and "Traceback" not in err.getvalue()


def test_r3_finding_c_cjk_claim_relevance() -> None:
    manifest = load_golden_manifest(GOLDEN_MANIFEST)
    case, bundle, doc, fx_map = _build_case_doc(manifest, "live-01")
    claim = doc.claims[0]
    fx = fx_map[claim.snapshot_ids[0]]

    zh_claim = SimpleNamespace(**{f: ("極光協議何時啟動升級？" if f == "text" else getattr(claim, f)) for f in claim.__slots__})

    def _with_excerpt(text: str, kw: str):
        payload = f"<html><body><p>{text}</p></body></html>\n".encode("utf-8")
        digest = sha256_digest(payload)
        snap = replace(fx.snapshot, excerpt=text, content_hash=digest)
        new_fx = replace(fx, snapshot=snap, content_sha256=digest, payload=payload)
        exp = {**case.expected, "required_citations": ({**case.expected["required_citations"][0], "excerpt_contains": [kw]},)}
        return _audit(zh_claim, bundle, {fx.snapshot.snapshot_id: new_fx}, exp)

    assert all(c.valid for c in _with_excerpt("極光協議 v2.4 將於 2026-10-15 啟動升級。", "啟動升級"))
    zh_bad = _with_excerpt("今晚的披薩食譜與晚餐菜單", "披薩")
    assert any("claim_text_unrelated_to_citation" in c.failures and not c.valid for c in zh_bad)
    assert all(c.valid for c in _with_excerpt("Aurora Protocol v2.4 activates on 2026-10-15.", "activates"))
