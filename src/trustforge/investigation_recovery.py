"""Investigation Mode I3: deterministic source recovery ladder (#1460).

Platform-owned orchestration on top of the I1 investigation contract
(:mod:`trustforge.investigation_contract`) and I2 source fixtures
(:mod:`trustforge.investigation_fixtures`).  The recovery order is fixed:

``live -> official_mirror -> index_cache -> archive -> secondary_quote``
``-> inference -> unresolved``

Evidence-level and provenance rules (issue #1460 acceptance criteria):
- ``live_original`` -> standalone ``E3`` (``verified``), and is the **only**
  rung that may set ``is_original_source=True``.
- ``official_mirror`` and primary ``archive_snapshot`` -> standalone ``E3``
  (``verified``) against an authoritative copy, always with
  ``is_original_source=False`` (mirrors/archives never impersonate the live
  original, even when anchored on a 410 ``unresolved_source``).
- ``index_metadata`` (RSS/search) -> ``metadata_only`` ``E1`` (``partial``):
  a snippet never settles a claim and never stops the ladder from checking
  archives or secondary reports.
- Secondary ``archive_snapshot`` (e.g. toolbar-injected) -> ``E1`` (``partial``).
- ``secondary_quotation`` -> ``E1`` alone, or one ``E2`` (``corroborated``)
  when >=2 distinct, non-contradicting source groups corroborate.  Origin
  groups always come from ``FixtureBundle.effective_relations()`` plus shared
  ``source_id`` so reposts/mirrors cannot inflate corroboration.
- ``inference`` -> ``E0`` (``unverified``) only when no captured source exists.
- ``unresolved`` -> when no captured source and no inference exist, emits
  ``unresolved`` (with an ``E0`` failure record if an ``unresolved_source``
  fixture exists, otherwise no evidence).  Known contradictions among cited
  source groups also force ``unresolved`` — never a settled conclusion.
- Optional ``ReproductionInput`` mints ``E4`` (``verified``) only with a
  ``sha256:`` artifact digest, >=1 hash-verified in-scope snapshot, and a
  reproduction-method note; ``E4`` never marks a source as the live original.

Purity and failure traceability:
- All dataclasses, validators, ladder transitions, and report builders are
  pure functions: no network, filesystem, randomness, or wall-clock reads.
- Every ladder rung emits structured :class:`RecoveryAttempt` records carrying
  ``retrieval_method``, ``availability``, ``snapshot_id``, ``failure_reason``,
  and :class:`RecoveryFailure` entries.  Provider exceptions are captured as
  ``provider_exception`` failures (never silently passed), while contract or
  hash violations raise :class:`InvestigationRecoveryError` immediately.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from types import MappingProxyType
from typing import Any, ClassVar, Mapping, Protocol, Sequence, runtime_checkable

from trustforge.investigation_contract import (
    EVIDENCE_LEVELS,
    Claim,
    Evidence,
    InvestigationContractError,
    InvestigationReport,
    InvestigationRequest,
    SourceRelation,
    SourceSnapshot,
    canonical_json_bytes,
)
from trustforge.investigation_fixtures import (
    AVAILABILITY_STATES,
    RETRIEVAL_METHODS,
    FixtureBundle,
    InvestigationFixtureError,
    SourceFixture,
    validate_source_url,
)

RECOVERY_SCHEMA = "trustforge.investigation.recovery/v1"

# Fixed I3 recovery ladder.  The six fixture-backed rungs preserve the exact
# relative order of I2 ``RECOVERY_LADDER_ORDER`` with ``inference`` inserted
# before the terminal ``unresolved`` rung.
RECOVERY_RUNGS: tuple[str, ...] = (
    "live",
    "official_mirror",
    "index_cache",
    "archive",
    "secondary_quote",
    "inference",
    "unresolved",
)
RETRIEVAL_RUNGS: tuple[str, ...] = RECOVERY_RUNGS[:5]

RUNG_CATEGORIES: Mapping[str, str] = MappingProxyType(
    {
        "live": "live_original",
        "official_mirror": "official_mirror",
        "index_cache": "index_metadata",
        "archive": "archive_snapshot",
        "secondary_quote": "secondary_quotation",
        "unresolved": "unresolved_source",
    }
)

RUNG_RETRIEVAL_METHODS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "live": ("live_http",),
        "official_mirror": ("official_mirror",),
        "index_cache": ("rss_feed", "search_index"),
        "archive": ("web_archive",),
        "secondary_quote": ("secondary_quote",),
        "inference": ("inference",),
        "unresolved": ("unresolved",),
    }
)

ATTEMPT_OUTCOMES: tuple[str, ...] = ("selected", "partial", "failed", "error", "skipped")
ATTEMPT_AVAILABILITY: tuple[str, ...] = (*AVAILABILITY_STATES, "not_found", "not_attempted")
RECOVERY_FAILURE_REASONS: tuple[str, ...] = (
    "no_candidate", "payload_unverified", "provider_exception",
    "no_inference_available", "no_source_found",
)

REPRODUCTION_RUNG = "reproduction"
_DEFAULT_GENERATED_AT = "1970-01-01T00:00:00Z"
_MAX_TEXT = 4096
_MAX_PAYLOAD_BYTES = 4_194_304
_MAX_COLLECTION_ITEMS = 10_000
_LEVEL_RANK: Mapping[str, int] = MappingProxyType(
    {level: rank for rank, level in enumerate(EVIDENCE_LEVELS)}
)
_RUNG_RANK: Mapping[str, int] = MappingProxyType(
    {rung: rank for rank, rung in enumerate(RECOVERY_RUNGS)}
)
_CATEGORY_RUNG: Mapping[str, str] = MappingProxyType(
    {category: rung for rung, category in RUNG_CATEGORIES.items()}
)
_ALLOWED_METHODS: tuple[str, ...] = (*RETRIEVAL_METHODS, "inference")

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z", re.ASCII)
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}\Z", re.ASCII)
_ISO_UTC = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z", re.ASCII
)


class InvestigationRecoveryError(InvestigationFixtureError):
    """A recovery input, provider result, or ladder invariant is invalid."""


# ---------------------------------------------------------------------------
# Pure validators and deterministic helpers
# ---------------------------------------------------------------------------


def _check_id(name: str, value: Any, *, allow_empty: bool = False) -> str:
    if allow_empty and value == "":
        return ""
    if not isinstance(value, str) or not _ID.match(value):
        raise InvestigationRecoveryError(f"{name} must be a 1-128 char id, got {value!r}")
    return value


def _check_text(name: str, value: Any, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise InvestigationRecoveryError(f"{name} must be a non-empty string")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InvestigationRecoveryError(f"{name} contains unpaired surrogates") from exc
    if len(encoded) > _MAX_TEXT:
        raise InvestigationRecoveryError(f"{name} exceeds {_MAX_TEXT} bytes")
    return value


def _check_choice(name: str, value: Any, allowed: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise InvestigationRecoveryError(f"{name} must be one of {allowed}, got {value!r}")
    return value


def _check_iso(name: str, value: Any) -> str:
    if not isinstance(value, str) or not _ISO_UTC.match(value):
        raise InvestigationRecoveryError(
            f"{name} must be an ISO-8601 UTC string (YYYY-MM-DDTHH:MM:SSZ), got {value!r}"
        )
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise InvestigationRecoveryError(f"{name} is not a valid UTC timestamp") from exc
    return value


def _check_http_status(name: str, value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not (100 <= value <= 599):
        raise InvestigationRecoveryError(f"{name} must be None or an integer in 100..599")
    return value


def _check_urls(name: str, value: Any) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise InvestigationRecoveryError(f"{name} must be a sequence of URLs")
    if len(value) > _MAX_COLLECTION_ITEMS:
        raise InvestigationRecoveryError(f"{name} exceeds {_MAX_COLLECTION_ITEMS} items")
    for url in value:
        validate_source_url(url, field_name=name)
    return tuple(dict.fromkeys(value))


def _strict_fields(cls_name: str, data: Mapping[str, Any], expected: frozenset[str]) -> None:
    if not isinstance(data, Mapping):
        raise InvestigationRecoveryError(f"{cls_name} payload must be a JSON object")
    unknown = set(data) - expected
    if unknown:
        raise InvestigationRecoveryError(f"{cls_name}: unknown fields {sorted(unknown)}")


def _require_object_list(
    cls_name: str, field_name: str, value: Any
) -> list[Mapping[str, Any]]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise InvestigationRecoveryError(f"{cls_name} field {field_name!r} must be a list")
    if len(value) > _MAX_COLLECTION_ITEMS:
        raise InvestigationRecoveryError(f"{field_name} exceeds {_MAX_COLLECTION_ITEMS} items")
    for item in value:
        if not isinstance(item, Mapping):
            raise InvestigationRecoveryError(
                f"{cls_name} field {field_name!r} must be a list of objects"
            )
    return list(value)


def _check_sequence(name: str, value: Any, item_type: type) -> tuple[Any, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise InvestigationRecoveryError(f"{name} must be a sequence of {item_type.__name__}")
    if len(value) > _MAX_COLLECTION_ITEMS:
        raise InvestigationRecoveryError(f"{name} exceeds {_MAX_COLLECTION_ITEMS} items")
    for item in value:
        if not isinstance(item, item_type):
            raise InvestigationRecoveryError(
                f"{name} entries must be {item_type.__name__}, got {type(item).__name__}"
            )
    return tuple(value)


def _safe_detail(value: str, *, max_bytes: int = _MAX_TEXT) -> str:
    """Bound arbitrary exception text to valid UTF-8 within ``max_bytes``."""
    text = str(value).encode("utf-8", errors="replace").decode("utf-8")
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[: max_bytes - 3].decode("utf-8", errors="ignore") + "..."


def _bounded_id(prefix: str, *parts: str) -> str:
    """Deterministic <=128-char contract id from already id-safe parts."""
    raw = "-".join((prefix, *parts))
    if len(raw) <= 128:
        return raw
    digest = hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:16]
    return f"{raw[:111].rstrip('-._')}-{digest}"


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InvestigationRecoveryError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _reject_non_finite(value: str) -> Any:
    raise InvestigationRecoveryError(f"non-finite JSON number is not allowed: {value}")


class _UnionFind:
    """Deterministic union-find with lexicographically smallest root."""

    def __init__(self, nodes: Sequence[str] = ()) -> None:
        self._parent = {node: node for node in nodes}

    def find(self, node: str) -> str:
        root = node
        while self._parent[root] != root:
            root = self._parent[root]
        while self._parent[node] != root:
            self._parent[node], node = root, self._parent[node]
        return root

    def union(self, left: str, right: str) -> None:
        ra, rb = self.find(left), self.find(right)
        if ra == rb:
            return
        if ra < rb:
            self._parent[rb] = ra
        else:
            self._parent[ra] = rb


def _fixture_url_components(
    fixtures: Sequence[SourceFixture],
    relations: Sequence[SourceRelation] = (),
) -> dict[str, frozenset[str]]:
    """Claim-candidate URL components per fixture.

    Unions transitive ``requested_url``/``canonical_url`` links plus explicit
    ``SourceRelation`` endpoints (so ``target_urls`` scoping also includes
    deriving quotations and contradicting outlets linked to the target).
    Origin independence for E2 is computed separately in ``_origin_groups``.
    """
    uf = _UnionFind()
    for fixture in fixtures:
        urls = [fixture.requested_url]
        if fixture.canonical_url:
            urls.append(fixture.canonical_url)
        for url in urls:
            uf._parent.setdefault(url, url)
        for other in urls[1:]:
            uf.union(urls[0], other)
    by_snapshot = {
        f.snapshot.snapshot_id: f.requested_url for f in fixtures if f.snapshot is not None
    }
    for rel in relations:
        left = by_snapshot.get(rel.from_snapshot)
        right = by_snapshot.get(rel.to_snapshot)
        if left is not None and right is not None:
            uf.union(left, right)
    members: dict[str, list[str]] = {}
    for url in uf._parent:
        members.setdefault(uf.find(url), []).append(url)
    frozen = {root: frozenset(urls) for root, urls in members.items()}
    return {
        fixture.fixture_id: frozen[uf.find(fixture.requested_url)] for fixture in fixtures
    }


# ---------------------------------------------------------------------------
# Structured inputs and failure/attempt records
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class InferenceInput:
    """Explicit caller-supplied inference used only when no source is found."""

    rationale: str
    method: str = "inference"

    FIELDS: ClassVar[frozenset[str]] = frozenset({"rationale", "method"})

    def __post_init__(self) -> None:
        _check_text("rationale", self.rationale)
        _check_choice("method", self.method, ("inference",))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "InferenceInput":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        try:
            return cls(rationale=data["rationale"], method=data.get("method", "inference"))
        except KeyError as exc:
            raise InvestigationRecoveryError(f"InferenceInput missing field {exc}") from exc


@dataclass(frozen=True, slots=True)
class ReproductionInput:
    """Independently reproduced artifact digest over verified input snapshots."""

    reproduced_from: str
    snapshot_ids: tuple[str, ...]
    note: str

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"reproduced_from", "snapshot_ids", "note"}
    )

    def __post_init__(self) -> None:
        if not isinstance(self.reproduced_from, str) or not _SHA256.match(
            self.reproduced_from
        ):
            raise InvestigationRecoveryError(
                f"reproduced_from must match sha256:<64 hex>, got {self.reproduced_from!r}"
            )
        if isinstance(self.snapshot_ids, (str, bytes)) or not isinstance(
            self.snapshot_ids, (list, tuple)
        ):
            raise InvestigationRecoveryError("snapshot_ids must be a sequence of id strings")
        if not self.snapshot_ids or len(self.snapshot_ids) > _MAX_COLLECTION_ITEMS:
            raise InvestigationRecoveryError(
                f"snapshot_ids must contain 1..{_MAX_COLLECTION_ITEMS} snapshot ids"
            )
        for sid in self.snapshot_ids:
            _check_id("snapshot_ids entry", sid)
        if len(set(self.snapshot_ids)) != len(self.snapshot_ids):
            raise InvestigationRecoveryError("snapshot_ids contains duplicates")
        object.__setattr__(self, "snapshot_ids", tuple(self.snapshot_ids))
        _check_text("note", self.note)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["snapshot_ids"] = list(self.snapshot_ids)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ReproductionInput":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        try:
            return cls(
                reproduced_from=data["reproduced_from"],
                snapshot_ids=data["snapshot_ids"],
                note=data["note"],
            )
        except KeyError as exc:
            raise InvestigationRecoveryError(f"ReproductionInput missing field {exc}") from exc


@dataclass(frozen=True, slots=True)
class RecoveryFailure:
    """Structured, serializable failure record for one recovery step."""

    rung: str
    retrieval_method: str
    failure_reason: str
    availability: str
    fixture_id: str = ""
    provider: str = ""
    error_type: str = ""
    http_status: int | None = None
    detail: str = ""

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"rung", "retrieval_method", "failure_reason", "availability", "fixture_id",
         "provider", "error_type", "http_status", "detail"}
    )

    def __post_init__(self) -> None:
        _check_choice("rung", self.rung, RECOVERY_RUNGS)
        _check_choice("retrieval_method", self.retrieval_method, _ALLOWED_METHODS)
        _check_text("failure_reason", self.failure_reason)
        _check_choice("availability", self.availability, ATTEMPT_AVAILABILITY)
        _check_id("fixture_id", self.fixture_id, allow_empty=True)
        _check_id("provider", self.provider, allow_empty=True)
        _check_text("error_type", self.error_type, allow_empty=True)
        _check_http_status("http_status", self.http_status)
        _check_text("detail", self.detail, allow_empty=True)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RecoveryFailure":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        try:
            return cls(
                rung=data["rung"],
                retrieval_method=data["retrieval_method"],
                failure_reason=data["failure_reason"],
                availability=data["availability"],
                fixture_id=data.get("fixture_id", ""),
                provider=data.get("provider", ""),
                error_type=data.get("error_type", ""),
                http_status=data.get("http_status"),
                detail=data.get("detail", ""),
            )
        except KeyError as exc:
            raise InvestigationRecoveryError(f"RecoveryFailure missing field {exc}") from exc


@dataclass(frozen=True, slots=True)
class RecoveryAttempt:
    """One concrete ladder attempt (or a skipped/no-candidate rung marker).

    ``failed``/``error`` outcomes always carry ``failure_reason`` and never
    link evidence.  The terminal ``unresolved`` rung may be ``selected`` (an
    ``unresolved_source`` fixture recorded as terminal ``E0`` evidence) while
    still surfacing the underlying source ``failure_reason`` (e.g. HTTP 410).
    """

    rung: str
    retrieval_method: str
    outcome: str
    availability: str
    fixture_id: str = ""
    snapshot_id: str = ""
    evidence_id: str = ""
    evidence_level: str = ""
    http_status: int | None = None
    failure_reason: str = ""
    is_original_source: bool = False
    detail: str = ""
    failures: tuple[RecoveryFailure, ...] = ()

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"rung", "retrieval_method", "outcome", "availability", "fixture_id",
         "snapshot_id", "evidence_id", "evidence_level", "http_status",
         "failure_reason", "is_original_source", "detail", "failures"}
    )

    def __post_init__(self) -> None:
        _check_choice("rung", self.rung, RECOVERY_RUNGS)
        _check_choice("retrieval_method", self.retrieval_method, _ALLOWED_METHODS)
        _check_choice("outcome", self.outcome, ATTEMPT_OUTCOMES)
        _check_choice("availability", self.availability, ATTEMPT_AVAILABILITY)
        _check_id("fixture_id", self.fixture_id, allow_empty=True)
        _check_id("snapshot_id", self.snapshot_id, allow_empty=True)
        _check_id("evidence_id", self.evidence_id, allow_empty=True)
        if self.evidence_level != "":
            _check_choice("evidence_level", self.evidence_level, EVIDENCE_LEVELS)
        _check_http_status("http_status", self.http_status)
        _check_text("failure_reason", self.failure_reason, allow_empty=True)
        if not isinstance(self.is_original_source, bool):
            raise InvestigationRecoveryError("is_original_source must be a bool")
        _check_text("detail", self.detail, allow_empty=True)
        failures = _check_sequence("failures", self.failures, RecoveryFailure)
        object.__setattr__(self, "failures", failures)
        for failure in failures:
            if failure.rung != self.rung:
                raise InvestigationRecoveryError(
                    f"attempt {self.rung} carries failure for rung {failure.rung}"
                )

        if self.outcome == "skipped":
            if self.availability != "not_attempted" or self.evidence_id or self.snapshot_id:
                raise InvestigationRecoveryError(
                    "skipped attempt must be not_attempted without snapshot/evidence"
                )
            if self.failure_reason or self.is_original_source:
                raise InvestigationRecoveryError(
                    "skipped attempt must not declare failure_reason or original source"
                )
        if self.outcome in {"failed", "error"}:
            if not self.failure_reason:
                raise InvestigationRecoveryError(f"{self.outcome} attempt requires failure_reason")
            if self.evidence_id:
                raise InvestigationRecoveryError(f"{self.outcome} attempt must not link evidence")
        if self.outcome in {"selected", "partial"} and not self.fixture_id:
            if not (self.rung == "inference" and self.outcome == "selected"):
                raise InvestigationRecoveryError(f"{self.outcome} attempt requires a fixture_id")
        if self.is_original_source and not (
            self.rung == "live"
            and self.outcome == "selected"
            and self.evidence_level == "E3"
            and self.snapshot_id
        ):
            raise InvestigationRecoveryError(
                "is_original_source=True is reserved for a selected live_original E3 snapshot"
            )
        if self.rung == "index_cache" and self.evidence_level in {"E2", "E3", "E4"}:
            raise InvestigationRecoveryError("index_cache metadata can never exceed E1")
        if self.rung == "inference" and self.evidence_level not in {"", "E0"}:
            raise InvestigationRecoveryError("inference can only produce E0 evidence")

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["failures"] = [f.to_dict() for f in self.failures]
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RecoveryAttempt":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        raw_failures = _require_object_list(cls.__name__, "failures", data.get("failures", ()))
        try:
            return cls(
                rung=data["rung"],
                retrieval_method=data["retrieval_method"],
                outcome=data["outcome"],
                availability=data["availability"],
                fixture_id=data.get("fixture_id", ""),
                snapshot_id=data.get("snapshot_id", ""),
                evidence_id=data.get("evidence_id", ""),
                evidence_level=data.get("evidence_level", ""),
                http_status=data.get("http_status"),
                failure_reason=data.get("failure_reason", ""),
                is_original_source=data.get("is_original_source", False),
                detail=data.get("detail", ""),
                failures=tuple(RecoveryFailure.from_dict(f) for f in raw_failures),
            )
        except KeyError as exc:
            raise InvestigationRecoveryError(f"RecoveryAttempt missing field {exc}") from exc


# ---------------------------------------------------------------------------
# Provider port (IO boundary) and offline fixture adapter
# ---------------------------------------------------------------------------


@runtime_checkable
class RecoveryProvider(Protocol):
    """Boundary port wrapping an existing connector, archive, or fixture set.

    ``rung`` must be one of ``RECOVERY_RUNGS``.  ``retrieve`` returns zero or
    more ``SourceFixture`` objects for that rung's category (payload bytes
    attached for captured snapshots).  Transient exceptions are recorded as
    structured ``provider_exception`` failures; ``InvestigationContractError``
    subclasses always abort recovery.
    """

    rung: str

    def retrieve(
        self, request: InvestigationRequest, claim: Claim
    ) -> Sequence[SourceFixture]:
        """Return candidate fixtures for this rung (empty when none found)."""
        ...


@dataclass(frozen=True, slots=True)
class FixtureRecoveryProvider:
    """Offline :class:`RecoveryProvider` over an existing fixture collection."""

    rung: str
    fixtures: tuple[SourceFixture, ...]
    target_urls: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _check_choice("rung", self.rung, RECOVERY_RUNGS)
        fixtures = _check_sequence("fixtures", self.fixtures, SourceFixture)
        object.__setattr__(self, "fixtures", fixtures)
        category = RUNG_CATEGORIES.get(self.rung)
        for fixture in fixtures:
            if category is not None and fixture.category != category:
                raise InvestigationRecoveryError(
                    f"provider rung {self.rung!r} cannot serve category {fixture.category!r}"
                )
        object.__setattr__(self, "target_urls", _check_urls("target_urls", self.target_urls))

    def retrieve(
        self, request: InvestigationRequest, claim: Claim
    ) -> Sequence[SourceFixture]:
        components = _fixture_url_components(self.fixtures)
        targets = set(self.target_urls)
        selected = [
            f for f in self.fixtures if not targets or (components[f.fixture_id] & targets)
        ]
        return tuple(sorted(selected, key=lambda f: (f.retrieved_at, f.fixture_id)))


# ---------------------------------------------------------------------------
# Per-claim and batch recovery results
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ClaimRecoveryResult:
    """Recovered claim, evidence, snapshots, and full ladder attempt trace."""

    claim: Claim
    evidences: tuple[Evidence, ...]
    snapshots: tuple[SourceSnapshot, ...]
    attempts: tuple[RecoveryAttempt, ...]
    evidence_level: str
    settled_rung: str
    target_urls: tuple[str, ...]
    is_original_source: bool
    request: InvestigationRequest | None = None
    relations: tuple[SourceRelation, ...] = ()
    artifact_digests: tuple[str, ...] = ()
    generated_at: str = _DEFAULT_GENERATED_AT

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"schema", "claim", "evidences", "snapshots", "attempts", "evidence_level",
         "settled_rung", "target_urls", "is_original_source", "request", "relations",
         "artifact_digests", "generated_at"}
    )

    def __post_init__(self) -> None:
        if not isinstance(self.claim, Claim):
            raise InvestigationRecoveryError("claim must be a Claim")
        if self.request is not None and not isinstance(self.request, InvestigationRequest):
            raise InvestigationRecoveryError("request must be an InvestigationRequest or None")
        evidences = _check_sequence("evidences", self.evidences, Evidence)
        snapshots = _check_sequence("snapshots", self.snapshots, SourceSnapshot)
        attempts = _check_sequence("attempts", self.attempts, RecoveryAttempt)
        relations = _check_sequence("relations", self.relations, SourceRelation)
        object.__setattr__(self, "evidences", evidences)
        object.__setattr__(self, "snapshots", snapshots)
        object.__setattr__(self, "attempts", attempts)
        object.__setattr__(self, "relations", relations)

        if self.evidence_level != "":
            _check_choice("evidence_level", self.evidence_level, EVIDENCE_LEVELS)
        _check_choice("settled_rung", self.settled_rung, (*RECOVERY_RUNGS, REPRODUCTION_RUNG))
        object.__setattr__(self, "target_urls", _check_urls("target_urls", self.target_urls))
        if not isinstance(self.is_original_source, bool):
            raise InvestigationRecoveryError("is_original_source must be a bool")
        _check_iso("generated_at", self.generated_at)
        digests = _check_sequence("artifact_digests", self.artifact_digests, str)
        for digest in digests:
            if not _SHA256.match(digest):
                raise InvestigationRecoveryError(f"invalid artifact digest {digest!r}")
        if len(set(digests)) != len(digests):
            raise InvestigationRecoveryError("artifact_digests contains duplicates")
        object.__setattr__(self, "artifact_digests", digests)

        seen_rungs: set[str] = set()
        last_rank = -1
        for attempt in attempts:
            rank = _RUNG_RANK[attempt.rung]
            if rank < last_rank:
                raise InvestigationRecoveryError("attempts must follow RECOVERY_RUNGS order")
            last_rank = rank
            seen_rungs.add(attempt.rung)
        missing = [r for r in RECOVERY_RUNGS if r not in seen_rungs]
        if missing:
            raise InvestigationRecoveryError(f"attempts missing ladder rungs: {missing}")

        if tuple(e.evidence_id for e in evidences) != self.claim.evidence_ids:
            raise InvestigationRecoveryError("claim.evidence_ids must match evidences order")
        for ev in evidences:
            if ev.claim_id != self.claim.claim_id:
                raise InvestigationRecoveryError("evidence belongs to a different claim")
        snapshot_map = {s.snapshot_id: s for s in snapshots}
        if len(snapshot_map) != len(snapshots):
            raise InvestigationRecoveryError("duplicate snapshot_id in result")
        for ev in evidences:
            try:
                ev.validate_against_snapshots(snapshot_map)
            except InvestigationContractError as exc:
                raise InvestigationRecoveryError(str(exc)) from exc

        expected_level = (
            max((e.level for e in evidences), key=lambda lvl: _LEVEL_RANK[lvl])
            if evidences
            else ""
        )
        if self.evidence_level != expected_level:
            raise InvestigationRecoveryError(
                f"evidence_level {self.evidence_level!r} != highest linked {expected_level!r}"
            )
        cited_sids = {sid for e in evidences for sid in e.snapshot_ids}
        expected_original = any(
            a.is_original_source and a.snapshot_id in cited_sids for a in attempts
        )
        if self.is_original_source != expected_original:
            raise InvestigationRecoveryError(
                "is_original_source must reflect a cited live_original E3 snapshot"
            )
        self._enforce_status_gate(snapshot_map)

    def _enforce_status_gate(self, snapshot_map: Mapping[str, SourceSnapshot]) -> None:
        """Re-check I1 claim status thresholds even without a full report."""
        max_level = self.evidence_level
        if self.claim.status == "corroborated" and _LEVEL_RANK.get(max_level, -1) < 2:
            raise InvestigationRecoveryError("corroborated claim requires E2+ evidence")
        if self.claim.status == "verified" and max_level not in {"E3", "E4"}:
            raise InvestigationRecoveryError("verified claim requires E3 or E4 evidence")
        if self.claim.status == "refuted" and max_level in {"", "E0"}:
            raise InvestigationRecoveryError("refuted claim requires E1+ sourced evidence")
        if self.claim.status in {"corroborated", "verified", "refuted"}:
            uf = _UnionFind(tuple(snapshot_map))
            by_source: dict[str, str] = {}
            for snap in snapshot_map.values():
                uf.union(snap.snapshot_id, by_source.setdefault(snap.source_id, snap.snapshot_id))
            for rel in self.relations:
                if (
                    rel.relation in {"same_source_group", "derives_from"}
                    or rel.independence == "same_entity"
                ):
                    uf.union(rel.from_snapshot, rel.to_snapshot)
            forbidden = {
                frozenset((uf.find(r.from_snapshot), uf.find(r.to_snapshot)))
                for r in self.relations
                if r.relation == "contradicts"
            }
            cited_roots = {uf.find(sid) for e in self.evidences for sid in e.snapshot_ids}
            if any(pair <= cited_roots for pair in forbidden):
                raise InvestigationRecoveryError(
                    "settled claim rests on contradictory source groups; mark unresolved"
                )

    @property
    def failures(self) -> tuple[RecoveryFailure, ...]:
        return tuple(f for attempt in self.attempts for f in attempt.failures)

    @property
    def is_settled(self) -> bool:
        return self.claim.status in {"corroborated", "verified", "refuted"}

    def to_report(
        self, *, report_id: str, generated_at: str | None = None
    ) -> InvestigationReport:
        """Assemble a single-claim I1 report over the cited snapshots."""
        if self.request is None:
            raise InvestigationRecoveryError("to_report requires request on ClaimRecoveryResult")
        return _build_report(
            report_id=report_id,
            investigation_id=self.claim.investigation_id,
            request=self.request,
            claims=(self.claim,),
            evidences=self.evidences,
            snapshots=self.snapshots,
            relations=self.relations,
            artifact_digests=self.artifact_digests,
            generated_at=generated_at or self.generated_at,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": RECOVERY_SCHEMA,
            "claim": self.claim.to_dict(),
            "evidences": [e.to_dict() for e in self.evidences],
            "snapshots": [s.to_dict() for s in self.snapshots],
            "attempts": [a.to_dict() for a in self.attempts],
            "evidence_level": self.evidence_level,
            "settled_rung": self.settled_rung,
            "target_urls": list(self.target_urls),
            "is_original_source": self.is_original_source,
            "request": self.request.to_dict() if self.request is not None else None,
            "relations": [r.to_dict() for r in self.relations],
            "artifact_digests": list(self.artifact_digests),
            "generated_at": self.generated_at,
        }

    def to_canonical_bytes(self) -> bytes:
        try:
            return canonical_json_bytes(self.to_dict())
        except (InvestigationContractError, UnicodeEncodeError) as exc:
            raise InvestigationRecoveryError(f"result is not canonically serializable: {exc}") from exc

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ClaimRecoveryResult":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        if data.get("schema") != RECOVERY_SCHEMA:
            raise InvestigationRecoveryError(f"schema must be {RECOVERY_SCHEMA!r}")
        raw_request = data.get("request")
        if raw_request is not None and not isinstance(raw_request, Mapping):
            raise InvestigationRecoveryError("request must be a JSON object or null")

        def _items(field_name: str, parser: Any, *, default: Any = None) -> tuple[Any, ...]:
            raw = data.get(field_name, default) if default is not None else data[field_name]
            return tuple(parser(x) for x in _require_object_list(cls.__name__, field_name, raw))

        try:
            return cls(
                claim=Claim.from_dict(data["claim"]),
                evidences=_items("evidences", Evidence.from_dict),
                snapshots=_items("snapshots", SourceSnapshot.from_dict),
                attempts=_items("attempts", RecoveryAttempt.from_dict),
                evidence_level=data["evidence_level"],
                settled_rung=data["settled_rung"],
                target_urls=data.get("target_urls", ()),
                is_original_source=data["is_original_source"],
                request=InvestigationRequest.from_dict(raw_request) if raw_request else None,
                relations=_items("relations", SourceRelation.from_dict, default=()),
                artifact_digests=data.get("artifact_digests", ()),
                generated_at=data.get("generated_at", _DEFAULT_GENERATED_AT),
            )
        except KeyError as exc:
            raise InvestigationRecoveryError(f"ClaimRecoveryResult missing field {exc}") from exc
        except InvestigationRecoveryError:
            raise
        except (InvestigationContractError, UnicodeEncodeError) as exc:
            raise InvestigationRecoveryError(f"invalid nested recovery field: {exc}") from exc

    @classmethod
    def from_canonical_bytes(cls, payload: bytes) -> "ClaimRecoveryResult":
        if not isinstance(payload, bytes) or len(payload) > _MAX_PAYLOAD_BYTES:
            raise InvestigationRecoveryError("recovery result payload exceeds size limit")
        try:
            data = json.loads(
                payload.decode("utf-8"),
                object_pairs_hook=_reject_duplicate_keys,
                parse_constant=_reject_non_finite,
            )
        except InvestigationRecoveryError:
            raise
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise InvestigationRecoveryError(f"recovery result is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise InvestigationRecoveryError("recovery result payload must be a JSON object")
        return cls.from_dict(data)


@dataclass(frozen=True, slots=True)
class RecoveryBatchResult:
    """Multi-claim recovery output ready for I5 report assembly."""

    request: InvestigationRequest
    results: tuple[ClaimRecoveryResult, ...]
    snapshots: tuple[SourceSnapshot, ...]
    relations: tuple[SourceRelation, ...]

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"schema", "request", "results", "snapshots", "relations"}
    )

    def __post_init__(self) -> None:
        if not isinstance(self.request, InvestigationRequest):
            raise InvestigationRecoveryError("request must be an InvestigationRequest")
        results = _check_sequence("results", self.results, ClaimRecoveryResult)
        snapshots = _check_sequence("snapshots", self.snapshots, SourceSnapshot)
        relations = _check_sequence("relations", self.relations, SourceRelation)
        object.__setattr__(self, "results", results)
        object.__setattr__(self, "snapshots", snapshots)
        object.__setattr__(self, "relations", relations)
        claim_ids = [r.claim.claim_id for r in results]
        if len(set(claim_ids)) != len(claim_ids):
            raise InvestigationRecoveryError("duplicate claim_id in batch results")
        ev_ids = [e.evidence_id for r in results for e in r.evidences]
        if len(set(ev_ids)) != len(ev_ids):
            raise InvestigationRecoveryError("duplicate evidence_id across batch results")

    @property
    def claims(self) -> tuple[Claim, ...]:
        return tuple(r.claim for r in self.results)

    @property
    def evidences(self) -> tuple[Evidence, ...]:
        return tuple(e for r in self.results for e in r.evidences)

    @property
    def artifact_digests(self) -> tuple[str, ...]:
        seen: set[str] = set()
        ordered: list[str] = []
        for result in self.results:
            for digest in result.artifact_digests:
                if digest not in seen:
                    seen.add(digest)
                    ordered.append(digest)
        return tuple(ordered)

    @property
    def failures(self) -> tuple[RecoveryFailure, ...]:
        return tuple(f for r in self.results for f in r.failures)

    def to_report(self, *, report_id: str, generated_at: str) -> InvestigationReport:
        investigation_id = (
            self.results[0].claim.investigation_id
            if self.results
            else self.request.request_id
        )
        return _build_report(
            report_id=report_id,
            investigation_id=investigation_id,
            request=self.request,
            claims=self.claims,
            evidences=self.evidences,
            snapshots=self.snapshots,
            relations=self.relations,
            artifact_digests=self.artifact_digests,
            generated_at=generated_at,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": RECOVERY_SCHEMA,
            "request": self.request.to_dict(),
            "results": [r.to_dict() for r in self.results],
            "snapshots": [s.to_dict() for s in self.snapshots],
            "relations": [r.to_dict() for r in self.relations],
        }

    def to_canonical_bytes(self) -> bytes:
        try:
            return canonical_json_bytes(self.to_dict())
        except (InvestigationContractError, UnicodeEncodeError) as exc:
            raise InvestigationRecoveryError(f"batch is not canonically serializable: {exc}") from exc

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RecoveryBatchResult":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        if data.get("schema") != RECOVERY_SCHEMA:
            raise InvestigationRecoveryError(f"schema must be {RECOVERY_SCHEMA!r}")
        try:
            return cls(
                request=InvestigationRequest.from_dict(data["request"]),
                results=tuple(
                    ClaimRecoveryResult.from_dict(r)
                    for r in _require_object_list(cls.__name__, "results", data["results"])
                ),
                snapshots=tuple(
                    SourceSnapshot.from_dict(s)
                    for s in _require_object_list(cls.__name__, "snapshots", data["snapshots"])
                ),
                relations=tuple(
                    SourceRelation.from_dict(r)
                    for r in _require_object_list(
                        cls.__name__, "relations", data.get("relations", ())
                    )
                ),
            )
        except KeyError as exc:
            raise InvestigationRecoveryError(f"RecoveryBatchResult missing field {exc}") from exc
        except InvestigationRecoveryError:
            raise
        except (InvestigationContractError, UnicodeEncodeError) as exc:
            raise InvestigationRecoveryError(f"invalid nested batch field: {exc}") from exc


def _build_report(
    *,
    report_id: str,
    investigation_id: str,
    request: InvestigationRequest,
    claims: Sequence[Claim],
    evidences: Sequence[Evidence],
    snapshots: Sequence[SourceSnapshot],
    relations: Sequence[SourceRelation],
    artifact_digests: Sequence[str],
    generated_at: str,
) -> InvestigationReport:
    try:
        return InvestigationReport(
            report_id=report_id,
            investigation_id=investigation_id,
            request=request,
            claims=tuple(claims),
            evidences=tuple(evidences),
            snapshots=tuple(snapshots),
            relations=tuple(relations),
            artifact_digests=tuple(artifact_digests),
            generated_at=generated_at,
        )
    except InvestigationRecoveryError:
        raise
    except (InvestigationContractError, UnicodeEncodeError) as exc:
        raise InvestigationRecoveryError(f"cannot assemble valid I1 report: {exc}") from exc


# ---------------------------------------------------------------------------
# Pure recovery ladder orchestration
# ---------------------------------------------------------------------------


def _scope_bundle(
    scope_id: str,
    bundle: FixtureBundle | None,
    fixtures: Sequence[SourceFixture],
    relations: Sequence[SourceRelation],
) -> FixtureBundle:
    fixture_items = _check_sequence("fixtures", fixtures, SourceFixture)
    relation_items = _check_sequence("relations", relations, SourceRelation)
    if bundle is not None:
        if not isinstance(bundle, FixtureBundle):
            raise InvestigationRecoveryError("bundle must be a FixtureBundle or None")
        if fixture_items or relation_items:
            raise InvestigationRecoveryError("pass either bundle or fixtures/relations, not both")
        return bundle
    created_at = max((f.retrieved_at for f in fixture_items), default=_DEFAULT_GENERATED_AT)
    try:
        return FixtureBundle(
            bundle_id=_bounded_id("bundle-recovery", scope_id),
            description="Ad-hoc recovery candidate fixtures",
            created_at=created_at,
            fixtures=fixture_items,
            relations=relation_items,
        )
    except InvestigationFixtureError as exc:
        raise InvestigationRecoveryError(f"invalid recovery fixture set: {exc}") from exc


def _origin_groups(
    bundle: FixtureBundle, effective_relations: Sequence[SourceRelation]
) -> tuple[dict[str, str], set[frozenset[str]]]:
    """Snapshot origin groups + contradicting group pairs (I1 semantics)."""
    snapshots = [f.snapshot for f in bundle.fixtures if f.snapshot is not None]
    uf = _UnionFind([s.snapshot_id for s in snapshots])
    by_source: dict[str, str] = {}
    for snap in snapshots:
        uf.union(snap.snapshot_id, by_source.setdefault(snap.source_id, snap.snapshot_id))
    for rel in effective_relations:
        if (
            rel.relation in {"same_source_group", "derives_from"}
            or rel.independence == "same_entity"
        ):
            uf.union(rel.from_snapshot, rel.to_snapshot)
    group_of = {s.snapshot_id: uf.find(s.snapshot_id) for s in snapshots}
    forbidden = {
        frozenset((group_of[r.from_snapshot], group_of[r.to_snapshot]))
        for r in effective_relations
        if r.relation == "contradicts"
    }
    return group_of, forbidden


def _earliest_snapshot(fixtures: Sequence[SourceFixture]) -> str:
    best = min(
        (f.retrieved_at, f.snapshot.snapshot_id) for f in fixtures if f.snapshot is not None
    )
    return best[1]


def recover_claim(
    claim: Claim,
    *,
    request: InvestigationRequest | None = None,
    bundle: FixtureBundle | None = None,
    fixtures: Sequence[SourceFixture] = (),
    relations: Sequence[SourceRelation] = (),
    target_urls: Sequence[str] = (),
    inference: InferenceInput | None = None,
    reproductions: Sequence[ReproductionInput] = (),
    generated_at: str | None = None,
) -> ClaimRecoveryResult:
    """Pure: run the fixed recovery ladder for one claim over verified fixtures.

    No IO, clock, or network access.  Returns a :class:`ClaimRecoveryResult`
    whose claim status and evidence always satisfy the I1 verification gate.
    """
    if not isinstance(claim, Claim):
        raise InvestigationRecoveryError("claim must be a Claim")
    if request is not None and not isinstance(request, InvestigationRequest):
        raise InvestigationRecoveryError("request must be an InvestigationRequest or None")
    if claim.evidence_ids:
        raise InvestigationRecoveryError(
            f"claim {claim.claim_id} already links evidence_ids; recovery expects an unlinked claim"
        )
    if inference is not None and not isinstance(inference, InferenceInput):
        raise InvestigationRecoveryError("inference must be an InferenceInput or None")
    repro_items = _check_sequence("reproductions", reproductions, ReproductionInput)
    explicit_targets = _check_urls("target_urls", target_urls)

    active_bundle = _scope_bundle(claim.claim_id, bundle, fixtures, relations)
    effective_relations = active_bundle.effective_relations()
    snapshot_map = active_bundle.snapshot_map
    group_of, forbidden_pairs = _origin_groups(active_bundle, effective_relations)

    components = _fixture_url_components(active_bundle.fixtures, active_bundle.relations)
    target_set = set(explicit_targets)
    if explicit_targets:
        scoped = tuple(f for f in active_bundle.fixtures if components[f.fixture_id] & target_set)
        resolved_targets = explicit_targets
    else:
        scoped = active_bundle.fixtures
        resolved_targets = _infer_targets(scoped)

    scoped_snapshots = {f.snapshot.snapshot_id: f for f in scoped if f.snapshot is not None}
    captured_urls: set[str] = set()
    for f in scoped:
        if f.snapshot is not None:
            captured_urls.update(components[f.fixture_id])

    attempts: list[RecoveryAttempt] = []
    evidences: list[Evidence] = []
    artifact_digests: list[str] = []
    selected_sids: set[str] = set()
    primary_rung: str | None = None
    fallback_rung: str | None = None
    has_captured_evidence = False
    inference_used = False

    def _selected_groups() -> set[str]:
        return {group_of[sid] for sid in selected_sids}

    def _groups_conflict(left: str, right: str) -> bool:
        return left != right and frozenset((left, right)) in forbidden_pairs

    def _rung_has_contradiction(rung: str) -> bool:
        chosen_groups = _selected_groups()
        if not chosen_groups:
            return False
        category = RUNG_CATEGORIES[rung]
        for f in scoped:
            if f.category == category and f.snapshot is not None:
                cand_group = group_of[f.snapshot.snapshot_id]
                if any(_groups_conflict(cand_group, g) for g in chosen_groups):
                    return True
        return False

    def _add_evidence(ev: Evidence, *, sids: Sequence[str] = (), captured: bool = True) -> None:
        nonlocal has_captured_evidence
        evidences.append(ev)
        selected_sids.update(sids)
        if captured:
            has_captured_evidence = True

    def _fixture_evidence(f: SourceFixture, rung: str, note: str) -> Evidence:
        eid = _bounded_id("ev", claim.claim_id, rung, f.fixture_id)
        try:
            return f.to_evidence(evidence_id=eid, claim_id=claim.claim_id, note=note)
        except InvestigationFixtureError as exc:
            raise InvestigationRecoveryError(
                f"fixture {f.fixture_id} cannot mint {rung} evidence: {exc}"
            ) from exc

    def _attempt(
        f: SourceFixture, rung: str, outcome: str, *, evidence_id: str = "",
        evidence_level: str = "", failure_reason: str = "", is_original_source: bool = False,
        detail: str = "", failures: tuple[RecoveryFailure, ...] = (),
    ) -> None:
        attempts.append(
            RecoveryAttempt(
                rung=rung, retrieval_method=f.retrieval_method, outcome=outcome,
                availability=f.availability, fixture_id=f.fixture_id,
                snapshot_id=f.snapshot.snapshot_id if f.snapshot is not None else "",
                evidence_id=evidence_id, evidence_level=evidence_level,
                http_status=f.http_status, failure_reason=failure_reason,
                is_original_source=is_original_source,
                detail=_safe_detail(detail) if detail else "", failures=failures,
            )
        )

    def _fail(
        rung: str, *, availability: str, reason: str, fixture_id: str = "",
        snapshot_id: str = "", http_status: int | None = None, detail: str = "",
        retrieval_method: str | None = None,
    ) -> None:
        method = retrieval_method or RUNG_RETRIEVAL_METHODS[rung][0]
        failure = RecoveryFailure(
            rung=rung, retrieval_method=method, failure_reason=reason,
            availability=availability, fixture_id=fixture_id,
            http_status=http_status, detail=_safe_detail(detail),
        )
        attempts.append(
            RecoveryAttempt(
                rung=rung, retrieval_method=method, outcome="failed",
                availability=availability, fixture_id=fixture_id, snapshot_id=snapshot_id,
                http_status=http_status, failure_reason=reason,
                detail=_safe_detail(detail), failures=(failure,),
            )
        )

    def _skip(rung: str, detail: str) -> None:
        attempts.append(
            RecoveryAttempt(
                rung=rung, retrieval_method=RUNG_RETRIEVAL_METHODS[rung][0],
                outcome="skipped", availability="not_attempted", detail=detail,
            )
        )

    def _candidates(rung: str) -> list[SourceFixture]:
        category = RUNG_CATEGORIES[rung]
        return sorted(
            (f for f in scoped if f.category == category),
            key=lambda f: (f.retrieved_at, f.fixture_id),
        )

    def _check_unverified(rung: str, cands: Sequence[SourceFixture]) -> list[SourceFixture]:
        verified: list[SourceFixture] = []
        for f in cands:
            if f.has_verified_payload:
                verified.append(f)
            else:
                assert f.snapshot is not None
                _fail(
                    rung,
                    availability=f.availability,
                    reason="payload_unverified",
                    fixture_id=f.fixture_id,
                    snapshot_id=f.snapshot.snapshot_id,
                    http_status=f.http_status,
                    detail=(
                        f"fixture {f.fixture_id} payload is not loaded/hash-verified; "
                        "load via load_fixture_bundle or with_payload before recovery"
                    ),
                    retrieval_method=f.retrieval_method,
                )
        return verified

    # -- Rung 1: live -------------------------------------------------------
    live_cands = _candidates("live")
    if live_cands:
        verified_live = _check_unverified("live", live_cands)
        for f in verified_live:
            assert f.snapshot is not None
            ev = _fixture_evidence(f, "live", f"live original captured at {f.retrieved_at}")
            _add_evidence(ev, sids=(f.snapshot.snapshot_id,))
            _attempt(
                f,
                "live",
                "selected",
                evidence_id=ev.evidence_id,
                evidence_level="E3",
                is_original_source=True,
                detail="live original source recovered",
            )
        if verified_live:
            primary_rung = "live"
    else:
        if explicit_targets:
            anchor_urls = set(explicit_targets)
        elif captured_urls:
            anchor_urls = captured_urls
        else:
            anchor_urls = {f.requested_url for f in scoped if f.category == "unresolved_source"}
        anchors = [
            f
            for f in _candidates("unresolved")
            if f.requested_url in anchor_urls
            or (f.canonical_url and f.canonical_url in anchor_urls)
        ]
        if anchors:
            for anchor in anchors:
                _fail(
                    "live",
                    availability=anchor.availability,
                    reason=anchor.failure_reason,
                    fixture_id=anchor.fixture_id,
                    http_status=anchor.http_status,
                    detail=(
                        f"original source unavailable ({anchor.availability}): "
                        f"{anchor.failure_reason}"
                    ),
                    retrieval_method="live_http",
                )
        else:
            _fail("live", availability="not_found", reason="no_candidate")

    # -- Rungs 2-4: official_mirror -> index_cache -> archive ---------------
    for rung in ("official_mirror", "index_cache", "archive"):
        if primary_rung is not None and not _rung_has_contradiction(rung):
            _skip(rung, f"settled_by:{primary_rung}")
            continue
        cands = _candidates(rung)
        if not cands:
            _fail(rung, availability="not_found", reason="no_candidate")
            continue
        for f in _check_unverified(rung, cands):
            assert f.snapshot is not None
            sid = f.snapshot.snapshot_id
            if rung == "index_cache":
                ev = _fixture_evidence(
                    f, rung, f"index metadata only ({f.retrieval_method}); not original content"
                )
                _add_evidence(ev, sids=(sid,))
                fallback_rung = fallback_rung or rung
                _attempt(
                    f,
                    rung,
                    "partial",
                    evidence_id=ev.evidence_id,
                    evidence_level="E1",
                    detail="metadata/snippet only; continuing ladder for full source",
                )
            elif f.evidence_level == "E3":
                ev = _fixture_evidence(
                    f,
                    rung,
                    f"authoritative {f.category} copy of {f.canonical_url}; not live original",
                )
                _add_evidence(ev, sids=(sid,))
                fallback_rung = fallback_rung or rung
                primary_rung = primary_rung or rung
                _attempt(
                    f,
                    rung,
                    "selected",
                    evidence_id=ev.evidence_id,
                    evidence_level="E3",
                    detail=f"authoritative {f.category} recovered (not original source)",
                )
            else:
                ev = _fixture_evidence(
                    f, rung, "secondary/modified archive capture; cannot verify as primary"
                )
                _add_evidence(ev, sids=(sid,))
                fallback_rung = fallback_rung or rung
                _attempt(
                    f,
                    rung,
                    "partial",
                    evidence_id=ev.evidence_id,
                    evidence_level="E1",
                    detail="secondary archive capture (E1); continuing ladder",
                )

    # -- Rung 5: secondary_quote --------------------------------------------
    rung = "secondary_quote"
    if primary_rung is not None and not _rung_has_contradiction(rung):
        _skip(rung, f"settled_by:{primary_rung}")
    else:
        cands = _candidates(rung)
        if not cands:
            _fail(rung, availability="not_found", reason="no_candidate")
        else:
            verified = _check_unverified(rung, cands)
            if verified:
                by_group: dict[str, list[SourceFixture]] = {}
                for f in verified:
                    assert f.snapshot is not None
                    by_group.setdefault(group_of[f.snapshot.snapshot_id], []).append(f)
                ordered_groups = sorted(
                    by_group, key=lambda g: (_earliest_snapshot(by_group[g]), g)
                )
                accepted: list[str] = []
                blocked: dict[str, tuple[str, ...]] = {}
                chosen_groups = _selected_groups()
                for group in ordered_groups:
                    blockers = tuple(
                        other
                        for other in (*sorted(chosen_groups), *accepted)
                        if _groups_conflict(group, other)
                    )
                    if blockers:
                        blocked[group] = blockers
                    else:
                        accepted.append(group)

                if len(accepted) >= 2:
                    rep_sids = tuple(_earliest_snapshot(by_group[g]) for g in accepted)
                    e2_id = _bounded_id("ev", claim.claim_id, rung, "e2")
                    try:
                        e2 = Evidence(
                            evidence_id=e2_id,
                            claim_id=claim.claim_id,
                            level="E2",
                            snapshot_ids=rep_sids,
                            independence="independent",
                            note=(
                                f"{len(rep_sids)} independent secondary source groups "
                                "corroborate the claim"
                            ),
                        )
                    except InvestigationContractError as exc:
                        raise InvestigationRecoveryError(f"cannot build E2: {exc}") from exc
                    _add_evidence(e2)
                    primary_rung = primary_rung or rung
                    for f in verified:
                        assert f.snapshot is not None
                        sid = f.snapshot.snapshot_id
                        selected_sids.add(sid)
                        group = group_of[sid]
                        if group in accepted:
                            _attempt(
                                f,
                                rung,
                                "selected",
                                evidence_id=e2_id,
                                evidence_level="E2",
                                detail="independent secondary corroboration (not original)",
                            )
                        else:
                            ev1 = _fixture_evidence(
                                f, rung, "secondary quotation contradicting corroborated group"
                            )
                            _add_evidence(ev1, sids=(sid,))
                            _attempt(
                                f,
                                rung,
                                "partial",
                                evidence_id=ev1.evidence_id,
                                evidence_level="E1",
                                detail=(
                                    "contradicts corroborated source group(s): "
                                    + ",".join(blocked[group])
                                ),
                            )
                else:
                    for f in verified:
                        assert f.snapshot is not None
                        sid = f.snapshot.snapshot_id
                        ev1 = _fixture_evidence(
                            f, rung, "single secondary quotation; not independently checked"
                        )
                        _add_evidence(ev1, sids=(sid,))
                        fallback_rung = fallback_rung or rung
                        group = group_of[sid]
                        detail = "single secondary quotation (E1); not original source"
                        if group in blocked:
                            detail = (
                                "contradicts recovered source group(s): "
                                + ",".join(blocked[group])
                            )
                        _attempt(
                            f,
                            rung,
                            "partial",
                            evidence_id=ev1.evidence_id,
                            evidence_level="E1",
                            detail=detail,
                        )

    # -- Optional E4 reproduction over verified in-scope snapshots ----------
    for rep in sorted(repro_items, key=lambda r: (r.reproduced_from, r.snapshot_ids)):
        for sid in rep.snapshot_ids:
            source_fixture = scoped_snapshots.get(sid)
            if source_fixture is None or not source_fixture.has_verified_payload:
                raise InvestigationRecoveryError(
                    f"reproduction references unknown, out-of-scope, or unverified snapshot {sid!r}"
                )
        eid = _bounded_id("ev", claim.claim_id, REPRODUCTION_RUNG, rep.reproduced_from[7:23])
        try:
            ev4 = Evidence(
                evidence_id=eid,
                claim_id=claim.claim_id,
                level="E4",
                snapshot_ids=rep.snapshot_ids,
                reproduced_from=rep.reproduced_from,
                note=rep.note,
            )
        except InvestigationContractError as exc:
            raise InvestigationRecoveryError(f"cannot build E4 evidence: {exc}") from exc
        _add_evidence(ev4, sids=rep.snapshot_ids)
        if rep.reproduced_from not in artifact_digests:
            artifact_digests.append(rep.reproduced_from)

    # -- Rung 6: inference ---------------------------------------------------
    rung = "inference"
    if has_captured_evidence:
        _skip(rung, "captured_source_recovered")
    elif inference is not None:
        e0_id = _bounded_id("ev", claim.claim_id, rung)
        try:
            e0 = Evidence(
                evidence_id=e0_id,
                claim_id=claim.claim_id,
                level="E0",
                snapshot_ids=(),
                note=f"inference ({inference.method}): {inference.rationale}",
            )
        except InvestigationContractError as exc:
            raise InvestigationRecoveryError(f"cannot build inference E0: {exc}") from exc
        evidences.append(e0)
        inference_used = True
        fallback_rung = fallback_rung or rung
        attempts.append(
            RecoveryAttempt(
                rung=rung,
                retrieval_method="inference",
                outcome="selected",
                availability="not_found",
                evidence_id=e0_id,
                evidence_level="E0",
                detail=_safe_detail(inference.rationale),
            )
        )
    else:
        _fail(rung, availability="not_found", reason="no_inference_available")

    # -- Rung 7: unresolved --------------------------------------------------
    rung = "unresolved"
    if has_captured_evidence or inference_used:
        current_max = max((e.level for e in evidences), key=lambda lvl: _LEVEL_RANK[lvl])
        _skip(rung, f"evidence_recovered:{current_max}")
    else:
        unres = _candidates(rung)
        if unres:
            for f in unres:
                ev0 = _fixture_evidence(
                    f, rung, f"terminal {f.availability} record: {f.failure_reason}"
                )
                evidences.append(ev0)
                fallback_rung = fallback_rung or rung
                failure = RecoveryFailure(
                    rung=rung,
                    retrieval_method="unresolved",
                    failure_reason=f.failure_reason,
                    availability=f.availability,
                    fixture_id=f.fixture_id,
                    http_status=f.http_status,
                    detail=f"source unrecovered ({f.availability}): {f.failure_reason}",
                )
                _attempt(
                    f,
                    rung,
                    "selected",
                    evidence_id=ev0.evidence_id,
                    evidence_level="E0",
                    failure_reason=f.failure_reason,
                    detail=f"no captured source; recorded {f.failure_reason}",
                    failures=(failure,),
                )
        else:
            _fail(rung, availability="not_found", reason="no_source_found")

    # -- Final disposition + I1 gate ----------------------------------------
    cited_set = {sid for e in evidences for sid in e.snapshot_ids}
    cited_groups = {group_of[sid] for sid in cited_set}
    conflicting_relations = tuple(
        r
        for r in effective_relations
        if r.relation == "contradicts"
        and {group_of[r.from_snapshot], group_of[r.to_snapshot]} <= cited_groups
    )
    contested = bool(conflicting_relations) or any(
        pair <= cited_groups for pair in forbidden_pairs
    )
    has_e2 = any(e.level == "E2" for e in evidences)
    has_e3 = any(e.level == "E3" for e in evidences)
    has_e4 = any(e.level == "E4" for e in evidences)
    has_e1 = any(e.level == "E1" for e in evidences)

    if contested:
        status = "unresolved"
        settled_rung = "unresolved"
    elif has_e3 or has_e2:
        status = "verified" if has_e3 else "corroborated"
        assert primary_rung is not None
        settled_rung = primary_rung
    elif has_e4:
        status = "verified"
        settled_rung = REPRODUCTION_RUNG
    elif has_e1 or inference_used:
        status = "unverified"
        settled_rung = fallback_rung or "unresolved"
    else:
        status = "unresolved"
        settled_rung = "unresolved"

    recovered_claim = Claim(
        claim_id=claim.claim_id,
        investigation_id=claim.investigation_id,
        text=claim.text,
        status=status,
        evidence_ids=tuple(e.evidence_id for e in evidences),
    )
    cited_snapshots = tuple(
        f.snapshot
        for f in sorted(
            (f for f in scoped if f.snapshot is not None and f.snapshot.snapshot_id in cited_set),
            key=lambda f: (_RUNG_RANK[_CATEGORY_RUNG[f.category]], f.retrieved_at, f.fixture_id),
        )
        if f.snapshot is not None
    )
    cited_relations = tuple(
        r
        for r in effective_relations
        if r.from_snapshot in cited_set and r.to_snapshot in cited_set
    )
    is_original = any(a.is_original_source and a.snapshot_id in cited_set for a in attempts)
    evidence_level = (
        max((e.level for e in evidences), key=lambda lvl: _LEVEL_RANK[lvl])
        if evidences
        else ""
    )
    if generated_at is not None:
        resolved_generated_at = _check_iso("generated_at", generated_at)
    elif request is not None:
        resolved_generated_at = request.created_at
    else:
        resolved_generated_at = max(
            (s.captured_at for s in cited_snapshots), default=_DEFAULT_GENERATED_AT
        )

    result = ClaimRecoveryResult(
        claim=recovered_claim,
        evidences=tuple(evidences),
        snapshots=cited_snapshots,
        attempts=tuple(attempts),
        evidence_level=evidence_level,
        settled_rung=settled_rung,
        target_urls=resolved_targets,
        is_original_source=is_original,
        request=request,
        relations=cited_relations,
        artifact_digests=tuple(artifact_digests),
        generated_at=resolved_generated_at,
    )
    if request is not None:
        result.to_report(report_id=_bounded_id("report", claim.claim_id, "recovery"))
    return result


def _infer_targets(scoped: Sequence[SourceFixture]) -> tuple[str, ...]:
    captured = [f for f in scoped if f.snapshot is not None]
    pool = captured or list(scoped)
    ordered = sorted(
        pool,
        key=lambda f: (_RUNG_RANK[_CATEGORY_RUNG[f.category]], f.retrieved_at, f.fixture_id),
    )
    urls: list[str] = []
    for f in ordered:
        url = (
            f.requested_url
            if f.category in {"live_original", "unresolved_source"}
            else f.canonical_url
        )
        if url and url not in urls:
            urls.append(url)
    return tuple(urls)


# ---------------------------------------------------------------------------
# Multi-claim pure orchestration and provider boundary
# ---------------------------------------------------------------------------


def recover_request(
    request: InvestigationRequest,
    claims: Sequence[Claim],
    *,
    bundle: FixtureBundle | None = None,
    fixtures: Sequence[SourceFixture] = (),
    relations: Sequence[SourceRelation] = (),
    target_urls_by_claim: Mapping[str, Sequence[str]] | None = None,
    inferences: Mapping[str, InferenceInput] | None = None,
    reproductions: Sequence[ReproductionInput] = (),
    generated_at: str | None = None,
) -> RecoveryBatchResult:
    """Pure: recover every claim in ``claims`` and bundle verified timelines."""
    if not isinstance(request, InvestigationRequest):
        raise InvestigationRecoveryError("request must be an InvestigationRequest")
    claim_items = _check_sequence("claims", claims, Claim)
    if target_urls_by_claim is not None and not isinstance(target_urls_by_claim, Mapping):
        raise InvestigationRecoveryError("target_urls_by_claim must be a mapping or None")
    if inferences is not None and not isinstance(inferences, Mapping):
        raise InvestigationRecoveryError("inferences must be a mapping or None")

    active_bundle = _scope_bundle(request.request_id, bundle, fixtures, relations)
    results: list[ClaimRecoveryResult] = []
    seen_claims: set[str] = set()
    if len({c.investigation_id for c in claim_items}) > 1:
        raise InvestigationRecoveryError("all claims in one batch must share investigation_id")

    for claim in claim_items:
        if claim.claim_id in seen_claims:
            raise InvestigationRecoveryError(f"duplicate claim_id {claim.claim_id!r}")
        seen_claims.add(claim.claim_id)
        results.append(
            recover_claim(
                claim,
                request=request,
                bundle=active_bundle,
                target_urls=(target_urls_by_claim or {}).get(claim.claim_id, ()),
                inference=(inferences or {}).get(claim.claim_id),
                reproductions=reproductions,
                generated_at=generated_at,
            )
        )

    verified_fixtures = [
        f for f in active_bundle.recovery_candidates()
        if f.snapshot is not None and f.has_verified_payload
    ]
    included_sids = {f.snapshot.snapshot_id for f in verified_fixtures if f.snapshot}
    relations_out = tuple(
        r for r in active_bundle.effective_relations()
        if r.from_snapshot in included_sids and r.to_snapshot in included_sids
    )
    return RecoveryBatchResult(
        request=request,
        results=tuple(results),
        snapshots=tuple(f.snapshot for f in verified_fixtures if f.snapshot is not None),
        relations=relations_out,
    )


def recover_with_providers(
    request: InvestigationRequest,
    claim: Claim,
    *,
    providers: Sequence[RecoveryProvider] = (),
    bundle: FixtureBundle | None = None,
    fixtures: Sequence[SourceFixture] = (),
    relations: Sequence[SourceRelation] = (),
    target_urls: Sequence[str] = (),
    inference: InferenceInput | None = None,
    reproductions: Sequence[ReproductionInput] = (),
    generated_at: str | None = None,
) -> ClaimRecoveryResult:
    """Boundary orchestrator: query injected providers in ladder order, then run pure core.

    Provider calls stop falling back once a primary/corroborated rung settles
    the claim (unless a known contradiction requires evaluating a lower rung).
    Transient provider exceptions are recorded as ``provider_exception``
    attempts; ``InvestigationContractError`` subclasses abort immediately.
    Providers must return ``list``/``tuple`` sequences in deterministic order;
    a ``fixture_id`` already present in ``bundle``/``fixtures`` must match
    identically or recovery aborts with a conflict error.
    """
    if not isinstance(request, InvestigationRequest):
        raise InvestigationRecoveryError("request must be an InvestigationRequest")
    if not isinstance(claim, Claim):
        raise InvestigationRecoveryError("claim must be a Claim")
    if isinstance(providers, (str, bytes)) or not isinstance(providers, (list, tuple)):
        raise InvestigationRecoveryError("providers must be a sequence of RecoveryProvider")
    by_rung: dict[str, list[RecoveryProvider]] = {rung: [] for rung in RECOVERY_RUNGS}
    for provider in providers:
        if not isinstance(provider, RecoveryProvider):
            raise InvestigationRecoveryError(
                f"invalid RecoveryProvider {provider!r}: requires valid 'rung' and 'retrieve'"
            )
        by_rung[provider.rung].append(provider)

    active_bundle = _scope_bundle(claim.claim_id, bundle, fixtures, relations)
    collected: list[SourceFixture] = list(active_bundle.fixtures)
    declared_relations = active_bundle.relations
    provider_failures: dict[str, list[RecoveryAttempt]] = {}

    for rung in (*RETRIEVAL_RUNGS, "unresolved"):
        run_providers = by_rung[rung]
        if not run_providers:
            continue
        if rung != "unresolved":
            try:
                partial = recover_claim(
                    claim,
                    request=request,
                    fixtures=tuple(collected),
                    relations=declared_relations,
                    target_urls=target_urls,
                    reproductions=reproductions,
                    generated_at=generated_at,
                )
            except InvestigationRecoveryError as exc:
                # A mirror/primary-archive provider may respond before the
                # live_original / unresolved_source canonical anchor has been
                # collected.  Defer I2 bundle-level anchor validation to the
                # final recover_claim call (which always validates strictly).
                if not str(exc).startswith("invalid recovery fixture set:"):
                    raise
            else:
                if (
                    partial.is_settled
                    and partial.settled_rung in RETRIEVAL_RUNGS
                    and _RUNG_RANK[partial.settled_rung] < _RUNG_RANK[rung]
                ):
                    continue
        for provider in run_providers:
            provider_name = _provider_name(provider)
            try:
                returned = provider.retrieve(request, claim)
            except InvestigationContractError as exc:
                raise InvestigationRecoveryError(
                    f"provider {provider_name} for rung {rung} violated contract: {exc}"
                ) from exc
            except Exception as exc:  # noqa: BLE001 - boundary records transient provider errors
                reason_detail = _safe_detail(f"{type(exc).__name__}: {exc}")
                failure = RecoveryFailure(
                    rung=rung,
                    retrieval_method=RUNG_RETRIEVAL_METHODS[rung][0],
                    failure_reason="provider_exception",
                    availability="not_found",
                    provider=provider_name,
                    error_type=type(exc).__name__,
                    detail=reason_detail,
                )
                provider_failures.setdefault(rung, []).append(
                    RecoveryAttempt(
                        rung=rung,
                        retrieval_method=RUNG_RETRIEVAL_METHODS[rung][0],
                        outcome="error",
                        availability="not_found",
                        failure_reason="provider_exception",
                        detail=reason_detail,
                        failures=(failure,),
                    )
                )
                continue
            if isinstance(returned, (str, bytes)) or not isinstance(returned, (list, tuple)):
                raise InvestigationRecoveryError(
                    f"provider {provider_name} for rung {rung} must return a sequence of SourceFixture"
                )
            for item in returned:
                if not isinstance(item, SourceFixture):
                    raise InvestigationRecoveryError(
                        f"provider {provider_name} returned non-SourceFixture {type(item).__name__}"
                    )
                expected_category = RUNG_CATEGORIES.get(rung)
                if expected_category is not None and item.category != expected_category:
                    raise InvestigationRecoveryError(
                        f"provider {provider_name} for rung {rung} returned category {item.category!r}"
                    )
                existing = next((f for f in collected if f.fixture_id == item.fixture_id), None)
                if existing is not None:
                    if existing != item:
                        raise InvestigationRecoveryError(
                            f"provider {provider_name} returned conflicting fixture_id {item.fixture_id!r}"
                        )
                    continue
                collected.append(item)

    result = recover_claim(
        claim,
        request=request,
        fixtures=tuple(collected),
        relations=declared_relations,
        target_urls=target_urls,
        inference=inference,
        reproductions=reproductions,
        generated_at=generated_at,
    )
    if not provider_failures:
        return result

    merged: list[RecoveryAttempt] = []
    for rung in RECOVERY_RUNGS:
        rung_attempts = [a for a in result.attempts if a.rung == rung]
        errors = provider_failures.get(rung, [])
        if errors and all(
            a.outcome == "failed" and a.failure_reason == "no_candidate" for a in rung_attempts
        ):
            merged.extend(errors)
        else:
            merged.extend(rung_attempts)
            merged.extend(errors)
    return replace(result, attempts=tuple(merged))


def _provider_name(provider: Any) -> str:
    raw = getattr(provider, "name", None) or type(provider).__name__
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(raw)).strip("-._")
    if not cleaned or not cleaned[0].isascii() or not cleaned[0].isalnum():
        cleaned = f"provider-{cleaned}"
    return cleaned[:128]


__all__ = [
    "ATTEMPT_AVAILABILITY",
    "ATTEMPT_OUTCOMES",
    "ClaimRecoveryResult",
    "FixtureRecoveryProvider",
    "InferenceInput",
    "InvestigationRecoveryError",
    "RECOVERY_FAILURE_REASONS",
    "RECOVERY_RUNGS",
    "RECOVERY_SCHEMA",
    "REPRODUCTION_RUNG",
    "RETRIEVAL_RUNGS",
    "RUNG_CATEGORIES",
    "RUNG_RETRIEVAL_METHODS",
    "RecoveryAttempt",
    "RecoveryBatchResult",
    "RecoveryFailure",
    "RecoveryProvider",
    "ReproductionInput",
    "recover_claim",
    "recover_request",
    "recover_with_providers",
]
