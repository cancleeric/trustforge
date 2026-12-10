"""Investigation Mode I6 CLI entry and report export tests (#1463, offline-only).

Acceptance criteria covered:
- five fixed end-to-end cases via real ``python -m trustforge.cli investigate``
  subprocesses: live original E3, deleted/archive E3, duplicated-coverage dedup,
  contradictory -> unresolved, and insufficient evidence / unresolved (with and
  without ``--fixtures``);
- exported Markdown / canonical JSON are byte-identical to I5 ``doc.to_markdown()``
  and ``doc.to_canonical_bytes()``;
- readable input validation (exit 2), contract/IO failures (exit 1), success (0)
  even for ``unresolved``, and opt-in ``--fail-on-unresolved`` (exit 3) after
  writing the report;
- source links, E-levels, stances, captured_at/availability, and recovery
  attempts/failures remain traceable in both exports;
- no token, Authorization header, prompt echo, or runtime secret leakage;
- Market Analysis Mode (``analyze``) is unchanged.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
from dataclasses import replace
from typing import Any

import pytest

from trustforge import cli
from trustforge.investigation_cli import (
    EXIT_EXECUTION_ERROR,
    EXIT_INPUT_ERROR,
    EXIT_OK,
    EXIT_UNRESOLVED,
    JSON_FILENAME,
    MARKDOWN_FILENAME,
    ClaimTarget,
    InvestigationInputError,
    InvestigationSpec,
    build_report,
    export_report,
    redact_diagnostic,
    run_cli,
    run_investigation,
    validate_as_of,
    validate_url,
)
from trustforge.investigation_contract import InvestigationRequest
from trustforge.investigation_fixtures import FixtureBundle, SourceFixture, load_fixture_bundle
from trustforge.investigation_report import InvestigationReportDocument

ROOT = pathlib.Path(__file__).resolve().parents[1]
FIXTURE_DIR = ROOT / "tests" / "fixtures" / "investigation"
I2_BUNDLE = FIXTURE_DIR / "source_fixtures_v1.json"
I3_BUNDLE = FIXTURE_DIR / "recovery_fixtures_v1.json"
SRC_CLI = ROOT / "src" / "trustforge" / "investigation_cli.py"

AS_OF = "2026-09-26T02:00:00Z"
LIVE_URL = "https://aurora.fixture.invalid/announcements/2026-09-25-upgrade"
LEGACY_URL = "https://aurora.fixture.invalid/announcements/2026-08-01-legacy-notice"
DRAFT_URL = "https://aurora.fixture.invalid/announcements/2026-09-10-draft"
DRAFT_B_URL = "https://critique.fixture.invalid/articles/aurora-draft-nov"
AUDIT_URL = "https://validators.fixture.invalid/reports/aurora-independent-audit"
REPOST_URL = "https://aggregator.fixture.invalid/aurora-independent-audit"
STATUS_URL = "https://status.aurora-fixture.invalid/incidents/2026-09-20"
UNKNOWN_URL = "https://unannounced.fixture.invalid/2099-feature"


# ---------------------------------------------------------------------------
# Subprocess + fixture helpers
# ---------------------------------------------------------------------------


def _run_cli(
    *args: str,
    cwd: pathlib.Path = ROOT,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": f"{ROOT / 'src'}:{ROOT}",
        "PYTHONHASHSEED": "0",
    }
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "trustforge.cli", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _write_bundle(
    root: pathlib.Path, bundle: FixtureBundle, *, extra_payloads: dict[str, bytes] | None = None
) -> pathlib.Path:
    """Persist a verified in-memory bundle + payloads for subprocess CLI runs."""
    root.mkdir(parents=True, exist_ok=True)
    payloads = {f.fixture_id: f.payload for f in bundle.fixtures if f.snapshot is not None}
    payloads.update(extra_payloads or {})
    for fixture in bundle.fixtures:
        if fixture.snapshot is not None:
            target = root / fixture.content_file
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payloads[fixture.fixture_id])
    manifest = root / "bundle.json"
    manifest.write_bytes(bundle.to_canonical_bytes())
    return manifest


def _dedup_bundle(tmp_path: pathlib.Path) -> pathlib.Path:
    """I3 bundle plus a byte-identical aggregator repost of the audit quote."""
    base = load_fixture_bundle(I3_BUNDLE)
    audit = base.get("fix-rec-independent-audit")
    assert audit.snapshot is not None
    repost_snap = replace(
        audit.snapshot,
        snapshot_id="snap-rec-audit-repost",
        source_id="src-aggregator-repost",
        uri=REPOST_URL,
        captured_at="2026-09-26T00:55:00Z",
    )
    repost = SourceFixture(
        fixture_id="fix-rec-audit-repost",
        category="secondary_quotation",
        retrieval_method="secondary_quote",
        availability="available",
        evidence_level="E1",
        requested_url=REPOST_URL,
        canonical_url=REPOST_URL,
        retrieved_at="2026-09-26T00:55:00Z",
        http_status=200,
        content_type="text/html; charset=utf-8",
        content_file="recovery_sources/audit_repost.html",
        content_sha256=audit.content_sha256,
        snapshot=repost_snap,
    ).with_payload(audit.payload)
    bundle = replace(
        base,
        bundle_id="bundle-i6-dedup",
        fixtures=(*base.fixtures, repost),
    )
    return _write_bundle(
        tmp_path / "dedup-bundle", bundle, extra_payloads={"fix-rec-audit-repost": audit.payload}
    )


def _request_dict() -> dict[str, Any]:
    return {
        "request_id": "req-i6-cli",
        "subject": "Aurora Protocol status",
        "question": "Which Aurora claims are verified?",
        "created_at": AS_OF,
        "scope_tags": ["aurora", "i6-cli"],
    }


def _write_request(tmp_path: pathlib.Path, payload: Any | None = None) -> pathlib.Path:
    path = tmp_path / "request.json"
    path.write_text(json.dumps(_request_dict() if payload is None else payload), encoding="utf-8")
    return path


def _load_export(out_dir: pathlib.Path) -> tuple[InvestigationReportDocument, str, bytes]:
    md = (out_dir / MARKDOWN_FILENAME).read_text(encoding="utf-8")
    raw = (out_dir / JSON_FILENAME).read_bytes()
    return InvestigationReportDocument.from_canonical_bytes(raw), md, raw


# ---------------------------------------------------------------------------
# Acceptance: five fixed cases end-to-end via real CLI subprocesses
# ---------------------------------------------------------------------------


def test_case_1_live_original_e3_end_to_end(tmp_path: pathlib.Path) -> None:
    out = tmp_path / "case1"
    claim = "Aurora Protocol v2.4 upgrade activates on 2026-10-15T00:00:00Z at block 8,400,000."
    res = _run_cli(
        "investigate", "--claim", claim, "--url", LIVE_URL,
        "--fixtures", str(I2_BUNDLE), "--as-of", AS_OF, "--out", str(out),
    )
    assert res.returncode == 0, res.stderr
    doc, md, raw = _load_export(out)
    c = doc.claims[0]
    assert (c.status, c.evidence_level, c.conclusion.headline) == ("verified", "E3", "Verified")
    assert c.recovery is not None and c.recovery.is_original_source is True
    assert c.recovery.settled_rung == "live"
    entry = next(t for t in doc.timeline if t.snapshot_id == "snap-live-original")
    assert (entry.uri, entry.captured_at, entry.availability, entry.is_original_source) == (
        LIVE_URL, "2026-09-26T00:00:00Z", "available", True,
    )
    assert c.supporting_evidence_ids == (c.evidences[0].evidence_id,)
    for needle in ("Verified", "`E3`", LIVE_URL, "2026-09-26T00:00:00Z", "available", "live"):
        assert needle in md
    assert raw == doc.to_canonical_bytes() and md == doc.to_markdown()
    assert "verified [E3]" in res.stdout


def test_case_2_deleted_then_archive_or_mirror_e3_end_to_end(tmp_path: pathlib.Path) -> None:
    out = tmp_path / "case2"
    res = _run_cli(
        "investigate",
        "--claim", "Aurora Protocol legacy v1.9 maintenance window starts on 2026-08-15T02:00:00Z.",
        "--url", LEGACY_URL,
        "--fixtures", str(I3_BUNDLE), "--as-of", AS_OF, "--out", str(out),
    )
    assert res.returncode == 0, res.stderr
    doc, md, _ = _load_export(out)
    c = doc.claims[0]
    assert (c.status, c.evidence_level) == ("verified", "E3")
    assert c.recovery is not None and c.recovery.is_original_source is False
    assert c.recovery.settled_rung == "official_mirror"
    assert all(not e.is_original_source for e in c.evidences)
    failures = {(f.rung, f.failure_reason, f.http_status) for f in c.recovery.failures}
    assert ("live", "http_410_gone", 410) in failures
    entry = next(t for t in doc.timeline if t.snapshot_id == "snap-rec-legacy-mirror")
    assert (entry.captured_at, entry.availability, entry.is_original_source) == (
        "2026-09-26T00:32:00Z", "available", False,
    )
    assert "http_410_gone" in md and "410" in md and "official_mirror" in md


def test_case_3_duplicated_coverage_dedup_and_e2_end_to_end(tmp_path: pathlib.Path) -> None:
    manifest = _dedup_bundle(tmp_path)
    out = tmp_path / "case3"
    res = _run_cli(
        "investigate",
        "--claim", "Independent telemetry confirms Aurora Protocol v2.4 activation on 2026-10-15.",
        "--url", LIVE_URL, "--url", AUDIT_URL, "--url", REPOST_URL,
        "--fixtures", str(manifest), "--as-of", AS_OF, "--out", str(out),
    )
    assert res.returncode == 0, res.stderr
    doc, md, _ = _load_export(out)
    c = doc.claims[0]
    assert (c.status, c.evidence_level) == ("corroborated", "E2")
    assert c.group_summary["independent_group_count"] == 2
    assert c.group_summary["same_origin_copy_count"] >= 1
    assert c.recovery is not None and c.recovery.is_original_source is False
    skipped_details = [
        a.detail for a in c.recovery.attempts
        if a.rung == "secondary_quote" and a.outcome == "skipped"
    ]
    assert any("deduplicated_same_origin:snap-rec-independent-audit" in d for d in skipped_details)
    assert any("deduplicated_same_origin:" in d for d in skipped_details)
    assert "deduplicated_same_origin:" in md and "independent_group_count=2" in md


def test_case_4_contradictory_sources_force_unresolved_and_exit_3(tmp_path: pathlib.Path) -> None:
    base_args = [
        "investigate",
        "--claim", "Aurora draft schedule activates on 2026-10-15.",
        "--url", DRAFT_URL, "--url", DRAFT_B_URL,
        "--fixtures", str(I3_BUNDLE), "--as-of", AS_OF,
    ]
    out_default = tmp_path / "case4-default"
    res_ok = _run_cli(*base_args, "--out", str(out_default))
    assert res_ok.returncode == 0, res_ok.stderr
    doc, md, _ = _load_export(out_default)
    c = doc.claims[0]
    assert c.status == "unresolved" and c.conclusion.is_settled is False
    assert c.conclusion.is_affirmative is False
    assert len(c.supporting_evidence_ids) >= 1 and len(c.contradicting_evidence_ids) == 1
    assert "unresolved_contradiction" in {u.reason for u in c.unknowns}
    assert any(r.relation == "contradicts" for r in c.relations)
    assert any("contradicts recovered source group" in a.detail for a in c.recovery.attempts)
    sup_pos = md.index("#### Supporting evidence (corroborating)")
    con_pos = md.index("#### Contradicting evidence")
    assert sup_pos < con_pos
    assert c.contradicting_evidence_ids[0] in md.split("#### Contradicting evidence", 1)[1]

    out_strict = tmp_path / "case4-strict"
    res_strict = _run_cli(*base_args, "--fail-on-unresolved", "--out", str(out_strict))
    assert res_strict.returncode == 3, res_strict.stderr
    strict_doc, _, _ = _load_export(out_strict)
    assert strict_doc.to_canonical_bytes() == doc.to_canonical_bytes()
    assert "unresolved" in res_strict.stderr


def test_case_5_insufficient_evidence_and_unresolved_end_to_end(tmp_path: pathlib.Path) -> None:
    # 5a: single secondary quotation -> E1 unverified / insufficient_evidence (not unresolved).
    thin_out = tmp_path / "case5-thin"
    thin = _run_cli(
        "investigate", "--claim", "Aurora v2.4 activation is confirmed.",
        "--url", AUDIT_URL, "--fixtures", str(I3_BUNDLE), "--as-of", AS_OF,
        "--fail-on-unresolved", "--out", str(thin_out),
    )
    assert thin.returncode == 0, thin.stderr
    thin_doc, thin_md, _ = _load_export(thin_out)
    tc = thin_doc.claims[0]
    assert (tc.status, tc.evidence_level) == ("unverified", "E1")
    assert "insufficient_evidence" in {u.reason for u in tc.unknowns}
    assert "insufficient_evidence" in thin_md

    # 5b: transport timeout with no captured source -> E0 unresolved / exit 3.
    gone_out = tmp_path / "case5-timeout"
    gone = _run_cli(
        "investigate", "--claim", "Aurora incident status on 2026-09-20.",
        "--url", STATUS_URL, "--fixtures", str(I3_BUNDLE), "--as-of", AS_OF,
        "--fail-on-unresolved", "--out", str(gone_out),
    )
    assert gone.returncode == 3, gone.stderr
    gone_doc, gone_md, _ = _load_export(gone_out)
    gc = gone_doc.claims[0]
    assert (gc.status, gc.evidence_level) == ("unresolved", "E0")
    assert {"no_captured_source", "unresolved_source"} <= {u.reason for u in gc.unknowns}
    assert "retrieval_timeout" in gone_md

    # 5c: no --fixtures at all -> honest unresolved report, zero fabricated sources.
    empty_out = tmp_path / "case5-no-fixtures"
    empty = _run_cli(
        "investigate", "--claim", "Aurora secret unannounced feature exists.",
        "--url", UNKNOWN_URL, "--as-of", AS_OF, "--out", str(empty_out),
    )
    assert empty.returncode == 0, empty.stderr
    empty_doc, empty_md, _ = _load_export(empty_out)
    ec = empty_doc.claims[0]
    assert (ec.status, ec.has_evidence, ec.has_sourced_evidence) == ("unresolved", False, False)
    assert empty_doc.timeline == () and "no_evidence" in {u.reason for u in ec.unknowns}
    assert "_No captured snapshots_" in empty_md
    assert "no_candidate" in empty_md and "no_source_found" in empty_md


# ---------------------------------------------------------------------------
# I5 parity, --request / --subject inputs, export modes, and determinism
# ---------------------------------------------------------------------------


def test_cli_exports_match_i5_builder_byte_for_byte(tmp_path: pathlib.Path) -> None:
    bundle = load_fixture_bundle(I3_BUNDLE)
    req_path = _write_request(tmp_path)
    out = tmp_path / "parity"
    legacy_claim = "Aurora legacy v1.9 maintenance starts 2026-08-15."
    draft_claim = "Aurora draft schedule activates on 2026-10-15."
    res = _run_cli(
        "investigate", "--request", str(req_path),
        "--claim", legacy_claim, "--url", LEGACY_URL,
        "--claim", draft_claim, "--url", DRAFT_URL, "--url", DRAFT_B_URL,
        "--fixtures", str(I3_BUNDLE), "--as-of", AS_OF,
        "--fail-on-unresolved", "--out", str(out),
    )
    # Mixed batch: 1 verified + 1 unresolved -> exit 3, yet both artifacts written.
    assert res.returncode == 3, res.stderr

    spec = InvestigationSpec(
        cases=(
            ClaimTarget(text=legacy_claim, target_urls=(LEGACY_URL,)),
            ClaimTarget(text=draft_claim, target_urls=(DRAFT_URL, DRAFT_B_URL)),
        ),
        request=InvestigationRequest.from_dict(_request_dict()), as_of=AS_OF,
    )
    expected = build_report(spec, bundle=bundle)
    actual_raw = (out / JSON_FILENAME).read_bytes()
    actual_md = (out / MARKDOWN_FILENAME).read_text(encoding="utf-8")
    assert actual_raw == expected.to_canonical_bytes()
    assert actual_md == expected.to_markdown()
    assert {c.text: c.status for c in expected.claims} == {
        legacy_claim: "verified",
        draft_claim: "unresolved",
    }


def test_url_only_input_and_wrapped_request_json(tmp_path: pathlib.Path) -> None:
    req_path = _write_request(tmp_path, {"request": _request_dict()})
    out = tmp_path / "url-only"
    res = _run_cli(
        "investigate", "--request", str(req_path), "--url", LIVE_URL,
        "--fixtures", str(I2_BUNDLE), "--as-of", AS_OF, "--format", "json",
        "--output", str(out / "single.json"),
    )
    assert res.returncode == 0, res.stderr
    raw = (out / "single.json").read_bytes()
    doc = InvestigationReportDocument.from_canonical_bytes(raw)
    assert doc.request.subject == "Aurora Protocol status"
    assert len(doc.claims) == 1 and doc.claims[0].status == "verified"
    assert doc.claims[0].recovery is not None and doc.claims[0].recovery.target_urls == (LIVE_URL,)
    assert not (out / MARKDOWN_FILENAME).exists()


def test_export_formats_out_dir_and_explicit_output_paths(tmp_path: pathlib.Path) -> None:
    base = ["investigate", "--claim", "Aurora upgrade", "--url", LIVE_URL,
            "--fixtures", str(I2_BUNDLE), "--as-of", AS_OF]

    md_file = tmp_path / "nested" / "report.md"
    res_md = _run_cli(*base, "--format", "markdown", "--output", str(md_file))
    assert res_md.returncode == 0, res_md.stderr
    assert md_file.read_text(encoding="utf-8").startswith("# Investigation Report — ")
    assert not (md_file.parent / JSON_FILENAME).exists()

    json_file = tmp_path / "nested" / "report.json"
    res_json = _run_cli(*base, "--format", "json", "--output", str(json_file))
    assert res_json.returncode == 0, res_json.stderr
    InvestigationReportDocument.from_canonical_bytes(json_file.read_bytes())
    assert md_file.read_text(encoding="utf-8") == InvestigationReportDocument.from_canonical_bytes(
        json_file.read_bytes()
    ).to_markdown()

    md_dir = tmp_path / "md-dir"
    assert _run_cli(*base, "--format", "markdown", "--out", str(md_dir)).returncode == 0
    assert sorted(p.name for p in md_dir.iterdir()) == [MARKDOWN_FILENAME]

    json_dir = tmp_path / "json-dir"
    assert _run_cli(*base, "--format", "json", "--out", str(json_dir)).returncode == 0
    assert sorted(p.name for p in json_dir.iterdir()) == [JSON_FILENAME]

    # Default output directory is ./out when neither --out nor --output is given.
    res_default = _run_cli(*base, "--quiet", cwd=tmp_path)
    assert res_default.returncode == 0 and res_default.stdout == ""
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == sorted(
        [MARKDOWN_FILENAME, JSON_FILENAME]
    )


def test_determinism_across_hash_seeds_and_default_as_of(tmp_path: pathlib.Path) -> None:
    payloads: list[bytes] = []
    for idx, seed in enumerate(("0", "1", "42", "random")):
        out = tmp_path / f"seed-{idx}"
        res = _run_cli(
            "investigate", "--subject", "Aurora v2.4", "--claim", "Aurora activates 2026-10-15",
            "--url", LIVE_URL, "--fixtures", str(I2_BUNDLE), "--as-of", AS_OF,
            "--out", str(out), env_extra={"PYTHONHASHSEED": seed},
        )
        assert res.returncode == 0, res.stderr
        payloads.append((out / JSON_FILENAME).read_bytes())
    assert len(set(payloads)) == 1

    # Omitting --as-of uses the CLI wall clock (whole-second UTC) consistently.
    spec = InvestigationSpec(claims=("Aurora activates 2026-10-15",), target_urls=(LIVE_URL,))
    doc = build_report(spec)
    validate_as_of(doc.as_of)
    assert doc.as_of == doc.generated_at == doc.request.created_at


# ---------------------------------------------------------------------------
# Input validation (exit 2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["investigate"],
        ["investigate", "--claim", ""],
        ["investigate", "--claim", "   "],
        ["investigate", "--claim", "\t\n"],
        ["investigate", "--claim", "dup", "--claim", " dup "],
        ["investigate", "--subject", "subject only"],
        ["investigate", "--claim", "x", "--subject", "   "],
        ["investigate", "--claim", "x", "--url", ""],
        ["investigate", "--claim", "x", "--url", "not-a-url"],
        ["investigate", "--claim", "x", "--url", "ftp://example.com/a"],
        ["investigate", "--claim", "x", "--url", "javascript:alert(1)"],
        ["investigate", "--claim", "x", "--url", "file:///etc/passwd"],
        ["investigate", "--claim", "x", "--url", "https://example.com:99999/a"],
        ["investigate", "--claim", "x", "--url", "https://example.com/a b"],
        ["investigate", "--claim", "x", "--url", "https://example.com/%zz"],
        ["investigate", "--claim", "x", "--url", "https://-bad.example.com/"],
        ["investigate", "--claim", "x", "--fixtures", ""],
        ["investigate", "--claim", "x", "--request", ""],
        ["investigate", "--claim", "x", "--out", ""],
        ["investigate", "--claim", "x", "--output", ""],
        ["investigate", "--claim", "x", "--as-of", "2026-10-02"],
        ["investigate", "--claim", "x", "--as-of", "2026-02-30T00:00:00Z"],
        ["investigate", "--claim", "x", "--as-of", "2026-10-02T13:00:00+08:00"],
        ["investigate", "--claim", "x", "--as-of", "２０２６-10-02T13:00:00Z"],
        ["investigate", "--claim", "x", "--format", "both", "--output", "r.json"],
        ["investigate", "--claim", "x", "--format", "json", "--output", "r.md"],
        ["investigate", "--claim", "x", "--format", "markdown", "--output", "r.json"],
        ["investigate", "--claim", "x", "--format", "json", "--output", "no-extension"],
    ],
)
def test_input_validation_errors_return_exit_2(argv: list[str], tmp_path: pathlib.Path) -> None:
    out_dir = tmp_path / "should-not-exist"
    needs_out = "--out" not in argv and "--output" not in argv
    code = cli.main([*argv, "--out", str(out_dir)] if needs_out else argv)
    assert code == EXIT_INPUT_ERROR
    assert not out_dir.exists()


def test_missing_and_non_regular_paths_return_exit_2(tmp_path: pathlib.Path, capsys) -> None:
    existing_file = tmp_path / "plain.txt"
    existing_file.write_text("not a dir", encoding="utf-8")
    cases = [
        ["investigate", "--claim", "x", "--fixtures", str(tmp_path / "missing.json")],
        ["investigate", "--claim", "x", "--fixtures", str(tmp_path)],
        ["investigate", "--claim", "x", "--request", str(tmp_path / "missing-req.json")],
        ["investigate", "--claim", "x", "--request", str(tmp_path)],
        ["investigate", "--claim", "x", "--out", str(existing_file)],
        ["investigate", "--claim", "x", "--format", "json", "--output", str(tmp_path)],
    ]
    for argv in cases:
        assert cli.main(argv) == EXIT_INPUT_ERROR
        err = capsys.readouterr().err
        assert err.startswith("error:") and len(err.strip()) > 7


def test_conflicting_request_and_subject_return_exit_2(tmp_path: pathlib.Path, capsys) -> None:
    req = _write_request(tmp_path)
    assert cli.main(["investigate", "--claim", "x", "--request", str(req), "--subject", "s"]) == 2
    assert "--subject cannot be combined with --request" in capsys.readouterr().err


@pytest.mark.parametrize(
    "bad_json",
    [
        "{not json",
        "[1, 2, 3]",
        '{"request_id": "req-x"}',
        '{"request_id": "req-x", "subject": "s", "question": "q", "created_at": "bad"}',
        '{"request_id": "req-x", "subject": "s", "question": "q", "created_at": "2026-09-26T02:00:00Z", "extra": 1}',
        '{"request_id": "req-x", "request_id": "req-y", "subject": "s", "question": "q", "created_at": "2026-09-26T02:00:00Z"}',
        '{"request_id": "req-x", "subject": "s", "question": "q", "created_at": "2026-09-26T02:00:00Z", "scope_tags": NaN}',
    ],
)
def test_malformed_request_json_returns_exit_2(tmp_path: pathlib.Path, bad_json: str) -> None:
    req = tmp_path / "bad-request.json"
    req.write_text(bad_json, encoding="utf-8")
    assert cli.main(["investigate", "--claim", "x", "--request", str(req)]) == EXIT_INPUT_ERROR


def test_oversized_request_and_claim_limit_return_exit_2(tmp_path: pathlib.Path) -> None:
    big = tmp_path / "big.json"
    big.write_bytes(b" " * (1_048_576 + 1))
    assert cli.main(["investigate", "--claim", "x", "--request", str(big)]) == EXIT_INPUT_ERROR
    with pytest.raises(InvestigationInputError, match="too many --claim"):
        InvestigationSpec(claims=tuple(f"claim {i}" for i in range(101)))
    with pytest.raises(InvestigationInputError, match="exceeds 4096 bytes"):
        InvestigationSpec(claims=("x" * 4097,))
    with pytest.raises(InvestigationInputError, match="sequences of strings"):
        InvestigationSpec(claims="bare string")  # type: ignore[arg-type]
    with pytest.raises(InvestigationInputError, match="sequences of strings"):
        InvestigationSpec(target_urls="https://example.com")  # type: ignore[arg-type]


def test_unknown_flags_and_conflicting_out_options_exit_2_via_subprocess() -> None:
    for extra in (
        ["--claim", "x", "--bogus"],
        ["investigate", "--claim", "x", "--format", "yaml"],
        ["investigate", "--claim", "x", "--out", "a", "--output", "b.json"],
    ):
        argv = extra if extra[0] == "investigate" else ["investigate", *extra]
        res = _run_cli(*argv)
        assert res.returncode == EXIT_INPUT_ERROR
        assert "usage:" in res.stderr


# ---------------------------------------------------------------------------
# Contract / IO failures (exit 1)
# ---------------------------------------------------------------------------


def test_corrupt_bundle_and_payload_hash_mismatch_return_exit_1(tmp_path: pathlib.Path, capsys) -> None:
    bad_manifest = tmp_path / "bad-bundle.json"
    bad_manifest.write_text('{"schema": "wrong", "fixtures": []}', encoding="utf-8")
    assert cli.main(["investigate", "--claim", "x", "--fixtures", str(bad_manifest)]) == 1
    assert "error:" in capsys.readouterr().err

    bundle = load_fixture_bundle(I2_BUNDLE)
    manifest = _write_bundle(tmp_path / "tampered", bundle)
    live = bundle.get("fix-live-original")
    (tmp_path / "tampered" / live.content_file).write_bytes(b"<html>tampered bytes</html>")
    assert cli.main(["investigate", "--claim", "x", "--fixtures", str(manifest)]) == 1
    assert "sha256 mismatch" in capsys.readouterr().err


def test_export_oserror_and_symlink_destination_return_exit_1(tmp_path: pathlib.Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("file, not directory", encoding="utf-8")
    res = _run_cli(
        "investigate", "--claim", "x", "--format", "json",
        "--output", str(blocker / "child" / "report.json"),
    )
    assert res.returncode == EXIT_EXECUTION_ERROR and "error:" in res.stderr

    victim = tmp_path / "victim.json"
    victim.write_text("unchanged", encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(victim)
    res_link = _run_cli(
        "investigate", "--claim", "x", "--format", "json", "--output", str(link),
    )
    assert res_link.returncode == EXIT_EXECUTION_ERROR
    assert victim.read_text(encoding="utf-8") == "unchanged"


def test_input_symlinks_and_self_overwrite_return_exact_exit_2(tmp_path: pathlib.Path) -> None:
    bundle_link = tmp_path / "bundle-link.json"
    bundle_link.symlink_to(I2_BUNDLE)
    res_bundle = _run_cli("investigate", "--claim", "x", "--fixtures", str(bundle_link))
    assert res_bundle.returncode == EXIT_INPUT_ERROR and "symlink" in res_bundle.stderr

    req_path = _write_request(tmp_path)
    req_link = tmp_path / "req-link.json"
    req_link.symlink_to(req_path)
    res_req = _run_cli("investigate", "--claim", "x", "--request", str(req_link))
    assert res_req.returncode == EXIT_INPUT_ERROR and "symlink" in res_req.stderr

    # --output must never overwrite --request or --fixtures inputs.
    res_self_req = _run_cli(
        "investigate", "--claim", "x", "--request", str(req_path),
        "--format", "json", "--output", str(req_path),
    )
    assert res_self_req.returncode == EXIT_INPUT_ERROR
    assert json.loads(req_path.read_text(encoding="utf-8"))["request_id"] == "req-i6-cli"

    bundle_dir = tmp_path / "self-bundle"
    manifest = _write_bundle(bundle_dir, load_fixture_bundle(I2_BUNDLE))
    before = manifest.read_bytes()
    res_self_fx = _run_cli(
        "investigate", "--claim", "x", "--fixtures", str(manifest),
        "--format", "json", "--output", str(manifest),
    )
    assert res_self_fx.returncode == EXIT_INPUT_ERROR
    assert manifest.read_bytes() == before

    # Hardlink alias to the request file is also rejected via os.path.samefile.
    hardlink = tmp_path / "req-hardlink.json"
    os.link(req_path, hardlink)
    assert cli.main([
        "investigate", "--claim", "x", "--request", str(req_path),
        "--format", "json", "--output", str(hardlink),
    ]) == EXIT_INPUT_ERROR


def test_output_single_file_ignores_non_directory_default_out_cwd(tmp_path: pathlib.Path) -> None:
    (tmp_path / "out").write_text("regular file named out", encoding="utf-8")
    target = tmp_path / "single.json"
    res = _run_cli(
        "investigate", "--claim", "x", "--as-of", AS_OF,
        "--format", "json", "--output", str(target), cwd=tmp_path,
    )
    assert res.returncode == 0, res.stderr
    assert target.is_file() and (tmp_path / "out").is_file()


def test_contract_error_during_recovery_maps_to_exit_1(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    from trustforge.investigation_recovery import InvestigationRecoveryError

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise InvestigationRecoveryError("simulated I3 contract violation")

    monkeypatch.setattr("trustforge.investigation_cli.recover_request", _boom)
    code = run_cli(_parse_args(["investigate", "--claim", "x"]))
    assert code == EXIT_EXECUTION_ERROR
    assert "simulated I3 contract violation" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Security: no token, prompt echo, Authorization header, or env secret leakage
# ---------------------------------------------------------------------------


def _parse_args(argv: list[str]) -> Any:
    """Build the real ``investigate`` Namespace by intercepting its handler."""
    captured: dict[str, Any] = {}
    orig = cli.cmd_investigate

    def _capture(ns: Any) -> int:
        captured["ns"] = ns
        return 0

    cli.cmd_investigate = _capture  # type: ignore[assignment]
    try:
        # cli.main() binds func=cmd_investigate when building the parser at call time.
        cli.main(argv)
    finally:
        cli.cmd_investigate = orig  # type: ignore[assignment]
    return captured["ns"]


@pytest.mark.parametrize(
    ("url", "secret"),
    [
        ("https://user:topsecretpw123@example.com/hook", "topsecretpw123"),
        ("https:/user:topsecretpw123@example.com/hook", "topsecretpw123"),
        ("https:///user:topsecretpw123@example.com/hook", "topsecretpw123"),
        ("https:\\user:topsecretpw123@example.com/hook", "topsecretpw123"),
        ("HTTPS://user:topsecretpw123@example.com/hook", "topsecretpw123"),
        ("https://example.com/hook?access_token=ghp_1234567890abcdefghij", "ghp_1234567890abcdefghij"),
        ("https://example.com/hook?%61pi_key=sk-ant-abcdef1234567890", "sk-ant-abcdef1234567890"),
        ("https://example.com/%zz?token=super-secret-token-value", "super-secret-token-value"),
        ("https://example.com/callback#id_token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcdef123456", "eyJhbGciOiJIUzI1NiJ9"),
        ("https://example.com/?X-Amz-Signature=deadbeefcafebabe123456", "deadbeefcafebabe123456"),
        ("https://example.com/#/callback?token=router-secret-123", "router-secret-123"),
        ("https://example.com/?%2561pi_key=double-encoded-123", "double-encoded-123"),
        ("https://example.com/?next=https%3A%2F%2Fevil.example%2F%3Ftoken%3Dnested-secret-123", "nested-secret-123"),
        ("https://example.com/?next=https://evil.example/cb?secretkey=nested-plain-123", "nested-plain-123"),
        ("https://example.com/?redirect=token%3Dvalue-encoded-123", "value-encoded-123"),
        ("https://example.com/?a%26token%3Dkey-inject-123=x", "key-inject-123"),
        ("https://example.com/?api+key=space-key-123", "space-key-123"),
        ("https://example.com/?myapi_key=variant-123", "variant-123"),
        ("https://example.com/?credential=variant-123", "variant-123"),
        ("https://example.com/?aws_credential=variant-123", "variant-123"),
        ("https://example.com/?authtoken=variant-123", "variant-123"),
        ("https://example.com/?secretkey=variant-123", "variant-123"),
        ("https://example.com/?sessionkey=variant-123", "variant-123"),
        ("https://example.com/?%2525252561pi_key=too-deep-123", "too-deep-123"),
    ],
)
def test_secret_bearing_urls_rejected_without_echoing_secret(
    url: str, secret: str, capsys
) -> None:
    code = cli.main(["investigate", "--claim", "x", "--url", url, "--out", "unused"])
    err = capsys.readouterr().err
    assert code == EXIT_INPUT_ERROR
    assert secret not in err
    assert "error:" in err


def test_fixture_bundle_with_secret_url_fails_closed_without_leak(tmp_path: pathlib.Path, capsys) -> None:
    base = load_fixture_bundle(I2_BUNDLE)
    timeout_fx = base.get("fix-unresolved-timeout")
    leaked = "ghp_abcdefghijklmnopqrstuvwxyz123456"
    bad_fx = replace(timeout_fx, requested_url=f"{STATUS_URL}?token={leaked}")
    bad_bundle = replace(
        base,
        fixtures=tuple(bad_fx if f.fixture_id == timeout_fx.fixture_id else f for f in base.fixtures),
    )
    manifest = _write_bundle(tmp_path / "secret-bundle", bad_bundle)
    res = _run_cli("investigate", "--claim", "x", "--fixtures", str(manifest))
    assert res.returncode == EXIT_EXECUTION_ERROR
    assert leaked not in res.stderr and leaked not in res.stdout


def test_diagnostics_redact_authorization_tokens_and_runtime_env_secrets(
    monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    sentinels = {
        "AWS_SECRET_ACCESS_KEY": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        "AUTHORIZATION": "Bearer sk-live-abcdefghijklmnop123456",
        "TRUSTFORGE_TEST_TOKEN": "ghp_9876543210zyxwvutsrqponmlkjihgfedcba",
    }
    for key, value in sentinels.items():
        monkeypatch.setenv(key, value)

    def _leaky_failure(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(
            "upstream failed: Authorization: Bearer sk-live-abcdefghijklmnop123456 "
            f"AWS_SECRET_ACCESS_KEY={sentinels['AWS_SECRET_ACCESS_KEY']} "
            f"token={sentinels['TRUSTFORGE_TEST_TOKEN']}\x1b[31m\nforged-line"
        )

    monkeypatch.setattr("trustforge.investigation_cli.recover_request", _leaky_failure)
    out_dir = pathlib.Path("unused-redaction-dir")
    code = run_cli(_parse_args(["investigate", "--claim", "secret prompt text", "--out", str(out_dir)]))
    captured = capsys.readouterr()
    assert code == EXIT_EXECUTION_ERROR
    combined = captured.out + captured.err
    for secret in (*sentinels.values(), "sk-live-abcdefghijklmnop123456", "ghp_9876543210zyxwvutsrqponmlkjihgfedcba"):
        assert secret not in combined
    assert "\x1b" not in combined and "forged-line" in combined
    assert "[REDACTED]" in combined
    assert not out_dir.exists()


def test_redact_diagnostic_patterns_and_bounds() -> None:
    pem = (
        "-----BEGIN RSA " "PRIVATE " "KEY-----\nMIItest\n-----END RSA " "PRIVATE " "KEY-----"
    )
    aws_key = "AKIA" "IOSFODNN7EXAMPLE"
    jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    pw_field = "pass" "word='hunter2 secret'"
    basic_b64 = "dXNlcjpzdXBlcnNlY3JldHB3"
    stripe_key = "sk_" "live_1234567890abcdef"
    slack_key = "xox" "b-123456-abcdef"
    short_key = "sk-" "abcdef1234"
    text = redact_diagnostic(
        f"{aws_key} {jwt} {pem} {pw_field} https://u:p@h/x "
        f"Authorization: Basic {basic_b64} {stripe_key} {slack_key} {short_key}"
    )
    for secret in (
        aws_key, "eyJhbGci", "MIItest", "hunter2", "u:p@",
        basic_b64, "dXNlcjp", stripe_key, slack_key, short_key,
    ):
        assert secret not in text
    assert len(redact_diagnostic("x" * 5000).encode("utf-8")) <= 1000
    for cap in (0, 1, 2, 3, 4, 5):
        assert len(redact_diagnostic("秘密x" * 50, max_bytes=cap).encode("utf-8")) <= cap
    with pytest.raises(InvestigationInputError):
        validate_url("https://example.com/?refresh_token=abc")
    with pytest.raises(InvestigationInputError):
        validate_url("https://example.com/?a=1;api_key=abc")
    with pytest.raises(InvestigationInputError):
        validate_as_of("not-a-time")


def test_validate_url_strips_fragment_and_normalizes_scheme_host() -> None:
    assert validate_url("HTTPS://Example.COM:443/CaseSensitive?a=1#section") == (
        "https://example.com:443/CaseSensitive?a=1"
    )
    assert validate_url("https://example.com/notice#top") == "https://example.com/notice"


# ---------------------------------------------------------------------------
# Offline guarantee, package ownership, programmatic API, Market Mode regression
# ---------------------------------------------------------------------------


def test_module_has_no_network_imports_and_runs_with_network_calls_blocked(tmp_path: pathlib.Path) -> None:
    text = SRC_CLI.read_text(encoding="utf-8")
    for banned in ("socket", "urllib", "requests", "httpx", "aiohttp", "http.client", "ssl", "boto3"):
        assert f"import {banned}" not in text and f"from {banned}" not in text

    out = tmp_path / "blocked-net"
    code = (
        "import socket, urllib.request, sys\n"
        "def _blocked(*a, **k): raise AssertionError('network access attempted')\n"
        "socket.socket.connect = _blocked\n"
        "socket.create_connection = _blocked\n"
        "socket.getaddrinfo = _blocked\n"
        "urllib.request.urlopen = _blocked\n"
        "from trustforge.cli import main\n"
        f"sys.exit(main({['investigate', '--claim', 'Aurora v2.4', '--url', LIVE_URL, '--fixtures', str(I2_BUNDLE), '--as-of', AS_OF, '--out', str(out)]!r}))\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT), capture_output=True, text=True, timeout=60,
        env={"PYTHONPATH": f"{ROOT / 'src'}:{ROOT}", "PATH": "/usr/bin:/bin"},
    )
    assert res.returncode == 0, res.stderr
    assert (out / JSON_FILENAME).is_file()


def test_package_ownership_covers_new_module_and_tests() -> None:
    spec = importlib.util.spec_from_file_location(
        "build_package_inventory_i6", ROOT / "scripts" / "build_package_inventory.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    rules = mod._rules(mod.load_manifest(ROOT / "qa" / "package-ownership.json"))
    assert mod.classify("src/trustforge/investigation_cli.py", rules)[0] == "platform"
    assert "platform" in mod.classify_test("tests/test_investigation_cli.py", rules)[0]


def test_programmatic_api_for_i7_and_quiet_mode(tmp_path: pathlib.Path, capsys) -> None:
    spec = InvestigationSpec(
        claims=("Aurora Protocol v2.4 upgrade activates on 2026-10-15.",),
        target_urls=(LIVE_URL,),
        fixtures_path=I2_BUNDLE,
        as_of=AS_OF,
        export_format="json",
        out_dir=tmp_path / "api",
        fail_on_unresolved=True,
    )
    result = run_investigation(spec)
    assert result.exit_code == EXIT_OK and result.document.summary.verified == 1
    assert [p.name for p in result.written_files] == [JSON_FILENAME]

    unresolved = run_investigation(
        InvestigationSpec(
            claims=("Unverifiable claim",), as_of=AS_OF,
            out_dir=tmp_path / "api-unresolved", fail_on_unresolved=True,
        )
    )
    assert unresolved.exit_code == EXIT_UNRESOLVED and len(unresolved.written_files) == 2

    doc = build_report(spec, bundle=load_fixture_bundle(I2_BUNDLE))
    written = export_report(doc, export_format="markdown", output_path=tmp_path / "api" / "r.md")
    assert written[0].read_text(encoding="utf-8") == doc.to_markdown()
    with pytest.raises(InvestigationInputError):
        export_report(doc, export_format="both", output_path=tmp_path / "api" / "r.json")

    assert cli.main(["investigate", "--claim", "x", "--as-of", AS_OF, "--quiet", "--out", str(tmp_path / "q")]) == 0
    assert capsys.readouterr().out == ""


def test_market_analysis_mode_analyze_not_regressed(tmp_path: pathlib.Path) -> None:
    out = tmp_path / "market"
    res = _run_cli(
        "analyze", "--coin", "BTC", "--query", "分析 BTC 過去兩週市場狀況",
        "--type", "multi_source", "--offline", "--quiet", "--out", str(out),
    )
    assert res.returncode == 0, res.stderr
    assert (out / "report.md").is_file()
    evidence = json.loads((out / "evidence.json").read_text(encoding="utf-8"))
    assert isinstance(evidence, list) and len(evidence) > 0
    assert (out / "execution_log.jsonl").is_file()

    # Existing CLI validation behavior remains intact.
    assert cli.main(["analyze", "--coin", "BTC", "--type", "comparison", "--offline", "--quiet"]) == 2
    assert cli.main(["analyze", "--coin", "DOGE", "--offline", "--quiet"]) == 2


def test_string_io_summary_and_error_streams(tmp_path: pathlib.Path) -> None:
    args = _parse_args([
        "investigate", "--claim", "Aurora v2.4", "--url", LIVE_URL,
        "--fixtures", str(I2_BUNDLE), "--as-of", AS_OF, "--out", str(tmp_path / "streams"),
    ])
    out, err = io.StringIO(), io.StringIO()
    assert run_cli(args, stdout=out, stderr=err) == 0
    assert "verified [E3]" in out.getvalue() and err.getvalue() == ""


# ---------------------------------------------------------------------------
# Review hardening: claim–URL isolation, narrowed timeline, safe IO & controls
# ---------------------------------------------------------------------------


def test_unbound_claim_never_scans_bundle_and_mixed_batch_exit_3(tmp_path: pathlib.Path) -> None:
    out = tmp_path / "mixed-unbound"
    res = _run_cli(
        "investigate",
        "--claim", "Completely unrelated unannounced protocol claim.",
        "--claim", "Aurora Protocol v2.4 upgrade activates on 2026-10-15T00:00:00Z at block 8,400,000.",
        "--url", LIVE_URL,
        "--fixtures", str(I2_BUNDLE), "--as-of", AS_OF,
        "--fail-on-unresolved", "--out", str(out),
    )
    assert res.returncode == 3, res.stderr
    doc, md, _ = _load_export(out)
    by_text = {c.text: c for c in doc.claims}
    unrelated = by_text["Completely unrelated unannounced protocol claim."]
    bound = by_text["Aurora Protocol v2.4 upgrade activates on 2026-10-15T00:00:00Z at block 8,400,000."]
    assert unrelated.status == "unresolved" and unrelated.has_sourced_evidence is False
    assert unrelated.evidences == () and unrelated.recovery.target_urls == ()
    assert bound.status == "verified" and bound.evidence_level == "E3"
    assert doc.summary.verified == 1 and doc.summary.unresolved == 1
    assert "unresolved" in md and "Verified" in md

    # Claim-only invocation (no --url anywhere) must also stay unresolved.
    solo = run_investigation(
        InvestigationSpec(
            claims=("Aurora Protocol v2.4 upgrade activates on 2026-10-15.",),
            fixtures_path=I2_BUNDLE, as_of=AS_OF, out_dir=tmp_path / "solo-unbound",
        )
    )
    assert solo.document.claims[0].status == "unresolved"
    assert solo.document.claims[0].has_sourced_evidence is False


def test_multi_claim_url_bindings_isolate_evidence_across_claims(tmp_path: pathlib.Path) -> None:
    out = tmp_path / "isolated"
    res = _run_cli(
        "investigate",
        "--claim", "Aurora draft activates on 2026-10-15.",
        "--url", DRAFT_URL, "--url", DRAFT_B_URL,
        "--claim", "Aurora legacy v1.9 maintenance starts 2026-08-15.",
        "--url", LEGACY_URL,
        "--fixtures", str(I3_BUNDLE), "--as-of", AS_OF, "--out", str(out),
    )
    assert res.returncode == 0, res.stderr
    doc, _, _ = _load_export(out)
    by_text = {c.text: c for c in doc.claims}
    draft = by_text["Aurora draft activates on 2026-10-15."]
    legacy = by_text["Aurora legacy v1.9 maintenance starts 2026-08-15."]
    assert draft.status == "unresolved"
    assert legacy.status == "verified" and legacy.evidence_level == "E3"
    assert {s.snapshot_id for s in doc.timeline} == {
        "snap-rec-draft-search", "snap-rec-draft-quote-a", "snap-rec-draft-quote-b",
        "snap-rec-legacy-mirror", "snap-rec-legacy-archive",
    }


def test_ambiguous_claim_url_pairing_rejected_exit_2(tmp_path: pathlib.Path, capsys) -> None:
    assert cli.main(["investigate", "--url", LIVE_URL, "--claim", "A"]) == EXIT_INPUT_ERROR
    assert "before the first --claim" in capsys.readouterr().err
    with pytest.raises(InvestigationInputError, match="explicit per-claim URL bindings"):
        InvestigationSpec(claims=("A", "B"), target_urls=(LIVE_URL,))
    with pytest.raises(InvestigationInputError, match="either cases or claims"):
        InvestigationSpec(cases=(ClaimTarget(text="A", target_urls=(LIVE_URL,)),), claims=("B",))
    with pytest.raises(InvestigationInputError, match="duplicate --claim"):
        InvestigationSpec(cases=(ClaimTarget(text="A"), ClaimTarget(text="A")))


def test_timeline_narrowed_to_cited_and_same_origin_closure(tmp_path: pathlib.Path) -> None:
    gone = run_investigation(
        InvestigationSpec(
            claims=("Incident status?",), target_urls=(STATUS_URL,),
            fixtures_path=I3_BUNDLE, as_of=AS_OF, out_dir=tmp_path / "narrow-timeout",
        )
    )
    assert gone.document.claims[0].status == "unresolved"
    assert gone.document.timeline == () and gone.document.summary.snapshot_count == 0

    legacy = run_investigation(
        InvestigationSpec(
            claims=("Legacy maintenance?",), target_urls=(LEGACY_URL,),
            fixtures_path=I3_BUNDLE, as_of=AS_OF, out_dir=tmp_path / "narrow-legacy",
        )
    )
    assert {t.snapshot_id for t in legacy.document.timeline} == {
        "snap-rec-legacy-mirror", "snap-rec-legacy-archive",
    }


def test_control_characters_rejected_and_argparse_sanitized(tmp_path: pathlib.Path, capsys) -> None:
    for bad in ("bad\x1b[31mclaim", "bad\x9b31m", "bad\x07bell", "bad\nline"):
        assert cli.main(["investigate", "--claim", bad]) == EXIT_INPUT_ERROR
        assert "control characters" in capsys.readouterr().err
    assert cli.main(["investigate", "--claim", "x", "--subject", "bad\x00subject"]) == 2
    capsys.readouterr()

    bad_req = _write_request(tmp_path, {**_request_dict(), "subject": "bad\x1bsubject"})
    assert cli.main(["investigate", "--claim", "x", "--request", str(bad_req)]) == 2
    capsys.readouterr()

    extra_env = _write_request(tmp_path, {"request": _request_dict(), "extra": 1})
    assert cli.main(["investigate", "--claim", "x", "--request", str(extra_env)]) == 2
    assert "envelope" in capsys.readouterr().err

    res = _run_cli("investigate", "--claim", "x", "--bogus\x1b[31m")
    assert res.returncode == 2 and "\x1b" not in res.stderr and "usage:" in res.stderr

    # Summary output sanitizes C0/C1/ANSI control characters in written paths.
    ansi_dir = tmp_path / "out\x1b[31m"
    ns = _parse_args([
        "investigate", "--claim", "x", "--as-of", AS_OF, "--format", "json",
        "--output", str(ansi_dir / "r.json"),
    ])
    out_buf, err_buf = io.StringIO(), io.StringIO()
    assert run_cli(ns, stdout=out_buf, stderr=err_buf) == 0
    assert "\x1b" not in out_buf.getvalue() and "wrote " in out_buf.getvalue()


def test_export_uses_write_atomic_and_request_uses_read_regular_file(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    from trustforge import safe_fs

    calls: list[tuple[str, bool]] = []
    real_write = safe_fs.write_atomic

    def _spy_write(path: pathlib.Path, encoded: bytes, *, immutable: bool) -> None:
        calls.append((pathlib.Path(path).name, immutable))
        real_write(path, encoded, immutable=immutable)

    monkeypatch.setattr("trustforge.investigation_cli.write_atomic", _spy_write)
    out = tmp_path / "atomic-out"
    assert cli.main([
        "investigate", "--claim", "Aurora v2.4", "--url", LIVE_URL,
        "--fixtures", str(I2_BUNDLE), "--as-of", AS_OF, "--out", str(out),
    ]) == 0
    capsys.readouterr()
    assert sorted(calls) == [(JSON_FILENAME, False), (MARKDOWN_FILENAME, False)]
    assert sorted(p.name for p in out.iterdir()) == sorted([JSON_FILENAME, MARKDOWN_FILENAME])

    read_calls: list[int | None] = []
    real_read = safe_fs.read_regular_file

    def _spy_read(path: pathlib.Path, *, maximum_bytes: int | None = None):
        read_calls.append(maximum_bytes)
        return real_read(path, maximum_bytes=maximum_bytes)

    monkeypatch.setattr("trustforge.investigation_cli.read_regular_file", _spy_read)
    req = _write_request(tmp_path)
    assert cli.main([
        "investigate", "--claim", "x", "--request", str(req), "--as-of", AS_OF,
        "--format", "json", "--output", str(tmp_path / "r.json"),
    ]) == 0
    assert read_calls == [1_048_576]


# ---------------------------------------------------------------------------
# Final review hardening: raw bundle URL secrets, /var alias, export preflight
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_url",
    [
        "HTTPS://user:FixtureSecretPw888@example.com/hook",
        "https:/user:FixtureSecretPw888@example.com/hook",
        "https:\\user:FixtureSecretPw888@example.com/hook",
        "https:///user:FixtureSecretPw888@example.com/hook",
        "ftp://user:FixtureSecretPw888@example.com/hook",
        "ws://user:FixtureSecretPw888@example.com/hook",
        "http:user:FixtureSecretPw888@example.com/hook",
    ],
)
def test_fixture_raw_json_userinfo_variants_never_leak_password(
    tmp_path: pathlib.Path, raw_url: str
) -> None:
    bundle = load_fixture_bundle(I2_BUNDLE)
    root = tmp_path / "raw-secret-bundle"
    _write_bundle(root, bundle)
    manifest = root / "bundle.json"
    data = bundle.to_dict()
    target = next(f for f in data["fixtures"] if f["fixture_id"] == "fix-unresolved-timeout")
    target["requested_url"] = raw_url
    manifest.write_text(json.dumps(data), encoding="utf-8")

    res = _run_cli("investigate", "--claim", "x", "--fixtures", str(manifest))
    assert res.returncode == EXIT_EXECUTION_ERROR
    assert "FixtureSecretPw888" not in res.stderr and "FixtureSecretPw888" not in res.stdout
    assert "redact_diagnostic" not in res.stderr
    redacted = redact_diagnostic(f"validate_source_url failed for {raw_url!r}")
    assert "FixtureSecretPw888" not in redacted and "[REDACTED]@" in redacted


@pytest.mark.skipif(
    not (sys.platform == "darwin" and pathlib.Path("/var").is_symlink()),
    reason="requires macOS /var -> /private/var platform alias",
)
def test_macos_unresolved_var_alias_reads_request_and_bundle(tmp_path: pathlib.Path) -> None:
    resolved_root = tmp_path.resolve()
    assert resolved_root.parts[1:2] == ("private",) or resolved_root.parts[1:2] == ("var",)
    var_root = (
        pathlib.Path("/var", *resolved_root.parts[3:])
        if resolved_root.parts[1:2] == ("private",)
        else resolved_root
    )
    req_path = _write_request(tmp_path)
    unresolved_req = var_root / req_path.name
    assert str(unresolved_req).startswith("/var/") and unresolved_req.is_file()

    out_file = tmp_path / "via-var.json"
    assert cli.main([
        "investigate", "--claim", "x", "--request", str(unresolved_req),
        "--as-of", AS_OF, "--format", "json", "--output", str(out_file),
    ]) == 0
    InvestigationReportDocument.from_canonical_bytes(out_file.read_bytes())

    var_bundle = var_root / "bundle-alias"
    _write_bundle(var_bundle, load_fixture_bundle(I2_BUNDLE))
    assert cli.main([
        "investigate", "--claim", "Aurora v2.4", "--url", LIVE_URL,
        "--fixtures", str(var_bundle / "bundle.json"), "--as-of", AS_OF,
        "--format", "json", "--output", str(tmp_path / "bundle-via-var.json"),
    ]) == 0

    # Self-overwrite comparison also normalizes the /var alias.
    assert cli.main([
        "investigate", "--claim", "x", "--request", str(req_path),
        "--format", "json", "--output", str(unresolved_req),
    ]) == EXIT_INPUT_ERROR


def test_export_report_preflights_all_targets_before_writing_any(tmp_path: pathlib.Path) -> None:
    doc = build_report(InvestigationSpec(claims=("x",), as_of=AS_OF))
    out = tmp_path / "preflight"
    out.mkdir()
    md_path = out / MARKDOWN_FILENAME
    md_path.write_text("OLD MARKDOWN", encoding="utf-8")
    victim = tmp_path / "victim.json"
    victim.write_text("VICTIM", encoding="utf-8")
    (out / JSON_FILENAME).symlink_to(victim)

    with pytest.raises(OSError, match="non-regular path"):
        export_report(doc, export_format="both", out_dir=out)
    assert md_path.read_text(encoding="utf-8") == "OLD MARKDOWN"
    assert victim.read_text(encoding="utf-8") == "VICTIM"


def test_url_scope_matching_normalizes_fixture_host_case_and_fragment(tmp_path: pathlib.Path) -> None:
    base = load_fixture_bundle(I2_BUNDLE)
    live = base.get("fix-live-original")
    assert live.snapshot is not None
    mixed_url = "https://AURORA.FIXTURE.INVALID/announcements/2026-09-25-upgrade#readme"
    mixed_live = replace(
        live,
        requested_url=mixed_url,
        canonical_url=mixed_url,
        snapshot=replace(live.snapshot, uri=mixed_url),
    )
    bundle = replace(base, bundle_id="bundle-mixed-case", fixtures=(mixed_live,), relations=())
    manifest = _write_bundle(tmp_path / "mixed-case", bundle)

    res = _run_cli(
        "investigate", "--claim", "Aurora v2.4 upgrade", "--url", LIVE_URL,
        "--fixtures", str(manifest), "--as-of", AS_OF, "--out", str(tmp_path / "mixed-out"),
    )
    assert res.returncode == 0, res.stderr
    doc, _, _ = _load_export(tmp_path / "mixed-out")
    assert doc.claims[0].status == "verified" and doc.claims[0].evidence_level == "E3"
    assert doc.claims[0].recovery is not None and doc.claims[0].recovery.is_original_source is True


def test_spec_from_args_without_events_rejects_multi_claim_url_broadcast(
    tmp_path: pathlib.Path, capsys
) -> None:
    ns = cli.argparse.Namespace(
        cmd="investigate", claim=["Claim A", "Claim B"], url=[LIVE_URL],
        request=None, subject=None, fixtures=None, as_of=AS_OF,
        format="both", out=str(tmp_path / "no-events"), output=None,
        fail_on_unresolved=False, quiet=True,
    )
    assert run_cli(ns) == EXIT_INPUT_ERROR
    assert "explicit per-claim URL bindings" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("url", "secret"),
    [
        ("https://example.com/?ｔｏｋｅｎ=fullwidth-secret-123", "fullwidth-secret-123"),
        ("https://example.com/?to\u200bken=zerowidth-secret-123", "zerowidth-secret-123"),
        ("https://example.com/?api\ufeff_key=bom-secret-123", "bom-secret-123"),
        ("https://example.com/?token＝fullwidth-eq-123", "fullwidth-eq-123"),
    ],
)
def test_fullwidth_and_zero_width_secret_param_variants_rejected(
    url: str, secret: str, capsys
) -> None:
    assert cli.main(["investigate", "--claim", "x", "--url", url]) == EXIT_INPUT_ERROR
    err = capsys.readouterr().err
    assert secret not in err and "credential/secret parameters" in err
