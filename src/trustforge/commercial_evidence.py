"""Fail-fast runtime validation for commercial on-chain Evidence rows.

The machine-readable contract lives at
``docs/contracts/commercial-onchain-evidence-contract-v1.json`` (#1424). This
module is the runtime half of that contract (#1428): report and sample-report
code must validate every Evidence row through here so a commercial report can
never be produced from lineage that lacks a verifiable ``content_hash`` or
``raw_payload_reference``.

``tests/test_commercial_evidence.py`` keeps this validator in parity with the
JSON contract, so the two cannot drift apart silently.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any, Mapping

EVIDENCE_CONTRACT_SCHEMA_VERSION = "commercial-onchain-evidence-v1"

SOURCE_STATES = ("ready", "credential-gated", "archive-required", "blocked")
ASSET_SCOPES = ("token", "wallet", "transaction", "entity")
NON_READY_STATES = frozenset({"credential-gated", "archive-required", "blocked"})

REQUIRED_FIELDS = (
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
)
OPTIONAL_FIELDS = ("state_reason",)

_CONTENT_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_NORMALIZATION_VERSION_RE = re.compile(r"^onchain-risk-normalizer-v[0-9]+$")
_SOURCE_URL_RE = re.compile(r"^https://[^\s/]+(?:/.*)?$")
_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)

# Keys that must never ride along inside an Evidence row headed for a report:
# they indicate a raw or secret-bearing provider payload leaked into the
# lineage envelope.
SECRET_BEARING_KEYS = frozenset(
    {
        "payload",
        "raw_payload",
        "secret",
        "secrets",
        "api_key",
        "apikey",
        "token",
        "access_token",
        "private_key",
        "password",
        "authorization",
    }
)

# The only fields a report may display or link. Everything else stays out of
# rendered output by construction.
PUBLIC_REFERENCE_FIELDS = (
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
    "state_reason",
)


class EvidenceValidationError(ValueError):
    """A commercial Evidence row violated the evidence contract."""


def compute_content_hash(payload: Any) -> str:
    """Deterministic SHA-256 over the canonical JSON form of ``payload``."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _is_rfc3339(value: str) -> bool:
    if not _RFC3339_RE.match(value):
        return False
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return True


def validate_evidence(evidence: Mapping[str, Any]) -> None:
    """Fail fast when ``evidence`` violates the commercial evidence contract.

    Raises :class:`EvidenceValidationError` listing every violation found, so
    callers stop before a report is assembled from untraceable lineage.
    """
    if not isinstance(evidence, Mapping):
        raise EvidenceValidationError("evidence must be a mapping")

    violations: list[str] = []

    unknown = sorted(set(evidence) - set(REQUIRED_FIELDS) - set(OPTIONAL_FIELDS))
    if unknown:
        violations.append(f"unknown fields: {unknown}")

    for field in REQUIRED_FIELDS:
        if field not in evidence:
            violations.append(f"missing required field: {field}")
    if violations:
        raise EvidenceValidationError("; ".join(violations))

    for field in ("provider", "license_or_terms", "raw_payload_reference"):
        if not isinstance(evidence[field], str) or not evidence[field]:
            violations.append(f"{field} must be a non-empty string")

    if evidence["schema_version"] != EVIDENCE_CONTRACT_SCHEMA_VERSION:
        violations.append(
            f"schema_version must be {EVIDENCE_CONTRACT_SCHEMA_VERSION!r}"
        )

    source_url = evidence["source_url"]
    if not isinstance(source_url, str) or not _SOURCE_URL_RE.match(source_url):
        violations.append("source_url must be an https URL")

    for field in ("published_at", "retrieved_at"):
        value = evidence[field]
        if not isinstance(value, str) or not _is_rfc3339(value):
            violations.append(f"{field} must be an RFC 3339 date-time")

    content_hash = evidence["content_hash"]
    if not isinstance(content_hash, str) or not _CONTENT_HASH_RE.match(content_hash):
        violations.append("content_hash must be 64 lowercase hex characters")

    normalization_version = evidence["normalization_version"]
    if not isinstance(normalization_version, str) or not _NORMALIZATION_VERSION_RE.match(
        normalization_version
    ):
        violations.append(
            "normalization_version must look like onchain-risk-normalizer-v<N>"
        )

    source_state = evidence["source_state"]
    if source_state not in SOURCE_STATES:
        violations.append(f"source_state must be one of {list(SOURCE_STATES)}")
    elif source_state in NON_READY_STATES and "state_reason" not in evidence:
        violations.append(f"state_reason is required when source_state={source_state!r}")

    if evidence["asset_scope"] not in ASSET_SCOPES:
        violations.append(f"asset_scope must be one of {list(ASSET_SCOPES)}")

    if "state_reason" in evidence and not isinstance(evidence["state_reason"], str):
        violations.append("state_reason must be a string")

    if violations:
        raise EvidenceValidationError("; ".join(violations))


def validate_evidence_against_payload(
    evidence: Mapping[str, Any], payload: Any
) -> None:
    """Validate ``evidence`` and prove its hash commits to ``payload``."""
    validate_evidence(evidence)
    expected = compute_content_hash(payload)
    if evidence["content_hash"] != expected:
        raise EvidenceValidationError(
            "content_hash does not match the normalized payload: "
            f"evidence={evidence['content_hash']} payload={expected}"
        )


def public_evidence_reference(evidence: Mapping[str, Any]) -> dict[str, Any]:
    """Return the display-safe subset of ``evidence`` for report rendering.

    Reports and sample reports link lineage through this reference. It raises
    rather than render when the row carries secret-bearing fields, and it only
    ever returns contract fields, so raw payloads cannot leak into output.
    """
    if not isinstance(evidence, Mapping):
        raise EvidenceValidationError("evidence must be a mapping")
    leaked = sorted(SECRET_BEARING_KEYS & set(evidence))
    if leaked:
        raise EvidenceValidationError(
            f"evidence carries secret-bearing fields, refusing to render: {leaked}"
        )
    validate_evidence(evidence)
    return {
        field: evidence[field] for field in PUBLIC_REFERENCE_FIELDS if field in evidence
    }
