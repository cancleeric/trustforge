"""Investigation Mode I7: golden-set acceptance and offline QA runner (#1464).

Reproducible, offline QA harness over the I6 CLI pipeline
(:mod:`trustforge.investigation_cli`) and the I3/I5 Python API
(:mod:`trustforge.investigation_recovery` / :mod:`trustforge.investigation_report`).

For each golden case in ``golden_set_v1/manifest.json`` the runner:
- validates the manifest schema, exact category distribution, and case inputs;
- loads and hash-verifies the case's I2 fixture bundle (or no bundle at all);
- executes I6 ``run_investigation`` (or I3 ``recover_request`` +
  I5 ``build_report_from_recovery`` when caller-supplied E0 inference / E4
  reproduction inputs are declared), measuring wall-clock latency in ms;
- checks semantic expectations (claim status, E-level, settled rung, group
  counts, unknown reasons, stances, ladder attempts, exit code, export parity)
  plus the pinned SHA-256 digest of ``document.to_canonical_bytes()``;
- audits every cited snapshot for existence in the bundle/timeline, payload
  SHA-256 + verbatim excerpt verification, URI/timestamp traceability, and
  claim/URL-scope relevance (``citation_validity >= 0.95``, target 100%);
- audits ``is_original_source=True`` across evidence, attempts, and timeline
  (only standalone live ``E3`` may carry it -> 0 mislabels allowed);
- audits affirmative conclusions (``verified`` / ``corroborated``) so no claim
  without hash-verified sourced evidence or below independence thresholds can
  emit an affirmative conclusion (0 unsupported affirmatives allowed).

Filesystem IO is confined to loading the manifest/bundles and writing QA
evidence artifacts; no network modules are imported anywhere in this module.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, ClassVar, Mapping, Sequence, TextIO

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
    build_request_and_claims,
    export_report,
    load_bundle,
    redact_diagnostic,
    run_investigation,
    validate_as_of,
    validate_url,
)
from trustforge.investigation_contract import (
    CLAIM_STATUSES,
    EVIDENCE_LEVELS,
    InvestigationContractError,
    InvestigationRequest,
    SourceRelation,
    canonical_json_bytes,
)
from trustforge.investigation_fixtures import (
    FixtureBundle,
    SourceFixture,
    sha256_digest,
)
from trustforge.investigation_golden_audit import (
    CitationCheck,
    audit_citations,
    audit_original_source_mislabels,
    audit_timeline_closure,
    audit_unsupported_affirmatives,
    same_origin_closure_sids,
    scope_fixtures,
)
from trustforge.investigation_recovery import (
    RECOVERY_RUNGS,
    REPRODUCTION_RUNG,
    InferenceInput,
    RecoveryBatchResult,
    ReproductionInput,
    recover_request,
)
from trustforge.investigation_recovery_models import fixture_url_components
from trustforge.investigation_report import (
    InvestigationReportDocument,
    build_report_from_recovery,
)
from trustforge.investigation_report_models import (
    GROUP_SUMMARY_KEYS,
    STANCES,
    UNKNOWN_REASONS,
    ClaimReport,
)
from trustforge.safe_fs import read_regular_file, write_atomic

GOLDEN_SET_SCHEMA = "trustforge.investigation.golden_set/v1"
GOLDEN_QA_REPORT_SCHEMA = "trustforge.investigation.golden_qa/v1"

CATEGORY_TARGETS: Mapping[str, int] = MappingProxyType(
    {
        "live_source": 5,
        "deleted_archive_source": 5,
        "duplicated_coverage": 3,
        "contradictory": 3,
        "insufficient_evidence": 2,
        "unresolved": 2,
    }
)
MIN_CITATION_VALIDITY = 0.95
DEFAULT_GOLDEN_SET_PATH = "tests/fixtures/investigation/golden_set_v1/manifest.json"
DEFAULT_QA_OUT_DIR = "out/investigation-golden-qa"
QA_JSON_FILENAME = "golden_qa_report.json"
QA_MARKDOWN_FILENAME = "golden_qa_report.md"

MAX_GOLDEN_MANIFEST_BYTES = 1_048_576
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}\Z", re.ASCII)
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z", re.ASCII)

_SPEC_FIELDS = frozenset(
    {"claims", "target_urls", "cases", "subject", "request", "as_of", "fail_on_unresolved"}
)
_CLAIM_CASE_FIELDS = frozenset({"text", "target_urls"})
_CASE_FIELDS = frozenset(
    {
        "case_id", "category", "title", "description", "bundle", "spec",
        "inferences", "reproductions", "expected",
    }
)
_EXPECTED_FIELDS = frozenset(
    {
        "status", "evidence_level", "settled_rung", "is_original_source",
        "conclusion_affirmative", "conclusion_settled", "group_summary",
        "unknown_reasons", "min_supporting_evidence", "min_contradicting_evidence",
        "required_citations", "required_attempts", "expected_timeline",
        "exit_code", "report_digest",
    }
)
_CITATION_FIELDS = frozenset(
    {"snapshot_id", "uri", "captured_at", "stance", "is_original_source", "excerpt_contains"}
)
_ATTEMPT_FIELDS = frozenset(
    {"rung", "outcome", "fixture_id", "failure_reason", "detail_contains"}
)
_INFERENCE_FIELDS = frozenset({"claim_index", "rationale", "method"})
_REPRODUCTION_FIELDS = frozenset(
    {"claim_index", "reproduced_from", "snapshot_ids", "note"}
)
_MANIFEST_FIELDS = frozenset(
    {
        "schema", "golden_set_id", "description", "default_as_of",
        "category_targets", "cases", "golden_set_digest",
    }
)


class InvestigationGoldenQAError(ValueError):
    """A golden-set manifest, case definition, or QA input is invalid."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise InvestigationGoldenQAError(message)


def _check_id(name: str, value: Any) -> str:
    _require(isinstance(value, str) and bool(_ID.match(value)), f"{name} must be a 1-128 char id, got {value!r}")
    return value


def _check_digest(name: str, value: Any) -> str:
    _require(isinstance(value, str) and bool(_SHA256.match(value)), f"{name} must match sha256:<64 hex>, got {value!r}")
    return value


def _check_str(name: str, value: Any, *, allow_empty: bool = False) -> str:
    _require(isinstance(value, str) and (allow_empty or bool(value.strip())), f"{name} must be a non-empty string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InvestigationGoldenQAError(f"{name} contains unpaired Unicode surrogates") from exc
    return value


def _resolve_parent(path: Path) -> Path:
    """Resolve platform parent aliases (e.g. macOS /var, /tmp), keeping leaf name."""
    return path.parent.resolve() / path.name


def _resolve_system_alias(path: Path) -> Path:
    """Absolutize without following user symlinks; allow only macOS /var,/tmp,/etc aliases."""
    absolute = Path(os.path.abspath(path))
    parts = absolute.parts
    if len(parts) > 1 and parts[1] in {"var", "tmp", "etc"}:
        link = Path("/") / parts[1]
        if link.is_symlink() and Path(os.path.realpath(link)) == Path("/private") / parts[1]:
            return (Path("/private") / parts[1]).joinpath(*parts[2:])
    return absolute


def _flatten_text(value: Any) -> str:
    text = "".join(ch if ord(ch) >= 0x20 and not 0x7F <= ord(ch) < 0xA0 else " " for ch in str(value))
    return " ".join(text.split())


def _md_code(value: Any) -> str:
    """Sanitize text placed inside backtick code spans (no backslash noise)."""
    return _flatten_text(value).replace("`", "'").replace("|", "\\|")


def _md_inline(value: Any) -> str:
    """Flatten whitespace/control chars and escape Markdown metacharacters in prose."""
    text = _flatten_text(value)
    for ch in ("\\", "`", "|", "*", "_", "[", "]", "#"):
        text = text.replace(ch, "\\" + ch)
    return text


def _check_json_utf8(value: Any, label: str, *, depth: int = 0) -> None:
    """Reject lone surrogates and excessive nesting anywhere in manifest JSON."""
    _require(depth <= 24, f"{label} exceeds maximum nesting depth")
    if isinstance(value, str):
        _check_str(label, value, allow_empty=True)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            _check_str(f"{label} key", key, allow_empty=True)
            _check_json_utf8(item, f"{label}.{key}", depth=depth + 1)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _check_json_utf8(item, f"{label}[{index}]", depth=depth + 1)


def _check_count(name: str, value: Any) -> int:
    _require(not isinstance(value, bool) and isinstance(value, int) and value >= 0, f"{name} must be a non-negative integer, got {value!r}")
    return value


def _check_bool(name: str, value: Any) -> bool:
    _require(isinstance(value, bool), f"{name} must be a bool, got {value!r}")
    return value


def _strict_fields(label: str, data: Any, allowed: frozenset[str]) -> Mapping[str, Any]:
    _require(isinstance(data, Mapping), f"{label} must be a JSON object")
    unknown = set(data) - allowed
    _require(not unknown, f"{label} has unknown fields {sorted(unknown)}")
    return data


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InvestigationGoldenQAError(f"duplicate JSON key in golden manifest: {key!r}")
        result[key] = value
    return result


def _reject_non_finite(value: str) -> Any:
    raise InvestigationGoldenQAError(f"non-finite JSON number in golden manifest: {value}")


def report_digest(document: InvestigationReportDocument) -> str:
    """Return the SHA-256 digest of an I5 document's canonical JSON bytes."""
    return sha256_digest(document.to_canonical_bytes())


def compute_golden_set_digest(case_digests: Mapping[str, str]) -> str:
    """Deterministic rollup digest over ``{case_id: canonical report digest}``."""
    ordered = {key: case_digests[key] for key in sorted(case_digests)}
    return sha256_digest(canonical_json_bytes(ordered))


# ---------------------------------------------------------------------------
# Manifest model and validation
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GoldenCase:
    """One validated golden case definition (input spec + expected assertions)."""

    case_id: str
    category: str
    title: str
    description: str
    bundle: str | None
    spec: Mapping[str, Any]
    inferences: tuple[Mapping[str, Any], ...] = ()
    reproductions: tuple[Mapping[str, Any], ...] = ()
    expected: Mapping[str, Any] = field(default_factory=dict)

    @property
    def uses_python_api_inputs(self) -> bool:
        return bool(self.inferences or self.reproductions)

    def build_spec(self, *, bundle_path: Path | None, as_of: str, out_dir: Path) -> InvestigationSpec:
        data = _strict_fields(f"{self.case_id}.spec", self.spec, _SPEC_FIELDS)
        raw_request = data.get("request")
        try:
            request = InvestigationRequest.from_dict(raw_request) if raw_request is not None else None
            raw_cases = data.get("cases")
            claims = tuple(data.get("claims", ()))
            urls = tuple(data.get("target_urls", ()))
            if raw_cases is not None:
                _require(isinstance(raw_cases, list) and not claims and not urls, f"{self.case_id}.spec cases must be a list and cannot combine with claims/target_urls")
                cases = tuple(
                    ClaimTarget(text=_strict_fields(f"{self.case_id}.spec.cases", c, _CLAIM_CASE_FIELDS)["text"], target_urls=tuple(c.get("target_urls", ())))
                    for c in raw_cases
                )
            elif claims:
                # Explicit ClaimTarget binding: URLs bind only to their own claim,
                # and a claim without URLs receives an empty scope (never bundle-wide).
                if len(claims) > 1 and urls:
                    raise InvestigationGoldenQAError(f"{self.case_id}.spec multiple claims require explicit per-claim cases")
                cases = tuple(ClaimTarget(text=text, target_urls=urls if index == 0 else ()) for index, text in enumerate(claims))
            else:
                cases = ()
            return InvestigationSpec(
                cases=cases, target_urls=urls if not cases else (), subject=data.get("subject", ""),
                request=request, fixtures_path=bundle_path, as_of=data.get("as_of", as_of),
                export_format="both", out_dir=out_dir, fail_on_unresolved=bool(data.get("fail_on_unresolved", False)),
            )
        except (InvestigationContractError, KeyError, TypeError, ValueError) as exc:
            raise InvestigationGoldenQAError(f"{self.case_id} invalid spec: {exc}") from exc

    def inference_inputs(self, claims: Sequence[Any]) -> dict[str, InferenceInput]:
        by_index = {index: claim.claim_id for index, claim in enumerate(claims)}
        result: dict[str, InferenceInput] = {}
        for raw in self.inferences:
            item = _strict_fields(f"{self.case_id}.inferences", raw, _INFERENCE_FIELDS)
            index = _check_count("inference.claim_index", item.get("claim_index"))
            _require(index in by_index, f"{self.case_id} inference claim_index {index} out of range")
            cid = by_index[index]
            _require(cid not in result, f"{self.case_id} duplicate inference for claim_index {index}")
            result[cid] = InferenceInput(rationale=item["rationale"], method=item.get("method", "inference"))
        return result

    def reproduction_inputs(self, claims: Sequence[Any]) -> dict[str, tuple[ReproductionInput, ...]]:
        by_index = {index: claim.claim_id for index, claim in enumerate(claims)}
        grouped: dict[str, list[ReproductionInput]] = {}
        for raw in self.reproductions:
            item = _strict_fields(f"{self.case_id}.reproductions", raw, _REPRODUCTION_FIELDS)
            index = _check_count("reproduction.claim_index", item.get("claim_index"))
            _require(index in by_index, f"{self.case_id} reproduction claim_index {index} out of range")
            cid = by_index[index]
            grouped.setdefault(cid, []).append(ReproductionInput(
                reproduced_from=item["reproduced_from"], snapshot_ids=tuple(item["snapshot_ids"]), note=item["note"],
            ))
        return {cid: tuple(items) for cid, items in grouped.items()}


@dataclass(frozen=True, slots=True)
class GoldenSetManifest:
    """Validated golden-set manifest bound to its on-disk directory."""

    golden_set_id: str
    description: str
    default_as_of: str
    category_targets: Mapping[str, int]
    cases: tuple[GoldenCase, ...]
    golden_set_digest: str
    root_dir: Path
    manifest_digest: str

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        root_dir: Path,
        manifest_digest: str,
    ) -> "GoldenSetManifest":
        _check_json_utf8(data, "manifest")
        obj = _strict_fields("golden manifest", data, _MANIFEST_FIELDS)
        schema = obj.get("schema")
        _require(schema == GOLDEN_SET_SCHEMA, f"schema must be {GOLDEN_SET_SCHEMA!r}, got {schema!r}")
        golden_set_id = _check_id("golden_set_id", obj.get("golden_set_id"))
        description = _check_str("description", obj.get("description"))
        default_as_of = _checked_iso("default_as_of", obj.get("default_as_of"))
        raw_targets = _strict_fields("category_targets", obj.get("category_targets"), frozenset(CATEGORY_TARGETS))
        targets = {cat: _check_count(f"category_targets.{cat}", raw_targets[cat]) for cat in CATEGORY_TARGETS}
        _require(targets == dict(CATEGORY_TARGETS), f"category_targets must equal {dict(CATEGORY_TARGETS)}")

        raw_cases = obj.get("cases")
        _require(isinstance(raw_cases, list) and len(raw_cases) == sum(CATEGORY_TARGETS.values()), "golden manifest must declare exactly 20 cases")
        cases: list[GoldenCase] = []
        seen_ids: set[str] = set()
        seen_bundles: set[str] = set()
        actual_counts = {cat: 0 for cat in CATEGORY_TARGETS}
        for idx, raw_case in enumerate(raw_cases):
            try:
                item = _strict_fields(f"cases[{idx}]", raw_case, _CASE_FIELDS)
                case_id = _check_id("case_id", item.get("case_id"))
                _require(case_id not in seen_ids, f"duplicate case_id {case_id!r}")
                seen_ids.add(case_id)
                category = item.get("category")
                _require(category in CATEGORY_TARGETS, f"{case_id} unknown category {category!r}")
                actual_counts[category] += 1
                title = _check_str(f"{case_id}.title", item.get("title"))
                desc = _check_str(f"{case_id}.description", item.get("description"))
                bundle = item.get("bundle")
                if bundle is not None:
                    bundle = _check_str(f"{case_id}.bundle", bundle)
                    _require(bundle not in seen_bundles, f"duplicate bundle path {bundle!r} (each case owns an isolated bundle)")
                    seen_bundles.add(bundle)
                    bundle_rel = Path(bundle)
                    _require(
                        not bundle_rel.is_absolute() and ".." not in bundle_rel.parts,
                        f"{case_id}.bundle must stay inside the golden-set directory",
                    )
                elif category != "unresolved":
                    raise InvestigationGoldenQAError(f"{case_id} must declare a fixture bundle")

                spec = _strict_fields(f"{case_id}.spec", item.get("spec"), _SPEC_FIELDS)
                _require(
                    bool({"claims", "target_urls", "cases"} & set(spec)),
                    f"{case_id}.spec requires claims, target_urls, or cases",
                )
                _validate_api_inputs(case_id, "inferences", item.get("inferences", []), _INFERENCE_FIELDS, ("claim_index", "rationale"))
                _validate_api_inputs(case_id, "reproductions", item.get("reproductions", []), _REPRODUCTION_FIELDS, ("claim_index", "reproduced_from", "snapshot_ids", "note"))
                inferences = tuple(item.get("inferences", []))
                reproductions = tuple(item.get("reproductions", []))
                expected = _validate_expected(case_id, _strict_fields(f"{case_id}.expected", item.get("expected"), _EXPECTED_FIELDS))
                cases.append(
                    GoldenCase(
                        case_id=case_id, category=category, title=title, description=desc,
                        bundle=bundle, spec=dict(spec), inferences=inferences,
                        reproductions=reproductions, expected=expected,
                    )
                )
            except InvestigationGoldenQAError:
                raise
            except (KeyError, TypeError, ValueError) as exc:
                raise InvestigationGoldenQAError(f"cases[{idx}] invalid: {exc}") from exc
        _require(actual_counts == dict(CATEGORY_TARGETS), f"case category distribution {actual_counts} != {dict(CATEGORY_TARGETS)}")
        golden_digest = _check_digest("golden_set_digest", obj.get("golden_set_digest"))
        pinned = {c.case_id: c.expected["report_digest"] for c in cases}
        _require(
            compute_golden_set_digest(pinned) == golden_digest,
            "golden_set_digest does not match the pinned per-case report_digest values",
        )
        return cls(
            golden_set_id=golden_set_id, description=description, default_as_of=default_as_of,
            category_targets=MappingProxyType(targets), cases=tuple(cases),
            golden_set_digest=golden_digest, root_dir=root_dir, manifest_digest=manifest_digest,
        )

    def resolve_bundle(self, case: GoldenCase) -> Path | None:
        if case.bundle is None:
            return None
        candidate = self.root_dir / case.bundle
        resolved_root = self.root_dir.resolve()
        resolved = candidate.resolve()
        _require(resolved.is_relative_to(resolved_root) and resolved != resolved_root, f"{case.case_id} bundle escapes golden-set directory: {candidate}")
        _require(candidate.is_file() and not candidate.is_symlink(), f"{case.case_id} bundle is not a regular file: {candidate}")
        return candidate


def _checked_iso(label: str, value: Any) -> str:
    try:
        return validate_as_of(value)
    except (InvestigationContractError, ValueError) as exc:
        raise InvestigationGoldenQAError(f"{label} must be a valid ISO-8601 UTC timestamp") from exc


def _validate_api_inputs(
    case_id: str, field_name: str, raw: Any, allowed: frozenset[str], required: tuple[str, ...]
) -> None:
    _require(isinstance(raw, list), f"{case_id}.{field_name} must be a list")
    for entry in raw:
        item = _strict_fields(f"{case_id}.{field_name}", entry, allowed)
        _require(all(k in item for k in required), f"{case_id}.{field_name} missing required keys {required}")
        _check_count(f"{field_name}.claim_index", item["claim_index"])
        for key, value in item.items():
            if key == "claim_index":
                continue
            if key in {"snapshot_ids", "excerpt_contains"}:
                _require(isinstance(value, list) and bool(value), f"{field_name}.{key} must be a non-empty list")
                for sid in value:
                    _check_id(f"{field_name}.{key} entry", sid)
            elif key == "reproduced_from":
                _check_digest(f"{field_name}.{key}", value)
            else:
                _check_str(f"{field_name}.{key}", value)


def _validate_expected(case_id: str, raw: Mapping[str, Any]) -> dict[str, Any]:
    expected = dict(raw)
    missing = _EXPECTED_FIELDS - set(expected)
    _require(not missing, f"{case_id}.expected missing fields {sorted(missing)}")
    _require(expected["status"] in CLAIM_STATUSES, f"{case_id} invalid expected status {expected['status']!r}")
    _require(expected["evidence_level"] in ("", *EVIDENCE_LEVELS), f"{case_id} invalid expected evidence_level")
    _require(expected["settled_rung"] in (*RECOVERY_RUNGS, REPRODUCTION_RUNG), f"{case_id} invalid expected settled_rung {expected['settled_rung']!r}")
    _check_bool(f"{case_id}.is_original_source", expected["is_original_source"])
    _check_bool(f"{case_id}.conclusion_affirmative", expected["conclusion_affirmative"])
    _check_bool(f"{case_id}.conclusion_settled", expected["conclusion_settled"])
    gs = _strict_fields(f"{case_id}.group_summary", expected["group_summary"], GROUP_SUMMARY_KEYS)
    expected["group_summary"] = {k: _check_count(f"group_summary.{k}", gs[k]) for k in sorted(GROUP_SUMMARY_KEYS)}
    reasons = expected["unknown_reasons"]
    _require(isinstance(reasons, list) and all(r in UNKNOWN_REASONS for r in reasons), f"{case_id} invalid unknown_reasons")
    _require(len(set(reasons)) == len(reasons), f"{case_id} duplicate unknown_reasons")
    expected["unknown_reasons"] = sorted(reasons)
    _check_count("min_supporting_evidence", expected["min_supporting_evidence"])
    _check_count("min_contradicting_evidence", expected["min_contradicting_evidence"])
    _require(expected["exit_code"] in (EXIT_OK, EXIT_UNRESOLVED), f"{case_id} exit_code must be 0 or 3")
    _check_digest(f"{case_id}.report_digest", expected["report_digest"])
    timeline = expected["expected_timeline"]
    _require(isinstance(timeline, list), f"{case_id}.expected_timeline must be a list")
    for sid in timeline:
        _check_id(f"{case_id}.expected_timeline entry", sid)
    _require(len(set(timeline)) == len(timeline), f"{case_id} duplicate expected_timeline ids")
    expected["expected_timeline"] = sorted(timeline)

    citations = expected["required_citations"]
    _require(isinstance(citations, list), f"{case_id}.required_citations must be a list")
    seen_sids: set[str] = set()
    for cit in citations:
        c = _strict_fields(f"{case_id}.required_citations", cit, _CITATION_FIELDS)
        sid = _check_id("citation.snapshot_id", c.get("snapshot_id"))
        _require(sid not in seen_sids, f"{case_id} duplicate required citation {sid!r}")
        seen_sids.add(sid)
        try:
            validate_url(c.get("uri"), field_name=f"{case_id}.citation.uri")
        except (InvestigationContractError, ValueError) as exc:
            raise InvestigationGoldenQAError(f"{case_id} invalid citation uri") from exc
        _checked_iso(f"{case_id}.citation.captured_at", c.get("captured_at"))
        _require(c.get("stance") in STANCES, f"{case_id} invalid citation stance {c.get('stance')!r}")
        _check_bool("citation.is_original_source", c.get("is_original_source"))
        kws = c.get("excerpt_contains")
        _require(
            isinstance(kws, list) and bool(kws)
            and all(isinstance(k, str) and bool(k.strip()) for k in kws),
            f"{case_id} excerpt_contains must be a non-empty list of non-blank strings",
        )

    attempts = expected["required_attempts"]
    _require(isinstance(attempts, list), f"{case_id}.required_attempts must be a list")
    for att in attempts:
        a = _strict_fields(f"{case_id}.required_attempts", att, _ATTEMPT_FIELDS)
        _require(a.get("rung") in RECOVERY_RUNGS, f"{case_id} invalid attempt rung {a.get('rung')!r}")
        _require(a.get("outcome") in ("selected", "partial", "failed", "error", "skipped"), f"{case_id} invalid attempt outcome")
        if a.get("fixture_id"):
            _check_id("attempt.fixture_id", a["fixture_id"])
        for text_key in ("failure_reason", "detail_contains"):
            if text_key in a:
                _check_str(f"attempt.{text_key}", a[text_key])
    return expected


def load_golden_manifest(path: str | Path) -> GoldenSetManifest:
    """Load and strictly validate a golden-set manifest via pinned bounded read."""
    manifest_path = Path(path)
    _require(not manifest_path.is_symlink(), f"golden manifest must not be a symlink: {manifest_path}")
    try:
        raw, _ = read_regular_file(_resolve_parent(manifest_path), maximum_bytes=MAX_GOLDEN_MANIFEST_BYTES)
    except FileNotFoundError as exc:
        raise InvestigationGoldenQAError(f"golden manifest not found: {manifest_path}") from exc
    except OSError as exc:
        raise InvestigationGoldenQAError(f"cannot read golden manifest: {exc}") from exc
    try:
        data = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite,
        )
    except InvestigationGoldenQAError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise InvestigationGoldenQAError(f"invalid golden manifest JSON: {exc}") from exc
    manifest = GoldenSetManifest.from_dict(
        data, root_dir=Path(os.path.abspath(manifest_path)).parent, manifest_digest=sha256_digest(raw)
    )
    for case in manifest.cases:
        bundle_path = manifest.resolve_bundle(case)
        if bundle_path is None:
            continue
        effective_as_of = _checked_iso(f"{case.case_id}.spec.as_of", case.spec.get("as_of", manifest.default_as_of))
        bundle = load_bundle(bundle_path)
        latest = max((f.retrieved_at for f in bundle.fixtures), default="")
        _require(
            not latest or latest <= effective_as_of,
            f"{case.case_id} effective as_of {effective_as_of} precedes fixture retrieval {latest}",
        )
    return manifest


# ---------------------------------------------------------------------------
# QA result DTOs
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CaseQAResult:
    """Per-case pass/fail detail, citation audit, latency, and digests."""

    case_id: str
    category: str
    title: str
    passed: bool
    failures: tuple[str, ...]
    status: str
    evidence_level: str
    settled_rung: str
    is_original_source: bool
    conclusion_affirmative: bool
    group_summary: Mapping[str, int]
    unknown_reasons: tuple[str, ...]
    citations: tuple[CitationCheck, ...]
    citations_valid: int
    citations_total: int
    original_source_mislabels: int
    unsupported_affirmative_conclusions: int
    exit_code: int
    expected_exit_code: int
    latency_ms: float
    report_digest: str
    expected_report_digest: str
    execution_path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id, "category": self.category, "title": self.title,
            "passed": self.passed, "failures": list(self.failures),
            "status": self.status, "evidence_level": self.evidence_level,
            "settled_rung": self.settled_rung, "is_original_source": self.is_original_source,
            "conclusion_affirmative": self.conclusion_affirmative, "group_summary": dict(self.group_summary),
            "unknown_reasons": list(self.unknown_reasons), "citations": [c.to_dict() for c in self.citations],
            "citations_valid": self.citations_valid, "citations_total": self.citations_total,
            "original_source_mislabels": self.original_source_mislabels,
            "unsupported_affirmative_conclusions": self.unsupported_affirmative_conclusions,
            "exit_code": self.exit_code, "expected_exit_code": self.expected_exit_code,
            "latency_ms": round(self.latency_ms, 3), "report_digest": self.report_digest,
            "expected_report_digest": self.expected_report_digest, "execution_path": self.execution_path,
        }


@dataclass(frozen=True, slots=True)
class CategoryQASummary:
    """Aggregated QA evidence for one golden case category."""

    category: str
    total: int
    passed: int
    failed: int
    status_counts: Mapping[str, int]
    citations_valid: int
    citations_total: int
    citation_validity: float
    original_source_mislabels: int
    unsupported_affirmative_conclusions: int
    latency_ms: Mapping[str, float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category, "total": self.total, "passed": self.passed,
            "failed": self.failed, "status_counts": dict(self.status_counts),
            "citations_valid": self.citations_valid, "citations_total": self.citations_total,
            "citation_validity": round(self.citation_validity, 6),
            "original_source_mislabels": self.original_source_mislabels,
            "unsupported_affirmative_conclusions": self.unsupported_affirmative_conclusions,
            "latency_ms": {k: round(v, 3) for k, v in self.latency_ms.items()},
        }


@dataclass(frozen=True, slots=True)
class GoldenQAReport:
    """Full golden-set QA report with deterministic digests and gate results."""

    golden_set_id: str
    manifest_digest: str
    golden_set_digest: str
    total_cases: int
    passed_cases: int
    failed_cases: int
    citations_valid: int
    citations_total: int
    citation_validity: float
    original_source_mislabels: int
    unsupported_affirmative_conclusions: int
    category_summaries: tuple[CategoryQASummary, ...]
    latency_ms: Mapping[str, float]
    gates: Mapping[str, bool]
    passed: bool
    cases: tuple[CaseQAResult, ...]

    FIELDS: ClassVar[frozenset[str]] = frozenset({
        "schema", "golden_set_id", "manifest_digest", "golden_set_digest", "total_cases",
        "passed_cases", "failed_cases", "citations_valid", "citations_total", "citation_validity",
        "original_source_mislabels", "unsupported_affirmative_conclusions", "category_summaries",
        "latency_ms", "gates", "passed", "cases",
    })

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": GOLDEN_QA_REPORT_SCHEMA, "golden_set_id": self.golden_set_id,
            "manifest_digest": self.manifest_digest, "golden_set_digest": self.golden_set_digest,
            "total_cases": self.total_cases, "passed_cases": self.passed_cases, "failed_cases": self.failed_cases,
            "citations_valid": self.citations_valid, "citations_total": self.citations_total,
            "citation_validity": round(self.citation_validity, 6),
            "original_source_mislabels": self.original_source_mislabels,
            "unsupported_affirmative_conclusions": self.unsupported_affirmative_conclusions,
            "category_summaries": [s.to_dict() for s in self.category_summaries],
            "latency_ms": {k: round(v, 3) for k, v in self.latency_ms.items()}, "gates": dict(self.gates), "passed": self.passed,
            "cases": [c.to_dict() for c in self.cases],
        }

    def to_canonical_bytes(self) -> bytes:
        """Canonical JSON of the QA report (excludes volatile latency telemetry)."""
        data = self.to_dict()
        for case in data["cases"]:
            case.pop("latency_ms", None)
        data.pop("latency_ms", None)
        for summary in data["category_summaries"]:
            summary.pop("latency_ms", None)
        return canonical_json_bytes(data)


# ---------------------------------------------------------------------------
# Auditors: citation validity, original-source boundary, affirmative gate
# ---------------------------------------------------------------------------


def _latency_stats(values: Sequence[float]) -> dict[str, float]:
    if not values:
        return {"min": 0.0, "mean": 0.0, "p95": 0.0, "max": 0.0, "total": 0.0}
    ordered = sorted(values)
    p95_idx = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * 0.95) - 1))
    return {
        "min": ordered[0],
        "mean": sum(ordered) / len(ordered),
        "p95": ordered[p95_idx],
        "max": ordered[-1],
        "total": sum(ordered),
    }


def _fixture_index(bundle: FixtureBundle | None) -> dict[str, Any]:
    if bundle is None:
        return {}
    return {
        f.snapshot.snapshot_id: f for f in bundle.fixtures if f.snapshot is not None
    }


# ---------------------------------------------------------------------------
# Per-case execution and expectation checks
# ---------------------------------------------------------------------------


def _scoped_sub_bundle(
    bundle: FixtureBundle, target_urls: tuple[str, ...], *, scope_id: str
) -> FixtureBundle:
    """Mirror I6 per-claim URL scoping (normalized URL components only)."""
    fixtures = scope_fixtures(bundle.fixtures, target_urls) if target_urls else ()
    sids = {f.snapshot.snapshot_id for f in fixtures if f.snapshot is not None}
    relations = tuple(
        r for r in bundle.relations if r.from_snapshot in sids and r.to_snapshot in sids
    )
    digest = hashlib.sha256(scope_id.encode("utf-8")).hexdigest()[:16]
    return FixtureBundle(
        bundle_id=f"bundle-scope-{digest}",
        description=f"URL-scoped view of {bundle.bundle_id}",
        created_at=bundle.created_at,
        fixtures=fixtures,
        relations=relations,
    )


def _verbatim_covers_scope(sub_bundle: FixtureBundle, claim_urls: tuple[str, ...]) -> bool:
    """Match I6: re-apply I3 verbatim URL filter only when normalization was a no-op."""
    if not sub_bundle.fixtures:
        return True
    verbatim = fixture_url_components(sub_bundle.fixtures)
    targets = set(claim_urls)
    return all(verbatim[fx.fixture_id] & targets for fx in sub_bundle.fixtures)


def _execute_case(
    manifest: GoldenSetManifest, case: GoldenCase, work_root: Path
) -> tuple[InvestigationReportDocument, int, FixtureBundle | None, str, tuple[str, ...]]:
    bundle_path = manifest.resolve_bundle(case)
    bundle = load_bundle(bundle_path)
    spec = case.build_spec(bundle_path=bundle_path, as_of=manifest.default_as_of, out_dir=work_root / case.case_id)
    parity_errors: list[str] = []
    if not case.uses_python_api_inputs:
        run = run_investigation(spec)
        doc = run.document
        raw_json = (spec.out_dir / JSON_FILENAME).read_bytes()
        raw_md = (spec.out_dir / MARKDOWN_FILENAME).read_bytes()
        if raw_json != doc.to_canonical_bytes() or raw_md != doc.to_markdown().encode("utf-8"):
            parity_errors.append("exported_artifacts_differ_from_document")
        return doc, run.exit_code, bundle, "cli", tuple(parity_errors)

    as_of = spec.as_of or manifest.default_as_of
    request, claims, targets_by_claim = build_request_and_claims(spec, as_of=as_of)
    inferences = case.inference_inputs(claims)
    reproductions = case.reproduction_inputs(claims)
    active = bundle if bundle is not None else FixtureBundle(
        bundle_id="bundle-none", description="No bundle", created_at=as_of, fixtures=()
    )
    enrichment_fixtures: dict[str, SourceFixture] = {}
    scoped_relations: dict[str, SourceRelation] = {}
    results = []
    for claim in claims:
        claim_urls = targets_by_claim.get(claim.claim_id, ())
        sub = _scoped_sub_bundle(active, claim_urls, scope_id=claim.claim_id)
        for fx in sub.fixtures:
            enrichment_fixtures[fx.fixture_id] = fx
        for rel in sub.effective_relations():
            scoped_relations[rel.relation_id] = rel
        pass_targets = bool(claim_urls) and _verbatim_covers_scope(sub, claim_urls)
        single = recover_request(
            request, (claim,), bundle=sub,
            target_urls_by_claim={claim.claim_id: claim_urls} if pass_targets else {},
            inferences={claim.claim_id: inferences[claim.claim_id]} if claim.claim_id in inferences else None,
            reproductions_by_claim={claim.claim_id: reproductions[claim.claim_id]} if claim.claim_id in reproductions else None,
            generated_at=as_of,
        )
        results.append(single.results[0])
    cited_sids = {snap.snapshot_id for result in results for snap in result.snapshots}
    all_scoped = tuple(enrichment_fixtures.values())
    kept_sids = same_origin_closure_sids(all_scoped, cited_sids, tuple(scoped_relations.values()))
    batch = RecoveryBatchResult(
        request=request, results=tuple(results),
        snapshots=tuple(f.snapshot for f in all_scoped if f.snapshot is not None and f.snapshot.snapshot_id in kept_sids),
        relations=tuple(r for r in scoped_relations.values() if r.from_snapshot in kept_sids and r.to_snapshot in kept_sids),
    )
    doc = build_report_from_recovery(
        batch, report_id=f"rep-golden-{case.case_id}", as_of=as_of,
        fixtures=tuple(enrichment_fixtures.values()),
    )
    written = export_report(doc, export_format="both", out_dir=spec.out_dir)
    payloads = {p.name: p.read_bytes() for p in written}
    if (payloads.get(JSON_FILENAME) != doc.to_canonical_bytes()
            or payloads.get(MARKDOWN_FILENAME) != doc.to_markdown().encode("utf-8")):
        parity_errors.append("exported_artifacts_differ_from_document")
    exit_code = EXIT_UNRESOLVED if spec.fail_on_unresolved and doc.summary.unresolved > 0 else EXIT_OK
    return doc, exit_code, bundle, "python_api", tuple(parity_errors)


def _check_expectations(
    case: GoldenCase,
    doc: InvestigationReportDocument,
    claim: ClaimReport,
    *,
    exit_code: int,
    digest: str,
    parity_errors: Sequence[str],
    citations: Sequence[CitationCheck],
) -> tuple[str, ...]:
    exp = case.expected
    failures: list[str] = list(parity_errors)

    def _eq(label: str, actual: Any, wanted: Any) -> None:
        if actual != wanted:
            failures.append(f"{label}: expected {wanted!r}, got {actual!r}")

    if len(doc.claims) != 1:
        failures.append(f"claim_count: expected 1, got {len(doc.claims)}")
    _eq("status", claim.status, exp["status"])
    _eq("evidence_level", claim.evidence_level, exp["evidence_level"])
    _eq("conclusion.status", claim.conclusion.status, exp["status"])
    _eq("conclusion.is_affirmative", claim.conclusion.is_affirmative, exp["conclusion_affirmative"])
    _eq("conclusion.is_settled", claim.conclusion.is_settled, exp["conclusion_settled"])
    actual_rung = claim.recovery.settled_rung if claim.recovery is not None else ""
    _eq("settled_rung", actual_rung, exp["settled_rung"])
    actual_orig = claim.recovery.is_original_source if claim.recovery is not None else False
    _eq("is_original_source", actual_orig, exp["is_original_source"])
    for key, wanted in exp["group_summary"].items():
        _eq(f"group_summary.{key}", claim.group_summary[key], wanted)
    _eq("unknown_reasons", sorted({u.reason for u in claim.unknowns}), exp["unknown_reasons"])
    if len(claim.supporting_evidence_ids) < exp["min_supporting_evidence"]:
        failures.append(
            f"supporting_evidence: expected >= {exp['min_supporting_evidence']}, got {len(claim.supporting_evidence_ids)}"
        )
    if len(claim.contradicting_evidence_ids) < exp["min_contradicting_evidence"]:
        failures.append(
            f"contradicting_evidence: expected >= {exp['min_contradicting_evidence']}, got {len(claim.contradicting_evidence_ids)}"
        )
    _eq("exit_code", exit_code, exp["exit_code"])
    _eq("timeline", sorted(t.snapshot_id for t in doc.timeline), exp["expected_timeline"])
    _eq("report_digest", digest, exp["report_digest"])

    attempts = claim.recovery.attempts if claim.recovery is not None else ()
    for req in exp["required_attempts"]:
        matched = any(
            a.rung == req["rung"]
            and a.outcome == req["outcome"]
            and ("fixture_id" not in req or a.fixture_id == req["fixture_id"])
            and ("failure_reason" not in req or a.failure_reason == req["failure_reason"])
            and ("detail_contains" not in req or req["detail_contains"] in a.detail)
            for a in attempts
        )
        if not matched:
            failures.append(f"missing_required_attempt:{req['rung']}:{req['outcome']}:{req.get('fixture_id', '')}")
    for cit in citations:
        if not cit.valid:
            failures.append(f"invalid_citation:{cit.snapshot_id}:{','.join(cit.failures)}")
    return tuple(failures)


def evaluate_case(
    manifest: GoldenSetManifest, case: GoldenCase, *, work_root: Path
) -> CaseQAResult:
    """Execute one golden case and produce its full QA audit record."""
    started = time.perf_counter()
    doc, exit_code, bundle, exec_path, parity_errors = _execute_case(manifest, case, work_root)
    latency_ms = (time.perf_counter() - started) * 1000.0
    digest = report_digest(doc)
    claim = doc.claims[0]
    fixture_by_sid = _fixture_index(bundle)
    citations = audit_citations(
        claim, bundle=bundle, fixture_by_sid=fixture_by_sid, expected=case.expected,
        timeline_by_sid={t.snapshot_id: t for t in doc.timeline}, as_of=doc.as_of,
    )
    mislabels, _ = audit_original_source_mislabels(doc, fixture_by_sid)
    unsupported, _ = audit_unsupported_affirmatives(doc, fixture_by_sid)
    failures = list(_check_expectations(
        case, doc, claim, exit_code=exit_code, digest=digest, parity_errors=parity_errors, citations=citations,
    ))
    if mislabels:
        failures.append(f"original_source_mislabels:{mislabels}")
    if unsupported:
        failures.append(f"unsupported_affirmative_conclusions:{unsupported}")
    target_urls = tuple(dict.fromkeys(u for c in doc.claims if c.recovery for u in c.recovery.target_urls))
    failures.extend(audit_timeline_closure(doc, bundle, target_urls))
    valid_count = sum(1 for c in citations if c.valid)
    return CaseQAResult(
        case_id=case.case_id, category=case.category, title=case.title,
        passed=not failures, failures=tuple(failures),
        status=claim.status, evidence_level=claim.evidence_level,
        settled_rung=claim.recovery.settled_rung if claim.recovery else "",
        is_original_source=claim.recovery.is_original_source if claim.recovery else False,
        conclusion_affirmative=claim.conclusion.is_affirmative, group_summary=dict(claim.group_summary),
        unknown_reasons=tuple(sorted({u.reason for u in claim.unknowns})),
        citations=citations, citations_valid=valid_count, citations_total=len(citations),
        original_source_mislabels=mislabels, unsupported_affirmative_conclusions=unsupported,
        exit_code=exit_code, expected_exit_code=case.expected["exit_code"],
        latency_ms=latency_ms, report_digest=digest, expected_report_digest=case.expected["report_digest"], execution_path=exec_path,
    )


def run_golden_qa(
    manifest: GoldenSetManifest, *, work_root: Path | None = None
) -> GoldenQAReport:
    """Run all golden cases in manifest order and evaluate every release gate."""
    if work_root is not None:
        results = tuple(evaluate_case(manifest, case, work_root=work_root) for case in manifest.cases)
        return _assemble_report(manifest, results)
    with tempfile.TemporaryDirectory(prefix="trustforge-golden-qa-") as tmp:
        results = tuple(
            evaluate_case(manifest, case, work_root=Path(tmp)) for case in manifest.cases
        )
    return _assemble_report(manifest, results)


def _assemble_report(
    manifest: GoldenSetManifest, results: tuple[CaseQAResult, ...]
) -> GoldenQAReport:
    passed_cases = sum(1 for r in results if r.passed)
    total_cases = len(results)
    citations_valid = sum(r.citations_valid for r in results)
    citations_total = sum(r.citations_total for r in results)
    citation_validity = (citations_valid / citations_total) if citations_total else 0.0
    mislabels = sum(r.original_source_mislabels for r in results)
    unsupported = sum(r.unsupported_affirmative_conclusions for r in results)

    summaries: list[CategoryQASummary] = []
    for category in CATEGORY_TARGETS:
        cat_results = [r for r in results if r.category == category]
        cat_valid = sum(r.citations_valid for r in cat_results)
        cat_total = sum(r.citations_total for r in cat_results)
        status_counts = {s: sum(1 for r in cat_results if r.status == s) for s in CLAIM_STATUSES if any(r.status == s for r in cat_results)}
        summaries.append(CategoryQASummary(
            category=category, total=len(cat_results), passed=sum(1 for r in cat_results if r.passed),
            failed=sum(1 for r in cat_results if not r.passed), status_counts=status_counts,
            citations_valid=cat_valid, citations_total=cat_total,
            citation_validity=(cat_valid / cat_total) if cat_total else 1.0,
            original_source_mislabels=sum(r.original_source_mislabels for r in cat_results),
            unsupported_affirmative_conclusions=sum(r.unsupported_affirmative_conclusions for r in cat_results),
            latency_ms=_latency_stats([r.latency_ms for r in cat_results]),
        ))

    actual_digests = {r.case_id: r.report_digest for r in results}
    actual_golden_digest = compute_golden_set_digest(actual_digests)
    category_exact = len(results) == sum(CATEGORY_TARGETS.values()) and all(
        s.total == CATEGORY_TARGETS[s.category] for s in summaries
    )
    gates = {
        "all_cases_passed": total_cases > 0 and passed_cases == total_cases,
        "category_distribution_exact": category_exact,
        "citation_validity_met": citations_total > 0 and citation_validity >= MIN_CITATION_VALIDITY,
        "no_original_source_mislabels": mislabels == 0,
        "no_unsupported_affirmatives": unsupported == 0,
        "digests_match": actual_golden_digest == manifest.golden_set_digest,
    }
    return GoldenQAReport(
        golden_set_id=manifest.golden_set_id, manifest_digest=manifest.manifest_digest,
        golden_set_digest=actual_golden_digest, total_cases=total_cases,
        passed_cases=passed_cases, failed_cases=total_cases - passed_cases,
        citations_valid=citations_valid, citations_total=citations_total,
        citation_validity=citation_validity, original_source_mislabels=mislabels,
        unsupported_affirmative_conclusions=unsupported, category_summaries=tuple(summaries),
        latency_ms=_latency_stats([r.latency_ms for r in results]),
        gates=gates, passed=all(gates.values()), cases=results,
    )


# ---------------------------------------------------------------------------
# Human-readable Markdown QA evidence + CLI
# ---------------------------------------------------------------------------


def render_qa_markdown(report: GoldenQAReport) -> str:
    """Render deterministic-layout Markdown QA evidence (all manifest text escaped)."""
    verdict = "PASS" if report.passed else "FAIL"
    lines = [
        f"# Investigation Mode Golden-Set QA Evidence — {_md_inline(report.golden_set_id)}",
        "",
        f"- **Overall**: {verdict} ({report.passed_cases}/{report.total_cases} cases passed)",
        f"- **Citation validity**: {report.citation_validity:.2%} "
        f"({report.citations_valid}/{report.citations_total}; gate >= {MIN_CITATION_VALIDITY:.0%}, target 100%)",
        f"- **Original-source mislabels**: {report.original_source_mislabels} (gate: 0)",
        f"- **Unsupported affirmative conclusions**: {report.unsupported_affirmative_conclusions} (gate: 0)",
        f"- **Latency (ms)**: min={report.latency_ms['min']:.2f}, mean={report.latency_ms['mean']:.2f}, "
        f"p95={report.latency_ms['p95']:.2f}, max={report.latency_ms['max']:.2f}, total={report.latency_ms['total']:.2f}",
        f"- **Manifest digest**: `{_md_code(report.manifest_digest)}`",
        f"- **Golden-set digest**: `{_md_code(report.golden_set_digest)}`",
        "",
        "## Release Gates",
        "",
        "| Gate | Result |",
        "| --- | --- |",
    ]
    for name, ok in report.gates.items():
        lines.append(f"| `{_md_code(name)}` | {'PASS' if ok else 'FAIL'} |")

    lines.extend([
        "", "## Category Summary", "",
        "| Category | Passed / Total | Statuses | Citation validity | Original mislabels | Unsupported affirmative | Latency mean / max (ms) |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ])
    for s in report.category_summaries:
        statuses = ", ".join(f"{_md_inline(k)}={v}" for k, v in s.status_counts.items())
        lines.append(
            f"| `{_md_code(s.category)}` | {s.passed}/{s.total} | {statuses} | "
            f"{s.citation_validity:.2%} ({s.citations_valid}/{s.citations_total}) | "
            f"{s.original_source_mislabels} | {s.unsupported_affirmative_conclusions} | "
            f"{s.latency_ms['mean']:.2f} / {s.latency_ms['max']:.2f} |"
        )

    lines.extend([
        "", "## Per-Case Results", "",
        "| Case | Category | Result | Status | Level | Settled rung | Independent / Contradicting / Same-origin copies | Unknown reasons | Citations | Latency (ms) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ])
    for c in report.cases:
        gs = c.group_summary
        unknowns = ", ".join(_md_inline(r) for r in c.unknown_reasons) or "none"
        lines.append(
            f"| `{_md_code(c.case_id)}` | `{_md_code(c.category)}` | {'PASS' if c.passed else 'FAIL'} | "
            f"`{_md_code(c.status)}` | `{_md_code(c.evidence_level or 'none')}` | `{_md_code(c.settled_rung)}` | "
            f"{gs['independent_group_count']} / {gs['contradicting_group_count']} / {gs['same_origin_copy_count']} | "
            f"{unknowns} | {c.citations_valid}/{c.citations_total} | {c.latency_ms:.2f} |"
        )

    lines.extend(["", "## Case Detail: Citations, Attempts, and Failures", ""])
    for c in report.cases:
        lines.append(f"### {_md_code(c.case_id)} — {_md_inline(c.title)}")
        lines.append("")
        lines.append(
            f"- Path: `{_md_code(c.execution_path)}` | Exit code: `{c.exit_code}` (expected `{c.expected_exit_code}`) | "
            f"Original source: `{c.is_original_source}` | Affirmative: `{c.conclusion_affirmative}`"
        )
        lines.append(f"- Report digest: `{_md_code(c.report_digest)}`")
        if c.failures:
            lines.append("- **Failures**:")
            for failure in c.failures:
                lines.append(f"  - `{_md_code(failure)}`")
        if c.citations:
            lines.append("- Citations:")
            for cit in c.citations:
                state = "valid" if cit.valid else "INVALID: " + ", ".join(_md_inline(f) for f in cit.failures)
                lines.append(
                    f"  - `{_md_code(cit.snapshot_id)}` [{_md_code(cit.evidence_level)} / {_md_code(cit.stance)}] "
                    f"original={cit.is_original_source} -> {state}"
                )
        else:
            lines.append("- Citations: none (no captured snapshots cited)")
        lines.append("")
    return "\n".join(lines)


def write_qa_evidence(report: GoldenQAReport, out_dir: Path) -> tuple[Path, Path]:
    """Atomically write QA JSON + Markdown; reject symlinks in any --out component."""
    if not isinstance(report, GoldenQAReport):
        raise InvestigationGoldenQAError("report must be a GoldenQAReport")
    safe_out = _resolve_system_alias(out_dir)
    if safe_out.is_symlink() or (safe_out.exists() and not safe_out.is_dir()):
        raise OSError(f"QA output directory is not a regular directory: {out_dir}")
    json_path = safe_out / QA_JSON_FILENAME
    md_path = safe_out / QA_MARKDOWN_FILENAME
    payloads = (
        (json_path, (json.dumps(report.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")),
        (md_path, render_qa_markdown(report).encode("utf-8")),
    )
    for path, _ in payloads:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise OSError(f"refusing to write QA evidence to non-regular path: {path}")
    # write_atomic -> safe_fs.pinned_directory opens every component with O_NOFOLLOW,
    # rejecting user symlinks in any --out ancestor without following them via resolve().
    for path, payload in payloads:
        write_atomic(path, payload, immutable=False)
    return json_path, md_path


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the offline Investigation Mode I7 golden-set QA suite (#1464)."
    )
    parser.add_argument("--golden-set", default=DEFAULT_GOLDEN_SET_PATH, help="Path to golden_set_v1/manifest.json")
    parser.add_argument("--out", default=DEFAULT_QA_OUT_DIR, help="Directory for QA JSON/Markdown evidence")
    parser.add_argument("--print-digests", action="store_true", help="Print computed per-case and golden-set digests without writing evidence")
    parser.add_argument("--quiet", action="store_true", help="Suppress stdout summary (errors still go to stderr)")
    return parser


def main(argv: Sequence[str] | None = None, *, stdout: TextIO | None = None, stderr: TextIO | None = None) -> int:
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    args = _build_parser().parse_args(argv)
    try:
        manifest = load_golden_manifest(args.golden_set)
        report = run_golden_qa(manifest)
    except (InvestigationGoldenQAError, InvestigationInputError, InvestigationContractError, KeyError, TypeError, ValueError) as exc:
        print(f"error: {redact_diagnostic(exc)}", file=err)
        return EXIT_INPUT_ERROR
    except OSError as exc:
        print(f"error: {redact_diagnostic(exc)}", file=err)
        return EXIT_EXECUTION_ERROR

    if args.print_digests:
        for case in report.cases:
            print(f"{case.case_id} {case.report_digest}", file=out)
        print(f"golden_set_digest {report.golden_set_digest}", file=out)
    if not args.quiet:
        print(
            f"Investigation Golden QA: {'PASS' if report.passed else 'FAIL'} "
            f"({report.passed_cases}/{report.total_cases} cases)",
            file=out,
        )
        print(
            f"  citation_validity={report.citation_validity:.4f} "
            f"({report.citations_valid}/{report.citations_total}) "
            f"original_source_mislabels={report.original_source_mislabels} "
            f"unsupported_affirmatives={report.unsupported_affirmative_conclusions}",
            file=out,
        )
        print(f"  latency_ms mean={report.latency_ms['mean']:.2f} p95={report.latency_ms['p95']:.2f} max={report.latency_ms['max']:.2f}", file=out)
    if not args.print_digests:
        try:
            json_path, md_path = write_qa_evidence(report, Path(args.out))
        except OSError as exc:
            print(f"error: cannot write QA evidence: {exc}", file=err)
            return 1
        if not args.quiet:
            print(f"wrote {json_path}", file=out)
            print(f"wrote {md_path}", file=out)
    if not report.passed:
        for case in report.cases:
            for failure in case.failures:
                print(f"FAIL {case.case_id}: {failure}", file=err)
        return 1
    return EXIT_OK


__all__ = [
    "CATEGORY_TARGETS",
    "DEFAULT_GOLDEN_SET_PATH",
    "DEFAULT_QA_OUT_DIR",
    "GOLDEN_QA_REPORT_SCHEMA",
    "GOLDEN_SET_SCHEMA",
    "MIN_CITATION_VALIDITY",
    "QA_JSON_FILENAME",
    "QA_MARKDOWN_FILENAME",
    "CaseQAResult",
    "CategoryQASummary",
    "CitationCheck",
    "GoldenCase",
    "GoldenQAReport",
    "GoldenSetManifest",
    "InvestigationGoldenQAError",
    "audit_citations",
    "audit_original_source_mislabels",
    "audit_timeline_closure",
    "audit_unsupported_affirmatives",
    "compute_golden_set_digest",
    "evaluate_case",
    "load_golden_manifest",
    "main",
    "render_qa_markdown",
    "report_digest",
    "run_golden_qa",
    "write_qa_evidence",
]


if __name__ == "__main__":
    sys.exit(main())
