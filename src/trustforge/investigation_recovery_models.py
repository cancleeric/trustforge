"""Investigation Mode I3 recovery DTOs, invariants, and canonical codec (#1460).

Pure data shapes and validation boundary for :mod:`trustforge.investigation_recovery`.
No IO, network, randomness, or wall-clock reads.  Canonical JSON encoding and
decoding share the same ``MAX_RECOVERY_PAYLOAD_BYTES`` (4 MiB) fail-closed
limit so every successfully serialized result is guaranteed to deserialize.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, Callable, ClassVar, Mapping, Sequence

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
    InvestigationFixtureError,
    SourceFixture,
    validate_source_url,
)

RECOVERY_SCHEMA = "trustforge.investigation.recovery/v1"
RECOVERY_RUNGS: tuple[str, ...] = (
    "live", "official_mirror", "index_cache", "archive",
    "secondary_quote", "inference", "unresolved",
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
DEFAULT_GENERATED_AT = "1970-01-01T00:00:00Z"
MAX_RECOVERY_PAYLOAD_BYTES = 4_194_304
MAX_COLLECTION_ITEMS = 10_000
MAX_TEXT_BYTES = 4096

LEVEL_RANK: Mapping[str, int] = MappingProxyType(
    {level: rank for rank, level in enumerate(EVIDENCE_LEVELS)}
)
RUNG_RANK: Mapping[str, int] = MappingProxyType(
    {rung: rank for rank, rung in enumerate(RECOVERY_RUNGS)}
)
CATEGORY_RUNG: Mapping[str, str] = MappingProxyType(
    {category: rung for rung, category in RUNG_CATEGORIES.items()}
)
_RUNG_LEVELS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "live": ("", "E3"),
        "official_mirror": ("", "E3"),
        "index_cache": ("", "E1"),
        "archive": ("", "E1", "E3"),
        "secondary_quote": ("", "E1", "E2"),
        "inference": ("", "E0"),
        "unresolved": ("", "E0"),
    }
)
_RUNG_CAPTURED_AVAILABILITY: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "live": ("available",), "official_mirror": ("available",),
    "index_cache": ("metadata_only",), "archive": ("available",),
    "secondary_quote": ("available",), "inference": ("not_found",),
    "unresolved": ("deleted", "unresolved"),
})
_SETTLED_OUTCOMES: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "live": ("selected",), "official_mirror": ("selected",),
    "index_cache": ("partial",), "archive": ("selected", "partial"),
    "secondary_quote": ("selected", "partial"), "inference": ("selected",),
})
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z", re.ASCII)
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}\Z", re.ASCII)
_ISO_UTC = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z", re.ASCII
)


class InvestigationRecoveryError(InvestigationFixtureError):
    """A recovery input, provider result, or ladder invariant is invalid."""


# ---------------------------------------------------------------------------
# Validators, canonical codec, and union-find
# ---------------------------------------------------------------------------


def check_id(name: str, value: Any, *, allow_empty: bool = False) -> str:
    if allow_empty and value == "":
        return ""
    if not isinstance(value, str) or not _ID.match(value):
        raise InvestigationRecoveryError(f"{name} must be a 1-128 char id, got {value!r}")
    return value


def check_text(name: str, value: Any, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise InvestigationRecoveryError(f"{name} must be a non-empty string")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InvestigationRecoveryError(f"{name} contains unpaired surrogates") from exc
    if len(encoded) > MAX_TEXT_BYTES:
        raise InvestigationRecoveryError(f"{name} exceeds {MAX_TEXT_BYTES} bytes")
    return value


def check_choice(name: str, value: Any, allowed: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise InvestigationRecoveryError(f"{name} must be one of {allowed}, got {value!r}")
    return value


def check_iso(name: str, value: Any) -> str:
    if not isinstance(value, str) or not _ISO_UTC.match(value):
        raise InvestigationRecoveryError(
            f"{name} must be an ISO-8601 UTC string (YYYY-MM-DDTHH:MM:SSZ), got {value!r}"
        )
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise InvestigationRecoveryError(f"{name} is not a valid UTC timestamp") from exc
    return value


def check_http_status(name: str, value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not (100 <= value <= 599):
        raise InvestigationRecoveryError(f"{name} must be None or an integer in 100..599")
    return value


def check_urls(name: str, value: Any) -> tuple[str, ...]:
    items = check_sequence(name, value, str)
    for url in items:
        validate_source_url(url, field_name=name)
    return tuple(dict.fromkeys(items))


def strict_fields(cls_name: str, data: Mapping[str, Any], expected: frozenset[str]) -> None:
    if not isinstance(data, Mapping):
        raise InvestigationRecoveryError(f"{cls_name} payload must be a JSON object")
    unknown = set(data) - expected
    if unknown:
        raise InvestigationRecoveryError(f"{cls_name}: unknown fields {sorted(unknown)}")


def check_sequence(name: str, value: Any, item_type: type) -> tuple[Any, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise InvestigationRecoveryError(f"{name} must be a sequence of {item_type.__name__}")
    if len(value) > MAX_COLLECTION_ITEMS:
        raise InvestigationRecoveryError(f"{name} exceeds {MAX_COLLECTION_ITEMS} items")
    for item in value:
        if not isinstance(item, item_type):
            raise InvestigationRecoveryError(
                f"{name} entries must be {item_type.__name__}, got {type(item).__name__}"
            )
    return tuple(value)


def require_object_list(cls_name: str, field_name: str, value: Any) -> list[Mapping[str, Any]]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise InvestigationRecoveryError(f"{cls_name} field {field_name!r} must be a list")
    if len(value) > MAX_COLLECTION_ITEMS:
        raise InvestigationRecoveryError(f"{field_name} exceeds {MAX_COLLECTION_ITEMS} items")
    if any(not isinstance(item, Mapping) for item in value):
        raise InvestigationRecoveryError(f"{cls_name} field {field_name!r} must be a list of objects")
    return list(value)


def parse_object_list(data: Mapping[str, Any], field: str, parser: Callable[[Any], Any]) -> tuple[Any, ...]:
    return tuple(parser(x) for x in require_object_list("payload", field, data[field]))


def safe_detail(value: str, *, max_bytes: int = MAX_TEXT_BYTES) -> str:
    """Bound arbitrary exception text to valid UTF-8 within ``max_bytes``."""
    text = str(value).encode("utf-8", errors="replace").decode("utf-8")
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[: max_bytes - 3].decode("utf-8", errors="ignore") + "..."


def bounded_id(prefix: str, *parts: str) -> str:
    """Deterministic <=128-char contract id from already id-safe parts."""
    raw = "-".join((prefix, *parts))
    if len(raw) <= 128 and _ID.match(raw):
        return raw
    digest = hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:16]
    head = re.sub(r"[^A-Za-z0-9._-]+", "-", raw[:100]).strip("-._") or prefix
    if not head[0].isascii() or not head[0].isalnum():
        head = f"{prefix}-{head}"
    return f"{head[:107].rstrip('-._')}-{digest}"


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InvestigationRecoveryError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _reject_non_finite(value: str) -> Any:
    raise InvestigationRecoveryError(f"non-finite JSON number is not allowed: {value}")


def encode_canonical(value: Mapping[str, Any], *, label: str) -> bytes:
    """Canonical JSON bounded to ``MAX_RECOVERY_PAYLOAD_BYTES`` (fail-closed)."""
    try:
        encoded = canonical_json_bytes(value)
    except (InvestigationContractError, UnicodeEncodeError) as exc:
        raise InvestigationRecoveryError(f"{label} is not canonically serializable: {exc}") from exc
    if len(encoded) > MAX_RECOVERY_PAYLOAD_BYTES:
        raise InvestigationRecoveryError(
            f"{label} exceeds {MAX_RECOVERY_PAYLOAD_BYTES}-byte round-trip limit"
        )
    return encoded


def decode_canonical(payload: bytes, *, label: str) -> Mapping[str, Any]:
    if not isinstance(payload, bytes) or len(payload) > MAX_RECOVERY_PAYLOAD_BYTES:
        raise InvestigationRecoveryError(f"{label} payload exceeds size limit")
    try:
        data = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite,
        )
    except InvestigationRecoveryError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise InvestigationRecoveryError(f"{label} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise InvestigationRecoveryError(f"{label} payload must be a JSON object")
    return data


class UnionFind:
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
        if ra != rb:
            if ra < rb:
                self._parent[rb] = ra
            else:
                self._parent[ra] = rb


def fixture_url_components(fixtures: Sequence[SourceFixture]) -> dict[str, frozenset[str]]:
    """Transitive ``requested_url``/``canonical_url`` components per fixture.

    Only URL identity links fixtures into a target URL scope.  ``corroborates``
    and ``contradicts`` relations never merge URL scopes, so investigating URL A
    cannot pull an independent original at URL B into A's provenance.
    """
    uf = UnionFind()
    for fixture in fixtures:
        urls = [fixture.requested_url]
        if fixture.canonical_url:
            urls.append(fixture.canonical_url)
        for url in urls:
            uf._parent.setdefault(url, url)
        for other in urls[1:]:
            uf.union(urls[0], other)
    members: dict[str, list[str]] = {}
    for url in uf._parent:
        members.setdefault(uf.find(url), []).append(url)
    frozen = {root: frozenset(urls) for root, urls in members.items()}
    return {
        fixture.fixture_id: frozen[uf.find(fixture.requested_url)] for fixture in fixtures
    }


def origin_groups(
    snapshots: Sequence[SourceSnapshot], relations: Sequence[SourceRelation]
) -> tuple[dict[str, str], set[frozenset[str]]]:
    """Snapshot origin groups + contradicting group pairs (I1 semantics)."""
    uf = UnionFind([s.snapshot_id for s in snapshots])
    by_source: dict[str, str] = {}
    for snap in snapshots:
        uf.union(snap.snapshot_id, by_source.setdefault(snap.source_id, snap.snapshot_id))
    for rel in relations:
        if rel.relation in {"same_source_group", "derives_from"} or rel.independence == "same_entity":
            uf.union(rel.from_snapshot, rel.to_snapshot)
    group_of = {s.snapshot_id: uf.find(s.snapshot_id) for s in snapshots}
    forbidden = {
        frozenset((group_of[r.from_snapshot], group_of[r.to_snapshot]))
        for r in relations if r.relation == "contradicts"
    }
    return group_of, forbidden


def build_recovery_report(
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
            report_id=report_id, investigation_id=investigation_id, request=request,
            claims=tuple(claims), evidences=tuple(evidences), snapshots=tuple(snapshots),
            relations=tuple(relations), artifact_digests=tuple(artifact_digests),
            generated_at=generated_at,
        )
    except (InvestigationContractError, UnicodeEncodeError) as exc:
        raise InvestigationRecoveryError(f"cannot assemble valid I1 report: {exc}") from exc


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
        check_text("rationale", self.rationale)
        check_choice("method", self.method, ("inference",))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "InferenceInput":
        strict_fields(cls.__name__, data, cls.FIELDS)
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

    FIELDS: ClassVar[frozenset[str]] = frozenset({"reproduced_from", "snapshot_ids", "note"})

    def __post_init__(self) -> None:
        if not isinstance(self.reproduced_from, str) or not _SHA256.match(self.reproduced_from):
            raise InvestigationRecoveryError(
                f"reproduced_from must match sha256:<64 hex>, got {self.reproduced_from!r}"
            )
        sids = check_sequence("snapshot_ids", self.snapshot_ids, str)
        if not sids:
            raise InvestigationRecoveryError("snapshot_ids must not be empty")
        for sid in sids:
            check_id("snapshot_ids entry", sid)
        if len(set(sids)) != len(sids):
            raise InvestigationRecoveryError("snapshot_ids contains duplicates")
        object.__setattr__(self, "snapshot_ids", sids)
        check_text("note", self.note)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["snapshot_ids"] = list(self.snapshot_ids)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ReproductionInput":
        strict_fields(cls.__name__, data, cls.FIELDS)
        try:
            return cls(
                reproduced_from=data["reproduced_from"],
                snapshot_ids=data["snapshot_ids"],
                note=data["note"],
            )
        except KeyError as exc:
            raise InvestigationRecoveryError(f"ReproductionInput missing field {exc}") from exc


@dataclass(frozen=True, slots=True)
class ProviderRetrieval:
    """Optional provider return envelope bundling fixtures with new relations.

    Relations may reference snapshots returned by other providers.  When
    ``scoped_to_fixtures=False`` (default), unknown endpoints fail closed in
    the final pass.  When ``True`` (target-scoped union semantics), relations
    with endpoints absent from the final collected snapshot set are pruned
    after all providers have been queried.
    """

    fixtures: tuple[SourceFixture, ...] = ()
    relations: tuple[SourceRelation, ...] = ()
    scoped_to_fixtures: bool = False

    def __post_init__(self) -> None:
        fixtures = check_sequence("fixtures", self.fixtures, SourceFixture)
        relations = check_sequence("relations", self.relations, SourceRelation)
        object.__setattr__(self, "fixtures", fixtures)
        object.__setattr__(self, "relations", relations)
        if not isinstance(self.scoped_to_fixtures, bool):
            raise InvestigationRecoveryError("scoped_to_fixtures must be a bool")
        rel_ids = [r.relation_id for r in relations]
        if len(set(rel_ids)) != len(rel_ids):
            raise InvestigationRecoveryError("duplicate relation_id in provider retrieval")
        if any(r.from_snapshot == r.to_snapshot for r in relations):
            raise InvestigationRecoveryError("provider relation must not be a self-loop")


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
        check_choice("rung", self.rung, RECOVERY_RUNGS)
        check_choice("retrieval_method", self.retrieval_method, RUNG_RETRIEVAL_METHODS.get(self.rung, ()))
        check_text("failure_reason", self.failure_reason)
        check_choice("availability", self.availability, ATTEMPT_AVAILABILITY)
        check_id("fixture_id", self.fixture_id, allow_empty=True)
        check_id("provider", self.provider, allow_empty=True)
        check_text("error_type", self.error_type, allow_empty=True)
        check_http_status("http_status", self.http_status)
        check_text("detail", self.detail, allow_empty=True)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RecoveryFailure":
        strict_fields(cls.__name__, data, cls.FIELDS)
        try:
            return cls(
                rung=data["rung"], retrieval_method=data["retrieval_method"],
                failure_reason=data["failure_reason"], availability=data["availability"],
                fixture_id=data.get("fixture_id", ""), provider=data.get("provider", ""),
                error_type=data.get("error_type", ""), http_status=data.get("http_status"),
                detail=data.get("detail", ""),
            )
        except KeyError as exc:
            raise InvestigationRecoveryError(f"RecoveryFailure missing field {exc}") from exc


@dataclass(frozen=True, slots=True)
class RecoveryAttempt:
    """One concrete ladder attempt (or a skipped/no-candidate rung marker).

    ``failed``/``error`` outcomes always carry ``failure_reason`` and never
    link evidence.  ``skipped`` carries no evidence; it may reference a
    deduplicated same-origin ``snapshot_id`` with ``deduplicated_same_origin:``.
    The terminal ``unresolved`` rung may be ``selected`` while surfacing the
    underlying source ``failure_reason`` (e.g. HTTP 410).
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
        check_choice("rung", self.rung, RECOVERY_RUNGS)
        check_choice("retrieval_method", self.retrieval_method, RUNG_RETRIEVAL_METHODS[self.rung])
        check_choice("outcome", self.outcome, ATTEMPT_OUTCOMES)
        check_choice("availability", self.availability, ATTEMPT_AVAILABILITY)
        check_id("fixture_id", self.fixture_id, allow_empty=True)
        check_id("snapshot_id", self.snapshot_id, allow_empty=True)
        check_id("evidence_id", self.evidence_id, allow_empty=True)
        if self.evidence_level not in _RUNG_LEVELS[self.rung]:
            hint = {
                "index_cache": "; index_cache metadata can never exceed E1",
                "inference": "; inference can only produce E0",
            }.get(self.rung, "")
            raise InvestigationRecoveryError(
                f"rung {self.rung} allows evidence levels {_RUNG_LEVELS[self.rung]}, "
                f"got {self.evidence_level!r}{hint}"
            )
        check_http_status("http_status", self.http_status)
        check_text("failure_reason", self.failure_reason, allow_empty=True)
        if not isinstance(self.is_original_source, bool):
            raise InvestigationRecoveryError("is_original_source must be a bool")
        check_text("detail", self.detail, allow_empty=True)
        failures = check_sequence("failures", self.failures, RecoveryFailure)
        object.__setattr__(self, "failures", failures)
        for failure in failures:
            if failure.rung != self.rung:
                raise InvestigationRecoveryError(
                    f"attempt {self.rung} carries failure for rung {failure.rung}"
                )

        if self.outcome == "skipped":
            if self.evidence_id or self.evidence_level or self.failure_reason or self.is_original_source:
                raise InvestigationRecoveryError("skipped attempt must not link evidence or failure")
            if not self.snapshot_id and self.availability != "not_attempted":
                raise InvestigationRecoveryError("skipped attempt without snapshot must be not_attempted")
        if self.outcome in {"failed", "error"}:
            if not self.failure_reason:
                raise InvestigationRecoveryError(f"{self.outcome} attempt requires failure_reason")
            if self.evidence_id:
                raise InvestigationRecoveryError(f"{self.outcome} attempt must not link evidence")
        if self.outcome in {"selected", "partial"}:
            if not self.evidence_id or not self.evidence_level:
                raise InvestigationRecoveryError(f"{self.outcome} attempt requires linked evidence")
            if not self.fixture_id and not (self.rung == "inference" and self.outcome == "selected"):
                raise InvestigationRecoveryError(f"{self.outcome} attempt requires a fixture_id")
            allowed_avail = _RUNG_CAPTURED_AVAILABILITY[self.rung]
            if self.availability not in allowed_avail:
                raise InvestigationRecoveryError(
                    f"{self.rung} {self.outcome} attempt requires availability in "
                    f"{allowed_avail}, got {self.availability!r}"
                )
            if self.rung not in {"inference", "unresolved"} and not self.snapshot_id:
                raise InvestigationRecoveryError(f"{self.rung} {self.outcome} attempt requires a snapshot_id")
        if self.is_original_source and not (
            self.rung == "live" and self.retrieval_method == "live_http"
            and self.outcome == "selected" and self.evidence_level == "E3" and self.snapshot_id
        ):
            raise InvestigationRecoveryError(
                "is_original_source=True is reserved for a selected live_original E3 snapshot via live_http"
            )

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["failures"] = [f.to_dict() for f in self.failures]
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RecoveryAttempt":
        strict_fields(cls.__name__, data, cls.FIELDS)
        raw_failures = require_object_list(cls.__name__, "failures", data.get("failures", ()))
        try:
            return cls(
                rung=data["rung"], retrieval_method=data["retrieval_method"],
                outcome=data["outcome"], availability=data["availability"],
                fixture_id=data.get("fixture_id", ""), snapshot_id=data.get("snapshot_id", ""),
                evidence_id=data.get("evidence_id", ""), evidence_level=data.get("evidence_level", ""),
                http_status=data.get("http_status"), failure_reason=data.get("failure_reason", ""),
                is_original_source=data.get("is_original_source", False),
                detail=data.get("detail", ""),
                failures=tuple(RecoveryFailure.from_dict(f) for f in raw_failures),
            )
        except KeyError as exc:
            raise InvestigationRecoveryError(f"RecoveryAttempt missing field {exc}") from exc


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
    generated_at: str = DEFAULT_GENERATED_AT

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
        evidences = check_sequence("evidences", self.evidences, Evidence)
        snapshots = check_sequence("snapshots", self.snapshots, SourceSnapshot)
        attempts = check_sequence("attempts", self.attempts, RecoveryAttempt)
        relations = check_sequence("relations", self.relations, SourceRelation)
        object.__setattr__(self, "evidences", evidences)
        object.__setattr__(self, "snapshots", snapshots)
        object.__setattr__(self, "attempts", attempts)
        object.__setattr__(self, "relations", relations)

        check_choice("evidence_level", self.evidence_level, ("", *EVIDENCE_LEVELS))
        check_choice("settled_rung", self.settled_rung, (*RECOVERY_RUNGS, REPRODUCTION_RUNG))
        object.__setattr__(self, "target_urls", check_urls("target_urls", self.target_urls))
        if not isinstance(self.is_original_source, bool):
            raise InvestigationRecoveryError("is_original_source must be a bool")
        check_iso("generated_at", self.generated_at)
        digests = check_sequence("artifact_digests", self.artifact_digests, str)
        for digest in digests:
            if not _SHA256.match(digest):
                raise InvestigationRecoveryError(f"invalid artifact digest {digest!r}")
        if len(set(digests)) != len(digests):
            raise InvestigationRecoveryError("artifact_digests contains duplicates")
        object.__setattr__(self, "artifact_digests", digests)

        seen_rungs: set[str] = set()
        last_rank = -1
        for attempt in attempts:
            rank = RUNG_RANK[attempt.rung]
            if rank < last_rank:
                raise InvestigationRecoveryError("attempts must follow RECOVERY_RUNGS order")
            last_rank = rank
            seen_rungs.add(attempt.rung)
        missing = [r for r in RECOVERY_RUNGS if r not in seen_rungs]
        if missing:
            raise InvestigationRecoveryError(f"attempts missing ladder rungs: {missing}")

        ev_map = {e.evidence_id: e for e in evidences}
        if len(ev_map) != len(evidences):
            raise InvestigationRecoveryError("duplicate evidence_id in result")
        if tuple(e.evidence_id for e in evidences) != self.claim.evidence_ids:
            raise InvestigationRecoveryError("claim.evidence_ids must match evidences order")
        snapshot_map = {s.snapshot_id: s for s in snapshots}
        if len(snapshot_map) != len(snapshots):
            raise InvestigationRecoveryError("duplicate snapshot_id in result")
        rel_map = {r.relation_id: r for r in relations}
        if len(rel_map) != len(relations):
            raise InvestigationRecoveryError("duplicate relation_id in result")
        for rel in relations:
            if rel.from_snapshot not in snapshot_map or rel.to_snapshot not in snapshot_map:
                raise InvestigationRecoveryError(f"relation {rel.relation_id} references unknown snapshot")
        for ev in evidences:
            if ev.claim_id != self.claim.claim_id:
                raise InvestigationRecoveryError("evidence belongs to a different claim")
            try:
                ev.validate_against_snapshots(snapshot_map)
            except InvestigationContractError as exc:
                raise InvestigationRecoveryError(str(exc)) from exc
            if ev.level == "E4" and ev.reproduced_from not in digests:
                raise InvestigationRecoveryError(
                    f"E4 evidence {ev.evidence_id} digest not in artifact_digests"
                )

        linked_attempt_evs: set[str] = set()
        backed_snapshots: set[tuple[str, str]] = set()
        claimed_sids: dict[str, str] = {}
        non_live_sids = {
            a.snapshot_id
            for a in attempts
            if a.rung in {"official_mirror", "index_cache", "archive", "secondary_quote"}
            and a.snapshot_id
        }
        for attempt in attempts:
            if attempt.outcome != "skipped" and attempt.snapshot_id:
                prior = claimed_sids.get(attempt.snapshot_id)
                if prior is not None and prior != attempt.rung:
                    raise InvestigationRecoveryError(
                        f"snapshot {attempt.snapshot_id!r} claimed by multiple rungs ({prior}, {attempt.rung})"
                    )
                claimed_sids[attempt.snapshot_id] = attempt.rung
            if attempt.is_original_source and attempt.snapshot_id in non_live_sids:
                raise InvestigationRecoveryError(
                    "live original snapshot must not appear in any mirror/archive/index/quote attempt"
                )
            if not attempt.evidence_id:
                continue
            linked = ev_map.get(attempt.evidence_id)
            if linked is None:
                raise InvestigationRecoveryError(
                    f"attempt references unknown evidence_id {attempt.evidence_id!r}"
                )
            if attempt.evidence_level != linked.level:
                raise InvestigationRecoveryError("attempt evidence_level does not match linked evidence")
            if attempt.snapshot_id:
                if attempt.snapshot_id not in linked.snapshot_ids:
                    raise InvestigationRecoveryError("attempt snapshot_id not cited by linked evidence")
                backed_snapshots.add((attempt.evidence_id, attempt.snapshot_id))
            if attempt.is_original_source and linked.snapshot_ids != (attempt.snapshot_id,):
                raise InvestigationRecoveryError(
                    "live original attempt must link its standalone E3 snapshot"
                )
            linked_attempt_evs.add(attempt.evidence_id)
        for ev in evidences:
            if ev.level != "E4" and ev.evidence_id not in linked_attempt_evs:
                raise InvestigationRecoveryError(f"evidence {ev.evidence_id} has no backing attempt")
            if ev.level in {"E1", "E2", "E3"}:
                missing_sids = [
                    sid for sid in ev.snapshot_ids if (ev.evidence_id, sid) not in backed_snapshots
                ]
                if missing_sids:
                    raise InvestigationRecoveryError(
                        f"evidence {ev.evidence_id} snapshots lack backing attempts: {missing_sids}"
                    )
        self._validate_settled_rung(attempts, evidences)

        group_of, forbidden = origin_groups(snapshots, relations)
        for ev in evidences:
            if ev.level == "E2":
                roots = [group_of[sid] for sid in ev.snapshot_ids]
                if len(set(roots)) != len(roots):
                    raise InvestigationRecoveryError(f"E2 evidence {ev.evidence_id} spans same origin group")
                if any(pair <= set(roots) for pair in forbidden):
                    raise InvestigationRecoveryError(f"E2 evidence {ev.evidence_id} spans contradicting groups")

        expected_level = (
            max((e.level for e in evidences), key=lambda lvl: LEVEL_RANK[lvl]) if evidences else ""
        )
        if self.evidence_level != expected_level:
            raise InvestigationRecoveryError(
                f"evidence_level {self.evidence_level!r} != highest linked {expected_level!r}"
            )
        cited_sids = {sid for e in evidences for sid in e.snapshot_ids}
        expected_original = any(a.is_original_source and a.snapshot_id in cited_sids for a in attempts)
        if self.is_original_source != expected_original:
            raise InvestigationRecoveryError(
                "is_original_source must reflect a cited live_original E3 snapshot"
            )
        self._enforce_status_gate(snapshot_map, group_of, forbidden)

    def _validate_settled_rung(
        self, attempts: tuple[RecoveryAttempt, ...], evidences: tuple[Evidence, ...]
    ) -> None:
        """Mirror the recover_claim disposition table on deserialized results."""
        rung = self.settled_rung
        if rung == REPRODUCTION_RUNG:
            if not any(e.level == "E4" for e in evidences):
                raise InvestigationRecoveryError("settled_rung=reproduction requires E4 evidence")
            return
        if rung == "unresolved":
            if self.claim.status != "unresolved" or not any(
                a.rung == "unresolved" and a.outcome in {"selected", "failed", "skipped"}
                for a in attempts
            ):
                raise InvestigationRecoveryError("settled_rung=unresolved requires unresolved claim/attempt")
            return
        expected = _SETTLED_OUTCOMES[rung]
        if not any(a.rung == rung and a.outcome in expected for a in attempts):
            raise InvestigationRecoveryError(
                f"settled_rung={rung} requires a matching {expected} attempt"
            )

    def _enforce_status_gate(
        self,
        snapshot_map: Mapping[str, SourceSnapshot],
        group_of: Mapping[str, str],
        forbidden: set[frozenset[str]],
    ) -> None:
        """Re-check I1 claim status thresholds even without a full report."""
        max_level = self.evidence_level
        if self.claim.status == "corroborated" and LEVEL_RANK.get(max_level, -1) < 2:
            raise InvestigationRecoveryError("corroborated claim requires E2+ evidence")
        if self.claim.status == "verified" and max_level not in {"E3", "E4"}:
            raise InvestigationRecoveryError("verified claim requires E3 or E4 evidence")
        if self.claim.status == "refuted" and max_level in {"", "E0"}:
            raise InvestigationRecoveryError("refuted claim requires E1+ sourced evidence")
        if self.claim.status in {"corroborated", "verified", "refuted"}:
            cited_roots = {group_of[sid] for e in self.evidences for sid in e.snapshot_ids}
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

    def to_report(self, *, report_id: str, generated_at: str | None = None) -> InvestigationReport:
        """Assemble a single-claim I1 report over the cited snapshots."""
        if self.request is None:
            raise InvestigationRecoveryError("to_report requires request on ClaimRecoveryResult")
        return build_recovery_report(
            report_id=report_id, investigation_id=self.claim.investigation_id,
            request=self.request, claims=(self.claim,), evidences=self.evidences,
            snapshots=self.snapshots, relations=self.relations,
            artifact_digests=self.artifact_digests, generated_at=generated_at or self.generated_at,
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
        return encode_canonical(self.to_dict(), label="recovery result")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ClaimRecoveryResult":
        strict_fields(cls.__name__, data, cls.FIELDS)
        if data.get("schema") != RECOVERY_SCHEMA:
            raise InvestigationRecoveryError(f"schema must be {RECOVERY_SCHEMA!r}")
        raw_request = data.get("request")
        if raw_request is not None and not isinstance(raw_request, Mapping):
            raise InvestigationRecoveryError("request must be a JSON object or null")
        try:
            return cls(
                claim=Claim.from_dict(data["claim"]),
                evidences=parse_object_list(data, "evidences", Evidence.from_dict),
                snapshots=parse_object_list(data, "snapshots", SourceSnapshot.from_dict),
                attempts=parse_object_list(data, "attempts", RecoveryAttempt.from_dict),
                evidence_level=data["evidence_level"],
                settled_rung=data["settled_rung"],
                target_urls=data.get("target_urls", ()),
                is_original_source=data["is_original_source"],
                request=InvestigationRequest.from_dict(raw_request) if raw_request is not None else None,
                relations=tuple(
                    SourceRelation.from_dict(r)
                    for r in require_object_list(cls.__name__, "relations", data.get("relations", ()))
                ),
                artifact_digests=data.get("artifact_digests", ()),
                generated_at=data.get("generated_at", DEFAULT_GENERATED_AT),
            )
        except KeyError as exc:
            raise InvestigationRecoveryError(f"ClaimRecoveryResult missing field {exc}") from exc
        except InvestigationRecoveryError:
            raise
        except (InvestigationContractError, UnicodeEncodeError) as exc:
            raise InvestigationRecoveryError(f"invalid nested recovery field: {exc}") from exc

    @classmethod
    def from_canonical_bytes(cls, payload: bytes) -> "ClaimRecoveryResult":
        return cls.from_dict(decode_canonical(payload, label="recovery result"))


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
        results = check_sequence("results", self.results, ClaimRecoveryResult)
        snapshots = check_sequence("snapshots", self.snapshots, SourceSnapshot)
        relations = check_sequence("relations", self.relations, SourceRelation)
        object.__setattr__(self, "results", results)
        object.__setattr__(self, "snapshots", snapshots)
        object.__setattr__(self, "relations", relations)

        claim_ids = [r.claim.claim_id for r in results]
        if len(set(claim_ids)) != len(claim_ids):
            raise InvestigationRecoveryError("duplicate claim_id in batch results")
        ev_ids = [e.evidence_id for r in results for e in r.evidences]
        if len(set(ev_ids)) != len(ev_ids):
            raise InvestigationRecoveryError("duplicate evidence_id across batch results")
        snapshot_map = {s.snapshot_id: s for s in snapshots}
        if len(snapshot_map) != len(snapshots):
            raise InvestigationRecoveryError("duplicate snapshot_id in batch")
        rel_map = {r.relation_id: r for r in relations}
        if len(rel_map) != len(relations):
            raise InvestigationRecoveryError("duplicate relation_id in batch")
        for rel in relations:
            if rel.from_snapshot not in snapshot_map or rel.to_snapshot not in snapshot_map:
                raise InvestigationRecoveryError(f"batch relation {rel.relation_id} references unknown snapshot")
        inv_ids: set[str] = set()
        for result in results:
            inv_ids.add(result.claim.investigation_id)
            if result.request is not None and result.request != self.request:
                raise InvestigationRecoveryError("batch result request does not match batch request")
            for snap in result.snapshots:
                if snapshot_map.get(snap.snapshot_id) != snap:
                    raise InvestigationRecoveryError(
                        f"batch snapshots missing child snapshot {snap.snapshot_id!r}"
                    )
            for rel in result.relations:
                if rel_map.get(rel.relation_id) != rel:
                    raise InvestigationRecoveryError(
                        f"batch relations missing child relation {rel.relation_id!r}"
                    )
        if len(inv_ids) > 1:
            raise InvestigationRecoveryError("batch results must share investigation_id")

    @property
    def claims(self) -> tuple[Claim, ...]:
        return tuple(r.claim for r in self.results)

    @property
    def evidences(self) -> tuple[Evidence, ...]:
        return tuple(e for r in self.results for e in r.evidences)

    @property
    def artifact_digests(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(d for r in self.results for d in r.artifact_digests))

    @property
    def failures(self) -> tuple[RecoveryFailure, ...]:
        return tuple(f for r in self.results for f in r.failures)

    def to_report(self, *, report_id: str, generated_at: str) -> InvestigationReport:
        inv_id = self.results[0].claim.investigation_id if self.results else self.request.request_id
        return build_recovery_report(
            report_id=report_id, investigation_id=inv_id, request=self.request,
            claims=self.claims, evidences=self.evidences, snapshots=self.snapshots,
            relations=self.relations, artifact_digests=self.artifact_digests,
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
        return encode_canonical(self.to_dict(), label="recovery batch")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RecoveryBatchResult":
        strict_fields(cls.__name__, data, cls.FIELDS)
        if data.get("schema") != RECOVERY_SCHEMA:
            raise InvestigationRecoveryError(f"schema must be {RECOVERY_SCHEMA!r}")
        try:
            return cls(
                request=InvestigationRequest.from_dict(data["request"]),
                results=parse_object_list(data, "results", ClaimRecoveryResult.from_dict),
                snapshots=parse_object_list(data, "snapshots", SourceSnapshot.from_dict),
                relations=tuple(
                    SourceRelation.from_dict(r)
                    for r in require_object_list(cls.__name__, "relations", data.get("relations", ()))
                ),
            )
        except KeyError as exc:
            raise InvestigationRecoveryError(f"RecoveryBatchResult missing field {exc}") from exc
        except InvestigationRecoveryError:
            raise
        except (InvestigationContractError, UnicodeEncodeError) as exc:
            raise InvestigationRecoveryError(f"invalid nested batch field: {exc}") from exc

    @classmethod
    def from_canonical_bytes(cls, payload: bytes) -> "RecoveryBatchResult":
        return cls.from_dict(decode_canonical(payload, label="recovery batch"))


__all__ = [
    "ATTEMPT_AVAILABILITY",
    "ATTEMPT_OUTCOMES",
    "ClaimRecoveryResult",
    "DEFAULT_GENERATED_AT",
    "InferenceInput",
    "InvestigationRecoveryError",
    "MAX_RECOVERY_PAYLOAD_BYTES",
    "ProviderRetrieval",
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
    "ReproductionInput",
]
