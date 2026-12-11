from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from trustforge.commercial_evidence import (
    PUBLIC_REFERENCE_FIELDS,
    EvidenceValidationError,
    compute_content_hash,
    public_evidence_reference,
    validate_evidence,
    validate_evidence_against_payload,
)


ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = ROOT / "docs/contracts/commercial-onchain-evidence-contract-v1.json"
FIXTURE_PATH = ROOT / "tests/fixtures/commercial/onchain_risk_evidence.json"

RFC3339_FORMAT_CHECKER = FormatChecker()


@RFC3339_FORMAT_CHECKER.checks("date-time", raises=ValueError)
def _is_calendar_valid_rfc3339_datetime(value: object) -> bool:
    if not isinstance(value, str):
        return True
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    datetime.fromisoformat(normalized)
    return True


@pytest.fixture(scope="module")
def schema_validator() -> Draft202012Validator:
    schema = json.loads(CONTRACT_PATH.read_text())
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=RFC3339_FORMAT_CHECKER)


@pytest.fixture(scope="module")
def fixtures() -> list[dict[str, Any]]:
    return json.loads(FIXTURE_PATH.read_text())


@pytest.fixture()
def ready_evidence(fixtures: list[dict[str, Any]]) -> dict[str, Any]:
    return dict(fixtures[0]["evidence"])


def _schema_accepts(validator: Draft202012Validator, evidence: dict[str, Any]) -> bool:
    return not list(validator.iter_errors(evidence))


def _runtime_accepts(evidence: dict[str, Any]) -> bool:
    try:
        validate_evidence(evidence)
    except EvidenceValidationError:
        return False
    return True


def test_valid_fixtures_pass_runtime_validation(
    fixtures: list[dict[str, Any]],
) -> None:
    assert len(fixtures) >= 4
    for fixture in fixtures:
        validate_evidence(fixture["evidence"])
        validate_evidence_against_payload(fixture["evidence"], fixture["payload"])


def test_content_hash_is_deterministic_for_normalized_payloads(
    fixtures: list[dict[str, Any]],
) -> None:
    for fixture in fixtures:
        payload = fixture["payload"]
        assert compute_content_hash(payload) == compute_content_hash(
            dict(reversed(list(payload.items())))
        )
        assert compute_content_hash(payload) == fixture["evidence"]["content_hash"]


def test_compute_content_hash_matches_canonical_sha256() -> None:
    payload = {"b": 1, "a": [2, 3]}
    expected = hashlib.sha256(b'{"a":[2,3],"b":1}').hexdigest()
    assert compute_content_hash(payload) == expected


@pytest.mark.parametrize("field", ["content_hash", "raw_payload_reference"])
def test_missing_lineage_fields_fail_fast(
    ready_evidence: dict[str, Any], field: str
) -> None:
    ready_evidence.pop(field)
    with pytest.raises(EvidenceValidationError, match=field):
        validate_evidence(ready_evidence)


def test_hash_mismatch_against_payload_fails(
    fixtures: list[dict[str, Any]],
) -> None:
    evidence = dict(fixtures[0]["evidence"])
    tampered_payload = dict(fixtures[0]["payload"], address="demo-whale-002")
    with pytest.raises(EvidenceValidationError, match="content_hash"):
        validate_evidence_against_payload(evidence, tampered_payload)


def test_non_ready_state_without_reason_fails(ready_evidence: dict[str, Any]) -> None:
    ready_evidence["source_state"] = "blocked"
    with pytest.raises(EvidenceValidationError, match="state_reason"):
        validate_evidence(ready_evidence)


def test_secret_bearing_rows_are_refused_for_rendering(
    ready_evidence: dict[str, Any],
) -> None:
    ready_evidence["api_key"] = "must-never-render"
    with pytest.raises(EvidenceValidationError, match="secret-bearing"):
        public_evidence_reference(ready_evidence)


def test_public_reference_supports_sample_report_lineage_table(
    fixtures: list[dict[str, Any]],
) -> None:
    # docs/commercial/SAMPLE-REPORT-ONCHAIN-RISK.md renders an evidence table
    # with 來源 / 抓取時間 / content hash columns; the public reference must
    # carry exactly those display fields and nothing payload-shaped.
    for fixture in fixtures:
        reference = public_evidence_reference(fixture["evidence"])
        assert set(reference) <= set(PUBLIC_REFERENCE_FIELDS)
        assert reference["content_hash"] == fixture["evidence"]["content_hash"]
        assert reference["raw_payload_reference"].startswith(
            "tests/fixtures/commercial/onchain_risk_evidence.json#"
        )
        assert "payload" not in reference
        for value in reference.values():
            assert value != fixture["payload"]


def test_runtime_validator_matches_json_contract_on_mutation_battery(
    schema_validator: Draft202012Validator,
    ready_evidence: dict[str, Any],
) -> None:
    cases: list[tuple[str, dict[str, Any]]] = [("valid", dict(ready_evidence))]

    for field in (
        "schema_version",
        "provider",
        "source_url",
        "published_at",
        "retrieved_at",
        "license_or_terms",
        "content_hash",
        "raw_payload_reference",
        "normalization_version",
        "source_state",
        "asset_scope",
    ):
        mutated = dict(ready_evidence)
        mutated.pop(field)
        cases.append((f"missing-{field}", mutated))

    for name, field, value in (
        ("hash-uppercase", "content_hash", "A" * 64),
        ("hash-short", "content_hash", "abc123"),
        ("hash-non-hex", "content_hash", "z" * 64),
        ("url-http", "source_url", "http://example.com/x"),
        ("url-incomplete", "source_url", "https://"),
        ("normalizer-shape", "normalization_version", "v1"),
        ("state-unknown", "source_state", "unknown"),
        ("scope-unknown", "asset_scope", "chain"),
        ("published-not-a-date", "published_at", "2026-13-99T99:99:99Z"),
        ("published-no-tz", "published_at", "2026-07-31T12:00:00"),
        ("retrieved-not-a-date", "retrieved_at", "yesterday"),
        ("schema-version-wrong", "schema_version", "v2"),
        ("provider-empty", "provider", ""),
        ("license-empty", "license_or_terms", ""),
        ("raw-ref-empty", "raw_payload_reference", ""),
    ):
        mutated = dict(ready_evidence)
        mutated[field] = value
        cases.append((name, mutated))

    extra = dict(ready_evidence, unexpected_field="nope")
    cases.append(("unknown-field", extra))

    ready_with_reason = dict(ready_evidence, state_reason="optional here")
    cases.append(("ready-with-optional-reason", ready_with_reason))

    blocked_with_reason = dict(
        ready_evidence, source_state="blocked", state_reason="provider 403"
    )
    cases.append(("blocked-with-reason", blocked_with_reason))

    disagreements = []
    for name, evidence in cases:
        schema_ok = _schema_accepts(schema_validator, evidence)
        runtime_ok = _runtime_accepts(evidence)
        if schema_ok != runtime_ok:
            disagreements.append((name, schema_ok, runtime_ok))
    assert not disagreements, f"runtime/schema drift: {disagreements}"


@pytest.mark.parametrize("bad_row", [None, [], "not-a-mapping", 42])
def test_validate_evidence_rejects_non_mapping(bad_row: Any) -> None:
    with pytest.raises(EvidenceValidationError, match="^evidence must be a mapping$"):
        validate_evidence(bad_row)


@pytest.mark.parametrize("bad_row", [None, [], "not-a-mapping", 42])
def test_public_evidence_reference_rejects_non_mapping(bad_row: Any) -> None:
    with pytest.raises(EvidenceValidationError, match="^evidence must be a mapping$"):
        public_evidence_reference(bad_row)


@pytest.mark.parametrize("bad_reason", [None, 123, ["reason"], {"reason": "x"}])
def test_non_string_state_reason_fails(
    ready_evidence: dict[str, Any], bad_reason: Any
) -> None:
    ready_evidence["state_reason"] = bad_reason
    with pytest.raises(EvidenceValidationError, match="state_reason must be a string"):
        validate_evidence(ready_evidence)


@pytest.mark.parametrize("state", ["credential-gated", "archive-required", "blocked"])
def test_non_ready_states_require_reason_and_project_it_when_valid(
    ready_evidence: dict[str, Any], state: str
) -> None:
    ready_evidence["source_state"] = state
    with pytest.raises(EvidenceValidationError, match="state_reason is required"):
        validate_evidence(ready_evidence)

    ready_evidence["state_reason"] = "provider access restricted"
    validate_evidence(ready_evidence)
    reference = public_evidence_reference(ready_evidence)
    assert reference["source_state"] == state
    assert reference["state_reason"] == "provider access restricted"


def test_public_reference_omits_absent_optional_state_reason(
    ready_evidence: dict[str, Any],
) -> None:
    reference = public_evidence_reference(ready_evidence)
    assert "state_reason" not in reference
    assert set(reference) == set(PUBLIC_REFERENCE_FIELDS) - {"state_reason"}


def test_secret_leak_error_lists_sorted_keys_without_exposing_values(
    ready_evidence: dict[str, Any],
) -> None:
    ready_evidence["token"] = "super-secret-token-value"
    ready_evidence["password"] = "super-secret-password-value"
    ready_evidence["api_key"] = "super-secret-api-key-value"
    with pytest.raises(EvidenceValidationError) as exc_info:
        public_evidence_reference(ready_evidence)
    message = str(exc_info.value)
    assert "['api_key', 'password', 'token']" in message
    assert "super-secret" not in message
