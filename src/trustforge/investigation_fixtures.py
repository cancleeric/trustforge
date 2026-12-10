"""Investigation Mode I2: deterministic offline source and archive fixtures (#1459).

Platform-owned fixture boundary on top of the I1 investigation contract
(:mod:`trustforge.investigation_contract`).  It defines six reproducible source
categories covering the Investigation Mode evidence states:

=====================  ===================  ===============  ===========  ==========
Category               Retrieval            Availability     Snapshot     Standalone
=====================  ===================  ===============  ===========  ==========
``live_original``      ``live_http``        ``available``    ``primary``  ``E3``
``official_mirror``    ``official_mirror``  ``available``    ``primary``  ``E3``
``index_metadata``     ``rss_feed`` /       ``metadata_only`` ``tertiary`` ``E1``
                       ``search_index``
``archive_snapshot``   ``web_archive``      ``available``    ``primary``  ``E3``
                       (or ``secondary`` -> ``E1``)
``secondary_quotation`` ``secondary_quote`` ``available``    ``secondary`` ``E1``
``unresolved_source``  ``unresolved``       ``deleted`` /    none         ``E0``
                                            ``unresolved``
=====================  ===================  ===============  ===========  ==========

Design rules:
- Every captured fixture binds its I1 ``SourceSnapshot`` to local payload bytes
  via ``sha256:<64 hex>`` and verifies that ``snapshot.excerpt`` occurs verbatim
  in the payload.  Official mirrors and primary archive captures must reference
  a ``live_original`` or ``unresolved_source`` via ``canonical_url``; when a
  ``live_original`` exists at that URL its exact ``content_sha256`` must match
  (modified/toolbar-injected archives must be ``secondary``).  Anchoring on an
  ``unresolved_source`` (e.g. HTTP 410) lets a verified mirror/archive carry E3.
- Same-origin groups never rely on caller-supplied ``relations``: URL buckets
  (``requested_url`` + ``canonical_url``, transitive) and ``content_sha256``
  buckets compute connected components in O(N α(N)) via bucket representatives.
  Every multi-member component emits a full ``same_source_group``
  (``same_entity``) star to its anchor (smallest-``fixture_id`` ``live_original``
  if present, else smallest ``fixture_id``).  Independent ``corroborates`` edges
  inside one origin group are rejected, and :meth:`FixtureBundle.to_report`
  auto-supplements missing star edges so I1 union-find always rejects same-origin E2.
- A single fixture never declares ``E2`` (needs >=2 independent source groups)
  or ``E4`` (needs an independently reproduced artifact digest).
- Purity: all dataclasses, validators, evidence/report builders, and canonical
  serialization are pure functions with no clock, randomness, or IO.  File
  reading is confined exclusively to :func:`load_fixture_bundle`; no network
  modules are imported anywhere in this module.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, ClassVar, Mapping

from trustforge.investigation_contract import (
    Claim,
    Evidence,
    InvestigationContractError,
    InvestigationReport,
    InvestigationRequest,
    SourceRelation,
    SourceSnapshot,
    canonical_json_bytes,
)

FIXTURE_BUNDLE_SCHEMA = "trustforge.investigation.fixtures/v1"

FIXTURE_CATEGORIES: tuple[str, ...] = (
    "live_original",
    "official_mirror",
    "index_metadata",
    "archive_snapshot",
    "secondary_quotation",
    "unresolved_source",
)

RETRIEVAL_METHODS: tuple[str, ...] = (
    "live_http",
    "official_mirror",
    "rss_feed",
    "search_index",
    "web_archive",
    "secondary_quote",
    "unresolved",
)

AVAILABILITY_STATES: tuple[str, ...] = (
    "available",
    "metadata_only",
    "deleted",
    "unresolved",
)

# Fixed recovery ladder consumed by I3 (#1460): live -> official mirror ->
# search/RSS index -> web archive -> secondary quotation -> unresolved.
RECOVERY_LADDER_ORDER: tuple[str, ...] = FIXTURE_CATEGORIES

# Highest standalone evidence level a single fixture may declare.  E2/E4 are
# multi-fixture / reproduction constructs and are rejected on single fixtures.
FIXTURE_EVIDENCE_LEVELS: tuple[str, ...] = ("E0", "E1", "E3")

_MAX_URL_BYTES = 2048
_MAX_PATH_BYTES = 256
_MAX_PAYLOAD_BYTES = 1_048_576  # 1 MiB per captured payload
_MAX_BUNDLE_BYTES = 4_194_304  # 4 MiB manifest
_MAX_COLLECTION_ITEMS = 10_000

_SHA256 = re.compile(r"sha256:[0-9a-f]{64}\Z", re.ASCII)
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z", re.ASCII)
_ISO_UTC = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z", re.ASCII
)
_URL = re.compile(
    r"https?://"
    r"(?P<host>\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)"
    r"(?::(?P<port>[0-9]{1,5}))?"
    r"(?P<rest>[/?#][^\s\x00-\x1f\x7f]*)?\Z"
)


class InvestigationFixtureError(InvestigationContractError):
    """A source fixture or fixture bundle violates the I2 boundary."""


@dataclass(frozen=True, slots=True)
class FixtureCategoryRule:
    """Structural constraints binding one fixture category to I1 semantics."""

    retrieval_methods: tuple[str, ...]
    snapshot_kinds: tuple[str, ...]
    availabilities: tuple[str, ...]
    requires_archived_at: bool = False


FIXTURE_CATEGORY_RULES: Mapping[str, FixtureCategoryRule] = MappingProxyType(
    {
        "live_original": FixtureCategoryRule(
            retrieval_methods=("live_http",),
            snapshot_kinds=("primary",),
            availabilities=("available",),
        ),
        "official_mirror": FixtureCategoryRule(
            retrieval_methods=("official_mirror",),
            snapshot_kinds=("primary",),
            availabilities=("available",),
        ),
        "index_metadata": FixtureCategoryRule(
            retrieval_methods=("rss_feed", "search_index"),
            snapshot_kinds=("tertiary",),
            availabilities=("metadata_only",),
        ),
        "archive_snapshot": FixtureCategoryRule(
            retrieval_methods=("web_archive",),
            snapshot_kinds=("primary", "secondary"),
            availabilities=("available",),
            requires_archived_at=True,
        ),
        "secondary_quotation": FixtureCategoryRule(
            retrieval_methods=("secondary_quote",),
            snapshot_kinds=("secondary",),
            availabilities=("available",),
        ),
        "unresolved_source": FixtureCategoryRule(
            retrieval_methods=("unresolved",),
            snapshot_kinds=(),
            availabilities=("deleted", "unresolved"),
        ),
    }
)


# ---------------------------------------------------------------------------
# Pure field validators (self-contained; no urllib / socket / clock)
# ---------------------------------------------------------------------------


def _check_id(name: str, value: Any) -> str:
    if not isinstance(value, str) or not _ID.match(value):
        raise InvestigationFixtureError(f"{name} must be a 1-128 char id, got {value!r}")
    return value


def _check_iso(name: str, value: Any) -> str:
    if not isinstance(value, str) or not _ISO_UTC.match(value):
        raise InvestigationFixtureError(
            f"{name} must be an ISO-8601 UTC string (YYYY-MM-DDTHH:MM:SSZ), got {value!r}"
        )
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise InvestigationFixtureError(
            f"{name} must be a valid UTC calendar timestamp, got {value!r}"
        ) from exc
    return value


def _check_utf8(name: str, value: str, *, max_bytes: int) -> None:
    """Bound UTF-8 size and reject lone surrogates as fixture errors."""
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InvestigationFixtureError(
            f"{name} contains unpaired Unicode surrogates"
        ) from exc
    if len(encoded) > max_bytes:
        raise InvestigationFixtureError(f"{name} exceeds {max_bytes} bytes")


def _check_text(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvestigationFixtureError(f"{name} must be a non-empty string")
    _check_utf8(name, value, max_bytes=4096)
    return value


def _check_choice(name: str, value: Any, allowed: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise InvestigationFixtureError(f"{name} must be one of {allowed}, got {value!r}")
    return value


def _strict_fields(cls_name: str, data: Mapping[str, Any], expected: frozenset[str]) -> None:
    if not isinstance(data, Mapping):
        raise InvestigationFixtureError(f"{cls_name} payload must be a JSON object")
    unknown = set(data) - expected
    if unknown:
        raise InvestigationFixtureError(f"{cls_name}: unknown fields {sorted(unknown)}")


def _require_object_list(cls_name: str, field_name: str, value: Any) -> list[Mapping[str, Any]]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise InvestigationFixtureError(
            f"{cls_name} field {field_name!r} must be a list of objects"
        )
    if len(value) > _MAX_COLLECTION_ITEMS:
        raise InvestigationFixtureError(f"{field_name} exceeds {_MAX_COLLECTION_ITEMS} items")
    for item in value:
        if not isinstance(item, Mapping):
            raise InvestigationFixtureError(
                f"{cls_name} field {field_name!r} must be a list of objects"
            )
    return list(value)


def validate_source_url(url: Any, *, field_name: str = "url") -> str:
    """Validate an absolute HTTP(S) URL without importing any network stack.

    Rejects non-HTTP schemes (``file:``, ``javascript:``, ``data:``), embedded
    credentials, whitespace/control characters, malformed hosts, and out-of-range
    ports.  URLs are compared verbatim so fixture canonical bytes stay stable.
    """
    if not isinstance(url, str) or not url:
        raise InvestigationFixtureError(f"{field_name} must be a 1-{_MAX_URL_BYTES} byte URL")
    _check_utf8(field_name, url, max_bytes=_MAX_URL_BYTES)
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url):
        raise InvestigationFixtureError(f"{field_name} contains whitespace or control characters")
    match = _URL.match(url)
    if match is None:
        raise InvestigationFixtureError(f"{field_name} must be an absolute http(s) URL: {url!r}")
    host = match.group("host")
    if host.startswith("["):
        try:
            ipaddress.IPv6Address(host[1:-1])
        except ValueError as exc:
            raise InvestigationFixtureError(
                f"{field_name} has an invalid IPv6 host: {url!r}"
            ) from exc
    else:
        labels = host.split(".")
        if len(host) > 253 or any(
            not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
            for label in labels
        ):
            raise InvestigationFixtureError(f"{field_name} has an invalid host: {url!r}")
    port = match.group("port")
    if port is not None and not (1 <= int(port) <= 65535):
        raise InvestigationFixtureError(f"{field_name} has an invalid port: {url!r}")
    return url


def sha256_digest(payload: bytes) -> str:
    """Return the canonical ``sha256:<64 lowercase hex>`` digest of raw bytes."""
    if not isinstance(payload, bytes):
        raise InvestigationFixtureError("payload must be bytes")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _check_content_path(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise InvestigationFixtureError("content_file must be a non-empty relative POSIX path")
    _check_utf8("content_file", value, max_bytes=_MAX_PATH_BYTES)
    if "\\" in value or any(ord(ch) < 0x20 for ch in value):
        raise InvestigationFixtureError(f"unsafe content_file path: {value!r}")
    parts = value.split("/")
    if value.startswith("/") or any(part in {"", ".", ".."} for part in parts):
        raise InvestigationFixtureError(
            f"content_file must stay inside the bundle directory: {value!r}"
        )
    return value


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InvestigationFixtureError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _reject_non_finite(value: str) -> Any:
    raise InvestigationFixtureError(f"non-finite JSON number is not allowed: {value}")


# ---------------------------------------------------------------------------
# SourceFixture: one retrieval outcome in the source/archive ladder
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SourceFixture:
    """Deterministic retrieval record binding provenance to an I1 snapshot.

    ``payload`` holds the verified local capture bytes in memory (never
    serialized into JSON; ``content_file`` + ``content_sha256`` identify it).
    """

    fixture_id: str
    category: str
    retrieval_method: str
    availability: str
    evidence_level: str
    requested_url: str
    retrieved_at: str
    canonical_url: str = ""
    http_status: int | None = None
    content_type: str = ""
    content_file: str = ""
    content_sha256: str = ""
    archived_at: str = ""
    failure_reason: str = ""
    snapshot: SourceSnapshot | None = None
    payload: bytes = field(default=b"", repr=False)

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "fixture_id",
            "category",
            "retrieval_method",
            "availability",
            "evidence_level",
            "requested_url",
            "retrieved_at",
            "canonical_url",
            "http_status",
            "content_type",
            "content_file",
            "content_sha256",
            "archived_at",
            "failure_reason",
            "snapshot",
        }
    )

    def __post_init__(self) -> None:
        _check_id("fixture_id", self.fixture_id)
        _check_choice("category", self.category, FIXTURE_CATEGORIES)
        _check_choice("retrieval_method", self.retrieval_method, RETRIEVAL_METHODS)
        _check_choice("availability", self.availability, AVAILABILITY_STATES)
        _check_choice("evidence_level", self.evidence_level, FIXTURE_EVIDENCE_LEVELS)
        validate_source_url(self.requested_url, field_name="requested_url")
        _check_iso("retrieved_at", self.retrieved_at)
        if self.http_status is not None and (
            isinstance(self.http_status, bool)
            or not isinstance(self.http_status, int)
            or not (100 <= self.http_status <= 599)
        ):
            raise InvestigationFixtureError(
                f"http_status must be None or an integer in 100..599, got {self.http_status!r}"
            )
        if self.snapshot is not None and not isinstance(self.snapshot, SourceSnapshot):
            raise InvestigationFixtureError("snapshot must be a SourceSnapshot or None")
        if not isinstance(self.payload, bytes):
            raise InvestigationFixtureError("payload must be bytes")

        rule = FIXTURE_CATEGORY_RULES[self.category]
        if self.retrieval_method not in rule.retrieval_methods:
            raise InvestigationFixtureError(
                f"category {self.category!r} requires retrieval_method in "
                f"{rule.retrieval_methods}, got {self.retrieval_method!r}"
            )
        if self.availability not in rule.availabilities:
            raise InvestigationFixtureError(
                f"category {self.category!r} requires availability in "
                f"{rule.availabilities}, got {self.availability!r}"
            )

        if self.snapshot is None:
            self._validate_unresolved()
        else:
            self._validate_captured(self.snapshot, rule)

        if self.payload:
            self._verify_payload_bytes(self.payload)

    def _validate_unresolved(self) -> None:
        if self.category != "unresolved_source":
            raise InvestigationFixtureError(
                f"category {self.category!r} requires a captured SourceSnapshot"
            )
        if self.evidence_level != "E0":
            raise InvestigationFixtureError("unresolved_source without a snapshot must be E0")
        if self.content_file or self.content_sha256 or self.content_type or self.archived_at:
            raise InvestigationFixtureError(
                "unresolved_source must not declare content_file, content_sha256, "
                "content_type, or archived_at"
            )
        if self.canonical_url:
            validate_source_url(self.canonical_url, field_name="canonical_url")
        if self.payload:
            raise InvestigationFixtureError("unresolved_source must not carry payload bytes")
        _check_text("failure_reason", self.failure_reason)
        if self.availability == "deleted":
            if self.http_status not in {404, 410}:
                raise InvestigationFixtureError(
                    "deleted availability requires http_status 404 or 410"
                )
        elif self.http_status is not None:
            raise InvestigationFixtureError(
                "transport-unresolved availability requires http_status=None"
            )

    def _validate_captured(self, snapshot: SourceSnapshot, rule: FixtureCategoryRule) -> None:
        if self.category == "unresolved_source":
            raise InvestigationFixtureError("unresolved_source must not carry a SourceSnapshot")
        if self.failure_reason:
            raise InvestigationFixtureError("captured fixtures must not set failure_reason")
        if self.availability == "available" and (
            self.http_status is None or not (200 <= self.http_status < 300)
        ):
            raise InvestigationFixtureError("available fixtures require a 2xx http_status")
        if self.availability == "metadata_only" and self.http_status != 200:
            raise InvestigationFixtureError("metadata_only fixtures require http_status=200")
        if snapshot.kind not in rule.snapshot_kinds:
            raise InvestigationFixtureError(
                f"category {self.category!r} requires snapshot.kind in {rule.snapshot_kinds}, "
                f"got {snapshot.kind!r}"
            )

        _check_content_path(self.content_file)
        _check_text("content_type", self.content_type)
        if not isinstance(self.content_sha256, str) or not _SHA256.match(self.content_sha256):
            raise InvestigationFixtureError(
                f"content_sha256 must match sha256:<64 hex>, got {self.content_sha256!r}"
            )
        if snapshot.content_hash != self.content_sha256:
            raise InvestigationFixtureError("snapshot.content_hash must equal content_sha256")
        if snapshot.uri != self.requested_url:
            raise InvestigationFixtureError("snapshot.uri must equal requested_url")
        if snapshot.captured_at != self.retrieved_at:
            raise InvestigationFixtureError("snapshot.captured_at must equal retrieved_at")
        if not snapshot.excerpt:
            raise InvestigationFixtureError("captured snapshot requires a non-empty excerpt")

        if rule.requires_archived_at:
            _check_iso("archived_at", self.archived_at)
            if self.archived_at > self.retrieved_at:
                raise InvestigationFixtureError("archived_at must not be after retrieved_at")
        elif self.archived_at:
            raise InvestigationFixtureError("archived_at is only valid for archive_snapshot")

        if self.canonical_url:
            validate_source_url(self.canonical_url, field_name="canonical_url")
        elif self.category in {"official_mirror", "archive_snapshot"}:
            raise InvestigationFixtureError(f"{self.category} requires an explicit canonical_url")
        else:
            object.__setattr__(self, "canonical_url", self.requested_url)
        if self.category in {"official_mirror", "archive_snapshot"} and (
            self.canonical_url == self.requested_url
        ):
            raise InvestigationFixtureError(
                f"{self.category} canonical_url must differ from requested_url"
            )

        expected_level = (
            "E3" if self.availability == "available" and snapshot.kind == "primary" else "E1"
        )
        if self.evidence_level != expected_level:
            raise InvestigationFixtureError(
                f"fixture {self.fixture_id} ({self.category}, kind={snapshot.kind}, "
                f"availability={self.availability}) supports standalone {expected_level}, "
                f"got {self.evidence_level}; E2/E4 require multi-fixture or reproduction evidence"
            )

    def _verify_payload_bytes(self, payload: bytes) -> None:
        if self.snapshot is None:
            raise InvestigationFixtureError("unresolved_source must not carry payload bytes")
        if not payload or len(payload) > _MAX_PAYLOAD_BYTES:
            raise InvestigationFixtureError(
                f"payload for {self.fixture_id} must be 1..{_MAX_PAYLOAD_BYTES} bytes"
            )
        actual = sha256_digest(payload)
        if actual != self.content_sha256:
            raise InvestigationFixtureError(
                f"payload sha256 mismatch for {self.fixture_id}: "
                f"expected {self.content_sha256}, got {actual}"
            )
        _check_utf8("snapshot.excerpt", self.snapshot.excerpt, max_bytes=4096)
        if self.snapshot.excerpt.encode("utf-8") not in payload:
            raise InvestigationFixtureError(
                f"snapshot excerpt for {self.fixture_id} does not occur verbatim in payload"
            )

    @property
    def has_verified_payload(self) -> bool:
        """True when captured payload bytes are attached and hash-verified."""
        return self.snapshot is not None and bool(self.payload)

    def with_payload(self, payload: bytes) -> "SourceFixture":
        """Pure: return a copy with payload attached after sha256/excerpt verification."""
        self._verify_payload_bytes(payload)
        return replace(self, payload=payload)

    def to_evidence(self, *, evidence_id: str, claim_id: str, note: str = "") -> Evidence:
        """Pure: build I1 ``Evidence`` at this fixture's standalone level.

        E1/E3 require the payload to have been hash-verified first so callers
        cannot mint sourced evidence from unverified metadata.
        """
        if self.snapshot is not None and not self.has_verified_payload:
            raise InvestigationFixtureError(
                f"fixture {self.fixture_id} payload must be loaded and verified "
                "before building evidence"
            )
        try:
            evidence = Evidence(
                evidence_id=evidence_id,
                claim_id=claim_id,
                level=self.evidence_level,
                snapshot_ids=(
                    (self.snapshot.snapshot_id,) if self.snapshot is not None else ()
                ),
                note=note,
            )
            if self.snapshot is not None:
                evidence.validate_against_snapshots(
                    {self.snapshot.snapshot_id: self.snapshot}
                )
        except (InvestigationContractError, UnicodeEncodeError) as exc:
            raise InvestigationFixtureError(
                f"fixture {self.fixture_id} cannot build valid evidence: {exc}"
            ) from exc
        return evidence

    def to_dict(self) -> dict[str, Any]:
        return {
            "fixture_id": self.fixture_id,
            "category": self.category,
            "retrieval_method": self.retrieval_method,
            "availability": self.availability,
            "evidence_level": self.evidence_level,
            "requested_url": self.requested_url,
            "retrieved_at": self.retrieved_at,
            "canonical_url": self.canonical_url,
            "http_status": self.http_status,
            "content_type": self.content_type,
            "content_file": self.content_file,
            "content_sha256": self.content_sha256,
            "archived_at": self.archived_at,
            "failure_reason": self.failure_reason,
            "snapshot": self.snapshot.to_dict() if self.snapshot is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SourceFixture":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        snapshot_data = data.get("snapshot")
        if snapshot_data is not None and not isinstance(snapshot_data, Mapping):
            raise InvestigationFixtureError("snapshot must be a JSON object or null")
        try:
            snapshot = (
                SourceSnapshot.from_dict(snapshot_data)
                if snapshot_data is not None
                else None
            )
            return cls(
                fixture_id=data["fixture_id"],
                category=data["category"],
                retrieval_method=data["retrieval_method"],
                availability=data["availability"],
                evidence_level=data["evidence_level"],
                requested_url=data["requested_url"],
                retrieved_at=data["retrieved_at"],
                canonical_url=data.get("canonical_url", ""),
                http_status=data.get("http_status"),
                content_type=data.get("content_type", ""),
                content_file=data.get("content_file", ""),
                content_sha256=data.get("content_sha256", ""),
                archived_at=data.get("archived_at", ""),
                failure_reason=data.get("failure_reason", ""),
                snapshot=snapshot,
            )
        except InvestigationFixtureError:
            raise
        except KeyError as exc:
            raise InvestigationFixtureError(f"SourceFixture missing field {exc}") from exc
        except (InvestigationContractError, UnicodeEncodeError) as exc:
            raise InvestigationFixtureError(
                f"SourceFixture has an invalid nested snapshot or field: {exc}"
            ) from exc


# ---------------------------------------------------------------------------
# FixtureBundle: deterministic collection + relations + report bridge
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FixtureBundle:
    """Immutable, canonical-JSON fixture collection for I3/I4 consumption."""

    bundle_id: str
    description: str
    created_at: str
    fixtures: tuple[SourceFixture, ...]
    relations: tuple[SourceRelation, ...] = ()

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"schema", "bundle_id", "description", "created_at", "fixtures", "relations"}
    )

    def __post_init__(self) -> None:
        _check_id("bundle_id", self.bundle_id)
        _check_text("description", self.description)
        _check_iso("created_at", self.created_at)
        for name in ("fixtures", "relations"):
            value = getattr(self, name)
            if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
                raise InvestigationFixtureError(f"{name} must be a sequence")
            if len(value) > _MAX_COLLECTION_ITEMS:
                raise InvestigationFixtureError(f"{name} exceeds {_MAX_COLLECTION_ITEMS} items")
            object.__setattr__(self, name, tuple(value))

        fixture_ids: set[str] = set()
        snapshot_ids: set[str] = set()
        for fixture in self.fixtures:
            if not isinstance(fixture, SourceFixture):
                raise InvestigationFixtureError("fixtures entries must be SourceFixture instances")
            if fixture.fixture_id in fixture_ids:
                raise InvestigationFixtureError(f"duplicate fixture_id {fixture.fixture_id!r}")
            fixture_ids.add(fixture.fixture_id)
            if fixture.snapshot is not None:
                sid = fixture.snapshot.snapshot_id
                if sid in snapshot_ids:
                    raise InvestigationFixtureError(f"duplicate snapshot_id {sid!r}")
                snapshot_ids.add(sid)

        relation_ids: set[str] = set()
        for relation in self.relations:
            if not isinstance(relation, SourceRelation):
                raise InvestigationFixtureError(
                    "relations entries must be SourceRelation instances"
                )
            if relation.relation_id in relation_ids:
                raise InvestigationFixtureError(f"duplicate relation_id {relation.relation_id!r}")
            relation_ids.add(relation.relation_id)
            if relation.from_snapshot == relation.to_snapshot:
                raise InvestigationFixtureError(
                    f"relation {relation.relation_id} must not be a self-loop"
                )
            for endpoint in (relation.from_snapshot, relation.to_snapshot):
                if endpoint not in snapshot_ids:
                    raise InvestigationFixtureError(
                        f"relation {relation.relation_id} references unknown snapshot {endpoint!r}"
                    )

        self._validate_origin_constraints()

    def _captured_pairs(self) -> list[tuple[SourceFixture, SourceSnapshot]]:
        """Captured fixtures paired with their snapshots (type-narrowed)."""
        pairs: list[tuple[SourceFixture, SourceSnapshot]] = []
        for fixture in self.fixtures:
            snapshot = fixture.snapshot
            if snapshot is not None:
                pairs.append((fixture, snapshot))
        return pairs

    def _origin_star_edges(self) -> tuple[tuple[str, str], ...]:
        """Shared same-origin partition as ``(member_snapshot_id, anchor_id)`` stars.

        Both ``requested_url`` and ``canonical_url`` feed URL buckets, and
        ``content_sha256`` feeds hash buckets.  Each bucket unions its members
        against the bucket's first entry only (O(N α(N)), never all-pairs), so
        repeated live captures, cyclic/multi-hop canonical links, shared-hash
        bridges, and live-less verbatim reposts all land in one component.

        Every component of size > 1 emits a full star to its anchor: the
        smallest-``fixture_id`` ``live_original`` when present, otherwise the
        smallest ``fixture_id`` in the component.  Output is sorted and fully
        deterministic regardless of input fixture order.
        """
        captured = self._captured_pairs()
        parent = {fixture.fixture_id: fixture.fixture_id for fixture, _ in captured}

        def _find(fid: str) -> str:
            root = fid
            while parent[root] != root:
                root = parent[root]
            while parent[fid] != root:
                parent[fid], fid = root, parent[fid]
            return root

        def _union(left: str, right: str) -> None:
            ra, rb = _find(left), _find(right)
            if ra == rb:
                return
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

        by_url: dict[str, str] = {}
        by_hash: dict[str, str] = {}
        for fixture, _ in captured:
            fid = fixture.fixture_id
            _union(fid, by_url.setdefault(fixture.requested_url, fid))
            if fixture.canonical_url != fixture.requested_url:
                _union(fid, by_url.setdefault(fixture.canonical_url, fid))
            _union(fid, by_hash.setdefault(fixture.content_sha256, fid))

        components: dict[str, list[tuple[SourceFixture, SourceSnapshot]]] = {}
        for fixture, snapshot in captured:
            components.setdefault(_find(fixture.fixture_id), []).append((fixture, snapshot))

        stars: list[tuple[str, str]] = []
        for members in components.values():
            if len(members) <= 1:
                continue
            lives = [m for m in members if m[0].category == "live_original"]
            _, anchor_snap = min(lives or members, key=lambda m: m[0].fixture_id)
            for member, member_snap in members:
                if member_snap.snapshot_id != anchor_snap.snapshot_id:
                    stars.append((member_snap.snapshot_id, anchor_snap.snapshot_id))
        return tuple(sorted(stars))

    def _validate_origin_constraints(self) -> None:
        """Enforce mirror/primary-archive attribution and same-origin honesty."""
        captured = self._captured_pairs()
        live_hashes_by_url: dict[str, set[str]] = {}
        unresolved_urls: set[str] = set()
        for fixture in self.fixtures:
            if fixture.category == "live_original":
                live_hashes_by_url.setdefault(fixture.requested_url, set()).add(
                    fixture.content_sha256
                )
            elif fixture.category == "unresolved_source":
                unresolved_urls.add(fixture.requested_url)

        for fixture, snapshot in captured:
            is_primary_archive = (
                fixture.category == "archive_snapshot" and snapshot.kind == "primary"
            )
            if fixture.category != "official_mirror" and not is_primary_archive:
                continue
            live_hashes = live_hashes_by_url.get(fixture.canonical_url)
            if live_hashes is None:
                if fixture.canonical_url not in unresolved_urls:
                    raise InvestigationFixtureError(
                        f"{fixture.category} {fixture.fixture_id} canonical_url must match "
                        "a live_original.requested_url or unresolved_source.requested_url "
                        "in the same bundle"
                    )
            elif fixture.content_sha256 not in live_hashes:
                raise InvestigationFixtureError(
                    f"{fixture.category} {fixture.fixture_id} content_sha256 must equal "
                    "the referenced live_original; modified archives must use "
                    "kind='secondary' (E1), not primary/E3"
                )

        # Union-find over the exact same star partition used by
        # effective_relations(), plus explicit same-origin signals (mirroring
        # I1's same_group/derives_from/same_entity/source_id semantics).
        snap_to_fixture: dict[str, str] = {}
        source_pairs: list[tuple[str, str]] = []
        by_source: dict[str, str] = {}
        parent: dict[str, str] = {}
        for fixture, snapshot in captured:
            fid = fixture.fixture_id
            parent[fid] = fid
            snap_to_fixture[snapshot.snapshot_id] = fid
            rep_source = by_source.setdefault(snapshot.source_id, fid)
            if rep_source != fid:
                source_pairs.append((fid, rep_source))

        def _find(fid: str) -> str:
            while parent[fid] != fid:
                parent[fid] = parent[parent[fid]]
                fid = parent[fid]
            return fid

        def _union(left: str, right: str) -> None:
            parent[_find(left)] = _find(right)

        for source_left, source_right in source_pairs:
            _union(source_left, source_right)

        for member_sid, anchor_sid in self._origin_star_edges():
            _union(snap_to_fixture[member_sid], snap_to_fixture[anchor_sid])
        for relation in self.relations:
            if (
                relation.relation in {"same_source_group", "derives_from"}
                or relation.independence == "same_entity"
            ):
                _union(
                    snap_to_fixture[relation.from_snapshot],
                    snap_to_fixture[relation.to_snapshot],
                )
        for relation in self.relations:
            if relation.relation == "corroborates" and relation.independence == "independent":
                left = snap_to_fixture[relation.from_snapshot]
                right = snap_to_fixture[relation.to_snapshot]
                if _find(left) == _find(right):
                    raise InvestigationFixtureError(
                        f"relation {relation.relation_id} declares independent corroboration "
                        f"between same-origin snapshots {relation.from_snapshot} and "
                        f"{relation.to_snapshot}"
                    )

    def effective_relations(self) -> tuple[SourceRelation, ...]:
        """Declared relations plus auto-derived ``same_source_group`` star edges.

        Uses the exact same ``_origin_star_edges()`` partition as validation.
        Callers assembling I1 reports manually must use this instead of raw
        ``self.relations`` so omitted relations cannot bypass origin grouping.
        """
        explicit_parent: dict[str, str] = {}

        def _find_explicit(sid: str) -> str:
            explicit_parent.setdefault(sid, sid)
            root = sid
            while explicit_parent[root] != root:
                root = explicit_parent[root]
            while explicit_parent[sid] != root:
                explicit_parent[sid], sid = root, explicit_parent[sid]
            return root

        for relation in self.relations:
            if (
                relation.relation in {"same_source_group", "derives_from"}
                or relation.independence == "same_entity"
            ):
                left = _find_explicit(relation.from_snapshot)
                right = _find_explicit(relation.to_snapshot)
                if left != right:
                    explicit_parent[right] = left

        used_ids = {r.relation_id for r in self.relations}
        supplemented = list(self.relations)
        for member_sid, anchor_sid in self._origin_star_edges():
            if _find_explicit(member_sid) == _find_explicit(anchor_sid):
                continue
            digest = hashlib.sha256(
                f"{member_sid}\0{anchor_sid}".encode("utf-8")
            ).hexdigest()
            relation_id = f"auto-origin-{digest}"
            if relation_id in used_ids:
                raise InvestigationFixtureError(
                    f"auto-derived relation_id collision for {member_sid} -> {anchor_sid}"
                )
            used_ids.add(relation_id)
            explicit_parent[_find_explicit(member_sid)] = _find_explicit(anchor_sid)
            supplemented.append(
                SourceRelation(
                    relation_id=relation_id,
                    from_snapshot=member_sid,
                    to_snapshot=anchor_sid,
                    relation="same_source_group",
                    independence="same_entity",
                    note="auto-derived same-origin star (canonical_url or content_sha256)",
                )
            )
        return tuple(sorted(supplemented, key=lambda r: r.relation_id))

    @property
    def covered_categories(self) -> frozenset[str]:
        return frozenset(f.category for f in self.fixtures)

    @property
    def missing_categories(self) -> tuple[str, ...]:
        covered = self.covered_categories
        return tuple(c for c in FIXTURE_CATEGORIES if c not in covered)

    def require_full_coverage(self) -> None:
        missing = self.missing_categories
        if missing:
            raise InvestigationFixtureError(
                f"bundle {self.bundle_id} missing categories: {missing}"
            )

    @property
    def snapshot_map(self) -> dict[str, SourceSnapshot]:
        return {
            f.snapshot.snapshot_id: f.snapshot
            for f in self.fixtures
            if f.snapshot is not None
        }

    def get(self, fixture_id: str) -> SourceFixture:
        for fixture in self.fixtures:
            if fixture.fixture_id == fixture_id:
                return fixture
        raise InvestigationFixtureError(f"unknown fixture_id {fixture_id!r}")

    def by_category(self, category: str) -> tuple[SourceFixture, ...]:
        _check_choice("category", category, FIXTURE_CATEGORIES)
        return tuple(f for f in self.fixtures if f.category == category)

    def available_fixtures(self) -> tuple[SourceFixture, ...]:
        """Hash-verified captured fixtures in deterministic recovery order.

        Includes ``metadata_only`` index snapshots (RSS/search) alongside
        full-content captures; excludes ``unresolved_source`` entries.
        """
        return tuple(f for f in self.recovery_candidates() if f.has_verified_payload)

    def recovery_candidates(self) -> tuple[SourceFixture, ...]:
        """Deterministic I3 recovery ladder order (live -> ... -> unresolved).

        Ties inside one category break by ``(retrieved_at, fixture_id)`` so the
        ordering never depends on manifest ordering or dict/hash iteration.
        """
        rank = {category: idx for idx, category in enumerate(RECOVERY_LADDER_ORDER)}
        return tuple(
            sorted(
                self.fixtures,
                key=lambda f: (rank[f.category], f.retrieved_at, f.fixture_id),
            )
        )

    def to_report(
        self,
        *,
        report_id: str,
        investigation_id: str,
        request: InvestigationRequest,
        claims: tuple[Claim, ...] = (),
        evidences: tuple[Evidence, ...] = (),
        generated_at: str,
        artifact_digests: tuple[str, ...] = (),
    ) -> InvestigationReport:
        """Pure: assemble an I1 report over verified snapshots + bundle relations.

        Delegates E2/E3/E4 source-group independence, contradiction, and claim
        verification gates to :class:`InvestigationReport`.
        """
        unverified = [
            f.fixture_id
            for f in self.fixtures
            if f.snapshot is not None and not f.has_verified_payload
        ]
        if unverified:
            raise InvestigationFixtureError(
                f"cannot build report from unverified fixture payloads: {unverified}"
            )
        if not isinstance(request, InvestigationRequest):
            raise InvestigationFixtureError("request must be an InvestigationRequest")
        for name, value, expected_type in (
            ("claims", claims, Claim),
            ("evidences", evidences, Evidence),
        ):
            if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
                raise InvestigationFixtureError(f"{name} must be a sequence")
            if any(not isinstance(item, expected_type) for item in value):
                raise InvestigationFixtureError(f"{name} entries have an invalid type")
        if isinstance(artifact_digests, (str, bytes)) or not isinstance(
            artifact_digests, (list, tuple)
        ):
            raise InvestigationFixtureError("artifact_digests must be a sequence of strings")
        try:
            return InvestigationReport(
                report_id=report_id,
                investigation_id=investigation_id,
                request=request,
                claims=tuple(claims),
                evidences=tuple(evidences),
                snapshots=tuple(
                    f.snapshot
                    for f in self.recovery_candidates()
                    if f.snapshot is not None
                ),
                relations=self.effective_relations(),
                artifact_digests=tuple(artifact_digests),
                generated_at=generated_at,
            )
        except InvestigationFixtureError:
            raise
        except (InvestigationContractError, UnicodeEncodeError) as exc:
            raise InvestigationFixtureError(
                f"bundle {self.bundle_id} cannot assemble a valid report: {exc}"
            ) from exc

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": FIXTURE_BUNDLE_SCHEMA,
            "bundle_id": self.bundle_id,
            "description": self.description,
            "created_at": self.created_at,
            "fixtures": [
                f.to_dict() for f in sorted(self.fixtures, key=lambda f: f.fixture_id)
            ],
            "relations": [
                r.to_dict() for r in sorted(self.relations, key=lambda r: r.relation_id)
            ],
        }

    def to_canonical_bytes(self) -> bytes:
        try:
            return canonical_json_bytes(self.to_dict())
        except (InvestigationContractError, UnicodeEncodeError) as exc:
            raise InvestigationFixtureError(
                f"bundle {self.bundle_id} is not canonically serializable: {exc}"
            ) from exc

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "FixtureBundle":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        schema = data.get("schema")
        if schema != FIXTURE_BUNDLE_SCHEMA:
            raise InvestigationFixtureError(
                f"schema must be {FIXTURE_BUNDLE_SCHEMA!r}, got {schema!r}"
            )
        try:
            raw_fixtures = _require_object_list(cls.__name__, "fixtures", data["fixtures"])
            raw_relations = _require_object_list(
                cls.__name__, "relations", data.get("relations", ())
            )
            return cls(
                bundle_id=data["bundle_id"],
                description=data["description"],
                created_at=data["created_at"],
                fixtures=tuple(SourceFixture.from_dict(f) for f in raw_fixtures),
                relations=tuple(SourceRelation.from_dict(r) for r in raw_relations),
            )
        except InvestigationFixtureError:
            raise
        except KeyError as exc:
            raise InvestigationFixtureError(f"FixtureBundle missing field {exc}") from exc
        except (InvestigationContractError, UnicodeEncodeError) as exc:
            raise InvestigationFixtureError(
                f"FixtureBundle has an invalid nested relation or field: {exc}"
            ) from exc

    @classmethod
    def from_canonical_bytes(cls, payload: bytes) -> "FixtureBundle":
        if not isinstance(payload, bytes) or len(payload) > _MAX_BUNDLE_BYTES:
            raise InvestigationFixtureError("fixture bundle payload exceeds size limit")
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InvestigationFixtureError(
                f"fixture bundle is not valid UTF-8: {exc}"
            ) from exc
        try:
            data = json.loads(
                text,
                object_pairs_hook=_reject_duplicate_keys,
                parse_constant=_reject_non_finite,
            )
        except InvestigationFixtureError:
            raise
        except (json.JSONDecodeError, RecursionError) as exc:
            raise InvestigationFixtureError(f"fixture bundle is not valid JSON: {exc}") from exc
        except ValueError as exc:
            raise InvestigationFixtureError(
                f"fixture bundle JSON value is invalid or out of range: {exc}"
            ) from exc
        if not isinstance(data, dict):
            raise InvestigationFixtureError("fixture bundle payload must be a JSON object")
        return cls.from_dict(data)


def parse_fixture_bundle(payload: bytes) -> FixtureBundle:
    """Pure in-memory parser (no file IO); payloads are attached separately."""
    return FixtureBundle.from_canonical_bytes(payload)


# ---------------------------------------------------------------------------
# Loader boundary: the ONLY filesystem-touching function in this module
# ---------------------------------------------------------------------------


def load_fixture_bundle(
    path: str | Path, *, require_full_coverage: bool = False
) -> FixtureBundle:
    """Load a bundle manifest and hash-verify all local payload files.

    All filesystem reads live here; downstream validation, evidence building,
    ladder ordering, and canonical serialization remain pure in-memory calls.
    """
    bundle_path = Path(path)
    try:
        if bundle_path.is_symlink() or not bundle_path.is_file():
            raise InvestigationFixtureError(
                f"fixture bundle is not a regular file: {bundle_path}"
            )
        if bundle_path.stat().st_size > _MAX_BUNDLE_BYTES:
            raise InvestigationFixtureError("fixture bundle exceeds size limit")
        raw = bundle_path.read_bytes()
    except OSError as exc:
        raise InvestigationFixtureError(f"cannot read fixture bundle {bundle_path}: {exc}") from exc
    if len(raw) > _MAX_BUNDLE_BYTES:
        raise InvestigationFixtureError("fixture bundle exceeds size limit")

    bundle = FixtureBundle.from_canonical_bytes(raw)
    if require_full_coverage:
        bundle.require_full_coverage()

    root = bundle_path.resolve().parent
    loaded: list[SourceFixture] = []
    for fixture in bundle.fixtures:
        if fixture.snapshot is None:
            loaded.append(fixture)
            continue
        candidate = root / fixture.content_file
        try:
            if candidate.is_symlink():
                raise InvestigationFixtureError(
                    f"fixture {fixture.fixture_id} payload must not be a symlink"
                )
            resolved = candidate.resolve()
            if not resolved.is_relative_to(root) or resolved == root:
                raise InvestigationFixtureError(
                    f"fixture {fixture.fixture_id} content_file escapes bundle directory"
                )
            if not resolved.is_file():
                raise InvestigationFixtureError(
                    f"fixture {fixture.fixture_id} payload file not found: {fixture.content_file}"
                )
            if resolved.stat().st_size > _MAX_PAYLOAD_BYTES:
                raise InvestigationFixtureError(
                    f"fixture {fixture.fixture_id} payload exceeds size limit"
                )
            payload = resolved.read_bytes()
        except OSError as exc:
            raise InvestigationFixtureError(
                f"cannot read payload for fixture {fixture.fixture_id}: {exc}"
            ) from exc
        loaded.append(fixture.with_payload(payload))
    return replace(bundle, fixtures=tuple(loaded))


__all__ = [
    "AVAILABILITY_STATES",
    "FIXTURE_BUNDLE_SCHEMA",
    "FIXTURE_CATEGORIES",
    "FIXTURE_CATEGORY_RULES",
    "FIXTURE_EVIDENCE_LEVELS",
    "FixtureBundle",
    "FixtureCategoryRule",
    "InvestigationFixtureError",
    "RECOVERY_LADDER_ORDER",
    "RETRIEVAL_METHODS",
    "SourceFixture",
    "load_fixture_bundle",
    "parse_fixture_bundle",
    "sha256_digest",
    "validate_source_url",
]
