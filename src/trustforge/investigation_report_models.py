"""Investigation Mode I5 report DTOs, invariants, and canonical codec (#1462).

Pure data shapes and validation boundary for :mod:`trustforge.investigation_report`.
No IO, network, randomness, or wall-clock reads.  Construction, ``from_dict``,
``from_canonical_bytes``, and ``to_canonical_bytes`` all enforce the same I5
budget (500,000 nodes / depth 24 / 4 MiB) so every accepted document round-trips.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Callable, ClassVar, Iterable, Mapping, Sequence

from trustforge.investigation_contract import (
    CLAIM_STATUSES,
    EVIDENCE_LEVELS,
    EVIDENCE_LEVEL_DESCRIPTIONS,
    SNAPSHOT_KINDS,
    SOURCE_INDEPENDENCE,
    InvestigationContractError,
    InvestigationRequest,
    SourceRelation,
)
from trustforge.investigation_fixtures import FIXTURE_CATEGORIES, SourceFixture
from trustforge.investigation_recovery import (
    ATTEMPT_AVAILABILITY,
    ATTEMPT_OUTCOMES,
    RECOVERY_RUNGS,
    REPRODUCTION_RUNG,
    RUNG_CATEGORIES,
    ClaimRecoveryResult,
    RecoveryAttempt,
    RecoveryFailure,
)
from trustforge.investigation_relations import GROUP_ROLES, RELATION_KINDS, RelationClassification

REPORT_SCHEMA = "trustforge.investigation.report/v1"
STANCES: tuple[str, ...] = ("supporting", "contradicting", "unknown")
UNKNOWN_REASONS: tuple[str, ...] = (
    "no_evidence", "no_captured_source", "insufficient_evidence",
    "unresolved_contradiction", "unresolved_source", "unknown_relation", "mixed_stance",
)
TIMELINE_AVAILABILITY: tuple[str, ...] = (*ATTEMPT_AVAILABILITY, "unknown")
GROUP_SUMMARY_KEYS: frozenset[str] = frozenset(
    {
        "article_count", "independent_group_count", "origin_group_count",
        "same_origin_copy_count", "contradicting_group_count", "unknown_group_count",
    }
)

MAX_REPORT_PAYLOAD_BYTES = 4_194_304
MAX_REPORT_NODES = 500_000
_MAX_DEPTH = 24
_MAX_COLLECTION_ITEMS = 10_000
_MAX_TEXT = 4096
_MAX_INTEGER = 2**63 - 1

_LEVEL_RANK: Mapping[str, int] = {level: rank for rank, level in enumerate(EVIDENCE_LEVELS)}
_RUNG_RANK: Mapping[str, int] = {rung: rank for rank, rung in enumerate(RECOVERY_RUNGS)}
_OUTCOME_RANK: Mapping[str, int] = {
    "selected": 0, "partial": 1, "failed": 2, "error": 3, "skipped": 4,
}
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}\Z", re.ASCII)
_AFFIRMATIVE_HEADLINE = re.compile(r"(?i)^\s*(verified|corroborated)\b")


class InvestigationReportError(InvestigationContractError):
    """An I5 report input, scope, or derived invariant is invalid."""


# ---------------------------------------------------------------------------
# Pure validators and symmetric canonical codec (offline; no clock / IO)
# ---------------------------------------------------------------------------


def _check_id(name: str, value: Any, *, allow_empty: bool = False) -> str:
    if allow_empty and value == "":
        return ""
    if not isinstance(value, str) or not (1 <= len(value) <= 128):
        raise InvestigationReportError(f"{name} must be a 1-128 char id, got {value!r}")
    if not (value[0].isascii() and value[0].isalnum()):
        raise InvestigationReportError(f"{name} must start with an ASCII alphanumeric, got {value!r}")
    if any(not (ch.isascii() and (ch.isalnum() or ch in "._-")) for ch in value):
        raise InvestigationReportError(f"{name} contains invalid id characters: {value!r}")
    return value


def _check_iso(name: str, value: Any, *, allow_empty: bool = False) -> str:
    if allow_empty and value == "":
        return ""
    if not isinstance(value, str) or len(value) != 20:
        raise InvestigationReportError(f"{name} must use YYYY-MM-DDTHH:MM:SSZ, got {value!r}")
    digits = value[:4] + value[5:7] + value[8:10] + value[11:13] + value[14:16] + value[17:19]
    if not (
        digits.isascii() and digits.isdigit() and value[4] == "-" and value[7] == "-"
        and value[10] == "T" and value[13] == ":" and value[16] == ":" and value[19] == "Z"
    ):
        raise InvestigationReportError(f"{name} must use YYYY-MM-DDTHH:MM:SSZ, got {value!r}")
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise InvestigationReportError(
            f"{name} must be a valid ISO-8601 UTC string (YYYY-MM-DDTHH:MM:SSZ), got {value!r}"
        ) from exc
    return value


def _check_text(name: str, value: Any, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise InvestigationReportError(f"{name} must be a non-empty string")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InvestigationReportError(f"{name} contains unpaired surrogates") from exc
    if len(encoded) > _MAX_TEXT:
        raise InvestigationReportError(f"{name} exceeds {_MAX_TEXT} bytes")
    return value


def _check_choice(name: str, value: Any, allowed: Iterable[str], *, allow_empty: bool = False) -> str:
    options = tuple(allowed)
    if allow_empty and value == "":
        return ""
    if not isinstance(value, str) or value not in options:
        raise InvestigationReportError(f"{name} must be one of {options}, got {value!r}")
    return value


def _check_count(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise InvestigationReportError(f"{name} must be a non-negative integer, got {value!r}")
    return value


def _check_http_status(name: str, value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not (100 <= value <= 599):
        raise InvestigationReportError(f"{name} must be None or an integer in 100..599")
    return value


def _check_sequence(name: str, value: Any, item_type: type) -> tuple[Any, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise InvestigationReportError(f"{name} must be a sequence of {item_type.__name__}")
    if len(value) > _MAX_COLLECTION_ITEMS:
        raise InvestigationReportError(f"{name} exceeds {_MAX_COLLECTION_ITEMS} items")
    for item in value:
        if not isinstance(item, item_type):
            raise InvestigationReportError(
                f"{name} entries must be {item_type.__name__}, got {type(item).__name__}"
            )
    return tuple(value)


def _canon_seq(name: str, value: Any, check: Callable[[str, Any], Any]) -> tuple[str, ...]:
    items = _check_sequence(name, value, str)
    for item in items:
        check(f"{name} entry", item)
    if len(set(items)) != len(items):
        raise InvestigationReportError(f"{name} contains duplicates")
    return tuple(sorted(items))


def _canon_ids(name: str, value: Any, *, allow_empty: bool = False) -> tuple[str, ...]:
    return _canon_seq(name, value, lambda n, v: _check_id(n, v, allow_empty=allow_empty))


def _strict_fields(cls_name: str, data: Mapping[str, Any], expected: frozenset[str]) -> None:
    if not isinstance(data, Mapping):
        raise InvestigationReportError(f"{cls_name} payload must be a JSON object")
    unknown = set(data) - expected
    if unknown:
        raise InvestigationReportError(f"{cls_name}: unknown fields {sorted(unknown)}")


def _require_object_list(cls_name: str, field_name: str, value: Any) -> list[Mapping[str, Any]]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise InvestigationReportError(f"{cls_name} field {field_name!r} must be a list of objects")
    if len(value) > _MAX_COLLECTION_ITEMS or any(not isinstance(item, Mapping) for item in value):
        raise InvestigationReportError(f"{cls_name} field {field_name!r} must be a list of objects")
    return list(value)


def _parse_list(data: Mapping[str, Any], field_name: str, parser: Callable[[Any], Any]) -> tuple[Any, ...]:
    return tuple(parser(item) for item in _require_object_list("payload", field_name, data[field_name]))


def _str_seq_field(data: Mapping[str, Any], name: str) -> tuple[str, ...]:
    raw = data.get(name, ())
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        raise InvestigationReportError(f"{name} must be a list of strings")
    return tuple(raw)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InvestigationReportError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _reject_non_finite(value: str) -> Any:
    raise InvestigationReportError(f"non-finite JSON number is not allowed: {value}")


def _validate_report_json(value: Any, *, seen: set[int], nodes: list[int], depth: int) -> None:
    """I5 canonical budget (500k nodes / depth 24) matching the 4 MiB codec."""
    nodes[0] += 1
    if nodes[0] > MAX_REPORT_NODES or depth > _MAX_DEPTH:
        raise InvestigationReportError("report exceeds canonical structural limits")
    if isinstance(value, str):
        _check_text("report string", value, allow_empty=True)
    elif isinstance(value, bool) or value is None:
        return
    elif isinstance(value, int):
        if abs(value) > _MAX_INTEGER:
            raise InvestigationReportError("report integer exceeds range")
    elif isinstance(value, float):
        if not (value == value and abs(value) != float("inf")):
            raise InvestigationReportError("report number must be finite")
    elif isinstance(value, (Mapping, list, tuple)):
        marker = id(value)
        if marker in seen:
            raise InvestigationReportError("report canonical JSON cycle detected")
        seen.add(marker)
        if len(value) > _MAX_COLLECTION_ITEMS:
            raise InvestigationReportError("report collection exceeds size limit")
        if isinstance(value, Mapping):
            if any(not isinstance(k, str) for k in value):
                raise InvestigationReportError("report object keys must be strings")
            for key, item in value.items():
                _validate_report_json(key, seen=seen, nodes=nodes, depth=depth + 1)
                _validate_report_json(item, seen=seen, nodes=nodes, depth=depth + 1)
        else:
            for item in value:
                _validate_report_json(item, seen=seen, nodes=nodes, depth=depth + 1)
        seen.remove(marker)
    else:
        raise InvestigationReportError("value is not report canonical JSON")


def _encode_canonical(value: Mapping[str, Any]) -> bytes:
    _validate_report_json(value, seen=set(), nodes=[0], depth=0)
    try:
        encoded = json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError, UnicodeEncodeError) as exc:
        raise InvestigationReportError(f"report canonical encode failed: {exc}") from exc
    if len(encoded) > MAX_REPORT_PAYLOAD_BYTES:
        raise InvestigationReportError(f"report exceeds {MAX_REPORT_PAYLOAD_BYTES}-byte canonical limit")
    return encoded


def _stance_for_roles(roles: Sequence[str]) -> str:
    role_set = set(roles)
    if role_set == {"corroborating"}:
        return "supporting"
    if role_set == {"contradicting"}:
        return "contradicting"
    return "unknown"


def _attempt_sort_key(a: AttemptSummary) -> tuple[Any, ...]:
    return (
        _RUNG_RANK[a.rung], _OUTCOME_RANK[a.outcome], a.fixture_id, a.snapshot_id,
        a.evidence_id, a.retrieval_method, a.http_status or 0, a.failure_reason,
        a.detail, a.is_original_source,
    )


# ---------------------------------------------------------------------------
# Recovery trace DTOs
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FailureSummary:
    """Serializable projection of an I3 :class:`RecoveryFailure`."""

    rung: str
    retrieval_method: str
    failure_reason: str
    availability: str
    fixture_id: str = ""
    provider: str = ""
    error_type: str = ""
    http_status: int | None = None
    detail: str = ""

    FIELDS: ClassVar[frozenset[str]] = frozenset({
        "rung", "retrieval_method", "failure_reason", "availability", "fixture_id",
        "provider", "error_type", "http_status", "detail",
    })

    def __post_init__(self) -> None:
        _check_choice("rung", self.rung, RECOVERY_RUNGS)
        _check_text("retrieval_method", self.retrieval_method)
        _check_text("failure_reason", self.failure_reason)
        _check_choice("availability", self.availability, ATTEMPT_AVAILABILITY)
        _check_id("fixture_id", self.fixture_id, allow_empty=True)
        _check_id("provider", self.provider, allow_empty=True)
        _check_text("error_type", self.error_type, allow_empty=True)
        _check_http_status("http_status", self.http_status)
        _check_text("detail", self.detail, allow_empty=True)

    @classmethod
    def from_failure(cls, failure: RecoveryFailure) -> "FailureSummary":
        return cls(**{name: getattr(failure, name) for name in cls.FIELDS})

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "FailureSummary":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        try:
            return cls(
                rung=data["rung"], retrieval_method=data["retrieval_method"],
                failure_reason=data["failure_reason"], availability=data["availability"],
                fixture_id=data.get("fixture_id", ""), provider=data.get("provider", ""),
                error_type=data.get("error_type", ""), http_status=data.get("http_status"),
                detail=data.get("detail", ""),
            )
        except KeyError as exc:
            raise InvestigationReportError(f"FailureSummary missing field {exc}") from exc


@dataclass(frozen=True, slots=True)
class AttemptSummary:
    """Serializable projection of an I3 :class:`RecoveryAttempt`.

    ``requested_url`` / ``retrieved_at`` are enriched only when the fixture's
    snapshot and metadata agree with the attempt (never from a mismatched or
    unresolved fixture onto a captured attempt).
    """

    rung: str
    outcome: str
    availability: str
    retrieval_method: str
    fixture_id: str = ""
    snapshot_id: str = ""
    evidence_id: str = ""
    evidence_level: str = ""
    http_status: int | None = None
    failure_reason: str = ""
    is_original_source: bool = False
    detail: str = ""
    requested_url: str = ""
    retrieved_at: str = ""
    failures: tuple[FailureSummary, ...] = ()

    FIELDS: ClassVar[frozenset[str]] = frozenset({
        "rung", "outcome", "availability", "retrieval_method", "fixture_id",
        "snapshot_id", "evidence_id", "evidence_level", "http_status",
        "failure_reason", "is_original_source", "detail", "requested_url",
        "retrieved_at", "failures",
    })

    def __post_init__(self) -> None:
        _check_choice("rung", self.rung, RECOVERY_RUNGS)
        _check_choice("outcome", self.outcome, ATTEMPT_OUTCOMES)
        _check_choice("availability", self.availability, ATTEMPT_AVAILABILITY)
        _check_text("retrieval_method", self.retrieval_method)
        for name in ("fixture_id", "snapshot_id", "evidence_id"):
            _check_id(name, getattr(self, name), allow_empty=True)
        _check_choice("evidence_level", self.evidence_level, EVIDENCE_LEVELS, allow_empty=True)
        _check_http_status("http_status", self.http_status)
        _check_text("failure_reason", self.failure_reason, allow_empty=True)
        if not isinstance(self.is_original_source, bool):
            raise InvestigationReportError("is_original_source must be a bool")
        _check_text("detail", self.detail, allow_empty=True)
        _check_text("requested_url", self.requested_url, allow_empty=True)
        _check_iso("retrieved_at", self.retrieved_at, allow_empty=True)
        failures = _check_sequence("failures", self.failures, FailureSummary)
        object.__setattr__(self, "failures", failures)
        if any(f.rung != self.rung for f in failures):
            raise InvestigationReportError(f"attempt {self.rung} carries failure for another rung")

    @classmethod
    def from_attempt(
        cls, attempt: RecoveryAttempt, fixture: SourceFixture | None = None
    ) -> "AttemptSummary":
        if fixture is not None:
            if fixture.fixture_id != attempt.fixture_id:
                raise InvestigationReportError("fixture_id mismatch between attempt and fixture")
            if fixture.snapshot is None:
                if attempt.snapshot_id:
                    raise InvestigationReportError("unresolved fixture must not enrich a snapshot attempt")
            elif (
                fixture.snapshot.snapshot_id != attempt.snapshot_id
                or fixture.category != RUNG_CATEGORIES[attempt.rung]
            ):
                raise InvestigationReportError(
                    f"fixture {fixture.fixture_id} snapshot/category disagrees with attempt"
                )
            if fixture.availability != attempt.availability or fixture.http_status != attempt.http_status:
                raise InvestigationReportError(
                    f"fixture {fixture.fixture_id} availability/http_status disagrees with attempt"
                )
        return cls(
            rung=attempt.rung, outcome=attempt.outcome, availability=attempt.availability,
            retrieval_method=attempt.retrieval_method, fixture_id=attempt.fixture_id,
            snapshot_id=attempt.snapshot_id, evidence_id=attempt.evidence_id,
            evidence_level=attempt.evidence_level, http_status=attempt.http_status,
            failure_reason=attempt.failure_reason, is_original_source=attempt.is_original_source,
            detail=attempt.detail,
            requested_url=fixture.requested_url if fixture is not None else "",
            retrieved_at=fixture.retrieved_at if fixture is not None else "",
            failures=tuple(FailureSummary.from_failure(f) for f in attempt.failures),
        )

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["failures"] = [f.to_dict() for f in self.failures]
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AttemptSummary":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        raw_failures = _require_object_list(cls.__name__, "failures", data.get("failures", ()))
        try:
            return cls(
                rung=data["rung"], outcome=data["outcome"], availability=data["availability"],
                retrieval_method=data["retrieval_method"], fixture_id=data.get("fixture_id", ""),
                snapshot_id=data.get("snapshot_id", ""), evidence_id=data.get("evidence_id", ""),
                evidence_level=data.get("evidence_level", ""), http_status=data.get("http_status"),
                failure_reason=data.get("failure_reason", ""),
                is_original_source=data.get("is_original_source", False),
                detail=data.get("detail", ""), requested_url=data.get("requested_url", ""),
                retrieved_at=data.get("retrieved_at", ""),
                failures=tuple(FailureSummary.from_dict(f) for f in raw_failures),
            )
        except KeyError as exc:
            raise InvestigationReportError(f"AttemptSummary missing field {exc}") from exc


@dataclass(frozen=True, slots=True)
class RecoverySummary:
    """Per-claim I3 ladder disposition, canonically ordered attempts, and failures."""

    settled_rung: str
    evidence_level: str
    is_original_source: bool
    target_urls: tuple[str, ...] = ()
    attempts: tuple[AttemptSummary, ...] = ()
    failures: tuple[FailureSummary, ...] = ()

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"settled_rung", "evidence_level", "is_original_source", "target_urls", "attempts", "failures"}
    )

    def __post_init__(self) -> None:
        _check_choice("settled_rung", self.settled_rung, (*RECOVERY_RUNGS, REPRODUCTION_RUNG))
        _check_choice("evidence_level", self.evidence_level, EVIDENCE_LEVELS, allow_empty=True)
        if not isinstance(self.is_original_source, bool):
            raise InvestigationReportError("is_original_source must be a bool")
        urls = _check_sequence("target_urls", self.target_urls, str)
        for url in urls:
            _check_text("target_urls entry", url)
        object.__setattr__(self, "target_urls", tuple(sorted(set(urls))))
        attempts = tuple(sorted(_check_sequence("attempts", self.attempts, AttemptSummary), key=_attempt_sort_key))
        failures = _check_sequence("failures", self.failures, FailureSummary)
        object.__setattr__(self, "attempts", attempts)
        object.__setattr__(self, "failures", failures)
        if tuple(f for a in attempts for f in a.failures) != failures:
            raise InvestigationReportError("recovery failures must equal flattened canonical attempt failures")

    @classmethod
    def from_result(
        cls, result: ClaimRecoveryResult, fixture_by_id: Mapping[str, SourceFixture]
    ) -> "RecoverySummary":
        attempts = tuple(sorted(
            (
                AttemptSummary.from_attempt(a, fixture_by_id.get(a.fixture_id))
                for a in result.attempts
            ),
            key=_attempt_sort_key,
        ))
        return cls(
            settled_rung=result.settled_rung, evidence_level=result.evidence_level,
            is_original_source=result.is_original_source, target_urls=result.target_urls,
            attempts=attempts, failures=tuple(f for a in attempts for f in a.failures),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "settled_rung": self.settled_rung, "evidence_level": self.evidence_level,
            "is_original_source": self.is_original_source, "target_urls": list(self.target_urls),
            "attempts": [a.to_dict() for a in self.attempts],
            "failures": [f.to_dict() for f in self.failures],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RecoverySummary":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        try:
            return cls(
                settled_rung=data["settled_rung"], evidence_level=data["evidence_level"],
                is_original_source=data["is_original_source"],
                target_urls=_str_seq_field(data, "target_urls"),
                attempts=_parse_list(data, "attempts", AttemptSummary.from_dict),
                failures=_parse_list(data, "failures", FailureSummary.from_dict),
            )
        except KeyError as exc:
            raise InvestigationReportError(f"RecoverySummary missing field {exc}") from exc


# ---------------------------------------------------------------------------
# Evidence, group, conclusion, and unknown DTOs
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EvidenceSummary:
    """One claim-owned evidence item with its level, snapshots, groups, and stance."""

    evidence_id: str
    claim_id: str
    level: str
    level_description: str
    independence: str
    stance: str
    is_linked: bool
    is_sourced: bool
    is_original_source: bool
    snapshot_ids: tuple[str, ...] = ()
    group_ids: tuple[str, ...] = ()
    group_roles: tuple[str, ...] = ()
    reproduced_from: str = ""
    note: str = ""
    attempts: tuple[AttemptSummary, ...] = ()

    FIELDS: ClassVar[frozenset[str]] = frozenset({
        "evidence_id", "claim_id", "level", "level_description", "independence",
        "stance", "is_linked", "is_sourced", "is_original_source", "snapshot_ids",
        "group_ids", "group_roles", "reproduced_from", "note", "attempts",
    })

    def __post_init__(self) -> None:
        _check_id("evidence_id", self.evidence_id)
        _check_id("claim_id", self.claim_id)
        _check_choice("level", self.level, EVIDENCE_LEVELS)
        if self.level_description != EVIDENCE_LEVEL_DESCRIPTIONS[self.level]:
            raise InvestigationReportError(f"level_description does not match level {self.level!r}")
        _check_choice("independence", self.independence, SOURCE_INDEPENDENCE)
        _check_choice("stance", self.stance, STANCES)
        for name in ("is_linked", "is_sourced", "is_original_source"):
            if not isinstance(getattr(self, name), bool):
                raise InvestigationReportError(f"{name} must be a bool")
        object.__setattr__(self, "snapshot_ids", _canon_ids("snapshot_ids", self.snapshot_ids))
        object.__setattr__(self, "group_ids", _canon_ids("group_ids", self.group_ids))
        roles = _check_sequence("group_roles", self.group_roles, str)
        for role in roles:
            _check_choice("group_roles entry", role, GROUP_ROLES)
        if len(set(roles)) != len(roles):
            raise InvestigationReportError("group_roles contains duplicates")
        object.__setattr__(self, "group_roles", tuple(sorted(roles)))
        if self.is_sourced != bool(self.snapshot_ids):
            raise InvestigationReportError("is_sourced must equal bool(snapshot_ids)")
        if self.level == "E0" and self.snapshot_ids:
            raise InvestigationReportError("E0 evidence must not cite snapshots")
        if self.level != "E0" and not self.snapshot_ids:
            raise InvestigationReportError(f"{self.level} evidence must cite at least one snapshot")
        if self.level == "E2" and (
            len(self.snapshot_ids) < 2 or self.independence != "independent"
        ):
            raise InvestigationReportError("E2 evidence requires >=2 unique snapshots and independence='independent'")
        if self.reproduced_from and not _SHA256.match(self.reproduced_from):
            raise InvestigationReportError("reproduced_from must match sha256:<64 hex>")
        if self.level == "E4" and (not _SHA256.match(self.reproduced_from) or not self.note.strip()):
            raise InvestigationReportError("E4 evidence requires reproduced_from sha256 digest and method note")
        if self.is_original_source and (self.level != "E3" or len(self.snapshot_ids) != 1):
            raise InvestigationReportError("is_original_source=True requires standalone E3 evidence on one live snapshot")
        if self.stance != _stance_for_roles(self.group_roles):
            raise InvestigationReportError(f"stance {self.stance!r} does not match group_roles {self.group_roles!r}")
        _check_text("note", self.note, allow_empty=True)
        attempts = _check_sequence("attempts", self.attempts, AttemptSummary)
        object.__setattr__(self, "attempts", attempts)
        if any(a.evidence_id != self.evidence_id for a in attempts):
            raise InvestigationReportError("evidence attempts must reference this evidence_id")

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id, "claim_id": self.claim_id, "level": self.level,
            "level_description": self.level_description, "independence": self.independence,
            "stance": self.stance, "is_linked": self.is_linked, "is_sourced": self.is_sourced,
            "is_original_source": self.is_original_source, "snapshot_ids": list(self.snapshot_ids),
            "group_ids": list(self.group_ids), "group_roles": list(self.group_roles),
            "reproduced_from": self.reproduced_from, "note": self.note,
            "attempts": [a.to_dict() for a in self.attempts],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "EvidenceSummary":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        try:
            return cls(
                evidence_id=data["evidence_id"], claim_id=data["claim_id"], level=data["level"],
                level_description=data["level_description"], independence=data["independence"],
                stance=data["stance"], is_linked=data["is_linked"], is_sourced=data["is_sourced"],
                is_original_source=data["is_original_source"],
                snapshot_ids=_str_seq_field(data, "snapshot_ids"),
                group_ids=_str_seq_field(data, "group_ids"),
                group_roles=_str_seq_field(data, "group_roles"),
                reproduced_from=data.get("reproduced_from", ""), note=data.get("note", ""),
                attempts=_parse_list(data, "attempts", AttemptSummary.from_dict),
            )
        except KeyError as exc:
            raise InvestigationReportError(f"EvidenceSummary missing field {exc}") from exc


@dataclass(frozen=True, slots=True)
class GroupSummary:
    """One I4 origin group with its role and the evidence items citing it."""

    group_id: str
    anchor_snapshot_id: str
    snapshot_ids: tuple[str, ...]
    canonical_urls: tuple[str, ...] = ()
    member_kinds: tuple[str, ...] = ()
    role: str = "unknown"
    evidence_ids: tuple[str, ...] = ()

    FIELDS: ClassVar[frozenset[str]] = frozenset({
        "group_id", "anchor_snapshot_id", "snapshot_ids", "canonical_urls",
        "member_kinds", "role", "evidence_ids", "article_count",
    })

    def __post_init__(self) -> None:
        _check_id("group_id", self.group_id)
        _check_id("anchor_snapshot_id", self.anchor_snapshot_id)
        for name in ("snapshot_ids", "member_kinds", "evidence_ids"):
            object.__setattr__(self, name, _canon_ids(name, getattr(self, name)))
        object.__setattr__(
            self, "canonical_urls",
            _canon_seq("canonical_urls", self.canonical_urls, lambda n, v: _check_text(n, v, allow_empty=True)),
        )
        if not self.snapshot_ids:
            raise InvestigationReportError("snapshot_ids must not be empty")
        if self.anchor_snapshot_id not in self.snapshot_ids:
            raise InvestigationReportError("anchor_snapshot_id must belong to snapshot_ids")
        for kind in self.member_kinds:
            _check_choice("member_kinds entry", kind, RELATION_KINDS)
        _check_choice("role", self.role, GROUP_ROLES)

    @property
    def article_count(self) -> int:
        return len(self.snapshot_ids)

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id, "anchor_snapshot_id": self.anchor_snapshot_id,
            "snapshot_ids": list(self.snapshot_ids), "canonical_urls": list(self.canonical_urls),
            "member_kinds": list(self.member_kinds), "role": self.role,
            "evidence_ids": list(self.evidence_ids), "article_count": self.article_count,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "GroupSummary":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        if "article_count" in data:
            _check_count("article_count", data["article_count"])
        try:
            group = cls(
                group_id=data["group_id"], anchor_snapshot_id=data["anchor_snapshot_id"],
                snapshot_ids=_str_seq_field(data, "snapshot_ids"),
                canonical_urls=_str_seq_field(data, "canonical_urls"),
                member_kinds=_str_seq_field(data, "member_kinds"),
                role=data.get("role", "unknown"), evidence_ids=_str_seq_field(data, "evidence_ids"),
            )
        except KeyError as exc:
            raise InvestigationReportError(f"GroupSummary missing field {exc}") from exc
        if "article_count" in data and data["article_count"] != group.article_count:
            raise InvestigationReportError("article_count does not match len(snapshot_ids)")
        return group


@dataclass(frozen=True, slots=True)
class ClaimConclusion:
    """Deterministic, non-fabricated conclusion derived from I1 status + evidence."""

    status: str
    headline: str
    detail: str
    is_settled: bool
    is_affirmative: bool

    FIELDS: ClassVar[frozenset[str]] = frozenset({"status", "headline", "detail", "is_settled", "is_affirmative"})

    def __post_init__(self) -> None:
        _check_choice("status", self.status, CLAIM_STATUSES)
        _check_text("headline", self.headline)
        _check_text("detail", self.detail)
        if not isinstance(self.is_settled, bool) or not isinstance(self.is_affirmative, bool):
            raise InvestigationReportError("is_settled and is_affirmative must be bools")
        settled = self.status in {"corroborated", "verified", "refuted"}
        affirmative = self.status in {"corroborated", "verified"}
        if self.is_settled != settled or self.is_affirmative != affirmative:
            raise InvestigationReportError("is_settled/is_affirmative must match the I1 claim status semantics")
        if not affirmative and _AFFIRMATIVE_HEADLINE.match(self.headline):
            raise InvestigationReportError("non-affirmative conclusion must not use an affirmative headline")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ClaimConclusion":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        try:
            return cls(
                status=data["status"], headline=data["headline"], detail=data["detail"],
                is_settled=data["is_settled"], is_affirmative=data["is_affirmative"],
            )
        except KeyError as exc:
            raise InvestigationReportError(f"ClaimConclusion missing field {exc}") from exc


@dataclass(frozen=True, slots=True)
class UnknownItem:
    """Explicit unresolved/unknown entry for a claim."""

    claim_id: str
    reason: str
    detail: str
    evidence_ids: tuple[str, ...] = ()

    FIELDS: ClassVar[frozenset[str]] = frozenset({"claim_id", "reason", "detail", "evidence_ids"})

    def __post_init__(self) -> None:
        _check_id("claim_id", self.claim_id)
        _check_choice("reason", self.reason, UNKNOWN_REASONS)
        _check_text("detail", self.detail)
        object.__setattr__(self, "evidence_ids", _canon_ids("evidence_ids", self.evidence_ids))

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id, "reason": self.reason,
            "detail": self.detail, "evidence_ids": list(self.evidence_ids),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "UnknownItem":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        try:
            return cls(
                claim_id=data["claim_id"], reason=data["reason"], detail=data["detail"],
                evidence_ids=_str_seq_field(data, "evidence_ids"),
            )
        except KeyError as exc:
            raise InvestigationReportError(f"UnknownItem missing field {exc}") from exc


# ---------------------------------------------------------------------------
# Timeline, per-claim report, and top-level document
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SourceTimelineEntry:
    """One captured source snapshot enriched with provenance and availability.

    Canonical timeline order is ``(captured_at, archived_at, retrieved_at,
    snapshot_id)`` ascending (empty ``archived_at`` sorts before timestamps).
    ``availability`` defaults to ``"unknown"`` when neither I2 fixtures nor I3
    attempts describe the capture — a bare I1 snapshot never guesses availability.
    """

    snapshot_id: str
    source_id: str
    uri: str
    kind: str
    captured_at: str
    retrieved_at: str
    content_hash: str
    group_id: str
    canonical_url: str = ""
    archived_at: str = ""
    category: str = "unknown"
    availability: str = "unknown"
    retrieval_method: str = ""
    http_status: int | None = None
    is_original_source: bool = False
    excerpt: str = ""
    claim_ids: tuple[str, ...] = ()
    evidence_ids: tuple[str, ...] = ()

    FIELDS: ClassVar[frozenset[str]] = frozenset({
        "snapshot_id", "source_id", "uri", "kind", "captured_at", "retrieved_at",
        "content_hash", "group_id", "canonical_url", "archived_at", "category",
        "availability", "retrieval_method", "http_status", "is_original_source",
        "excerpt", "claim_ids", "evidence_ids",
    })

    def __post_init__(self) -> None:
        for name in ("snapshot_id", "source_id", "group_id"):
            _check_id(name, getattr(self, name))
        _check_text("uri", self.uri)
        _check_text("canonical_url", self.canonical_url, allow_empty=True)
        _check_choice("kind", self.kind, SNAPSHOT_KINDS)
        _check_iso("captured_at", self.captured_at)
        _check_iso("retrieved_at", self.retrieved_at)
        _check_iso("archived_at", self.archived_at, allow_empty=True)
        if self.archived_at and (
            self.archived_at > self.retrieved_at or self.archived_at > self.captured_at
        ):
            raise InvestigationReportError("archived_at must not be after captured_at/retrieved_at")
        if not isinstance(self.content_hash, str) or not _SHA256.match(self.content_hash):
            raise InvestigationReportError("content_hash must match sha256:<64 hex>")
        _check_choice("category", self.category, (*FIXTURE_CATEGORIES, "unknown"))
        _check_choice("availability", self.availability, TIMELINE_AVAILABILITY)
        _check_text("retrieval_method", self.retrieval_method, allow_empty=True)
        _check_http_status("http_status", self.http_status)
        if not isinstance(self.is_original_source, bool):
            raise InvestigationReportError("is_original_source must be a bool")
        if self.is_original_source and self.category not in {"live_original", "unknown"}:
            raise InvestigationReportError(f"is_original_source=True is incompatible with category {self.category!r}")
        _check_text("excerpt", self.excerpt, allow_empty=True)
        object.__setattr__(self, "claim_ids", _canon_ids("claim_ids", self.claim_ids))
        object.__setattr__(self, "evidence_ids", _canon_ids("evidence_ids", self.evidence_ids))

    @property
    def sort_key(self) -> tuple[str, str, str, str]:
        return (self.captured_at, self.archived_at, self.retrieved_at, self.snapshot_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id, "source_id": self.source_id, "uri": self.uri,
            "kind": self.kind, "captured_at": self.captured_at, "retrieved_at": self.retrieved_at,
            "content_hash": self.content_hash, "group_id": self.group_id,
            "canonical_url": self.canonical_url, "archived_at": self.archived_at,
            "category": self.category, "availability": self.availability,
            "retrieval_method": self.retrieval_method, "http_status": self.http_status,
            "is_original_source": self.is_original_source, "excerpt": self.excerpt,
            "claim_ids": list(self.claim_ids), "evidence_ids": list(self.evidence_ids),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SourceTimelineEntry":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        try:
            return cls(
                snapshot_id=data["snapshot_id"], source_id=data["source_id"], uri=data["uri"],
                kind=data["kind"], captured_at=data["captured_at"], retrieved_at=data["retrieved_at"],
                content_hash=data["content_hash"], group_id=data["group_id"],
                canonical_url=data.get("canonical_url", ""), archived_at=data.get("archived_at", ""),
                category=data.get("category", "unknown"), availability=data.get("availability", "unknown"),
                retrieval_method=data.get("retrieval_method", ""), http_status=data.get("http_status"),
                is_original_source=data.get("is_original_source", False), excerpt=data.get("excerpt", ""),
                claim_ids=_str_seq_field(data, "claim_ids"), evidence_ids=_str_seq_field(data, "evidence_ids"),
            )
        except KeyError as exc:
            raise InvestigationReportError(f"SourceTimelineEntry missing field {exc}") from exc


@dataclass(frozen=True, slots=True)
class ClaimReport:
    """Per-claim evidence stance, origin groups, conclusion, recovery, and unknowns."""

    claim_id: str
    text: str
    status: str
    conclusion: ClaimConclusion
    has_evidence: bool
    has_sourced_evidence: bool
    evidence_level: str
    evidence_ids: tuple[str, ...]
    linked_evidence_ids: tuple[str, ...]
    supporting_evidence_ids: tuple[str, ...]
    contradicting_evidence_ids: tuple[str, ...]
    unknown_evidence_ids: tuple[str, ...]
    evidences: tuple[EvidenceSummary, ...]
    groups: tuple[GroupSummary, ...]
    group_summary: Mapping[str, int]
    snapshot_ids: tuple[str, ...]
    relations: tuple[SourceRelation, ...]
    classifications: tuple[RelationClassification, ...]
    recovery: RecoverySummary | None = None
    unknowns: tuple[UnknownItem, ...] = ()

    FIELDS: ClassVar[frozenset[str]] = frozenset({
        "claim_id", "text", "status", "conclusion", "has_evidence",
        "has_sourced_evidence", "evidence_level", "evidence_ids",
        "linked_evidence_ids", "supporting_evidence_ids",
        "contradicting_evidence_ids", "unknown_evidence_ids", "evidences",
        "groups", "group_summary", "snapshot_ids", "relations",
        "classifications", "recovery", "unknowns",
    })

    def __post_init__(self) -> None:
        _check_id("claim_id", self.claim_id)
        _check_text("text", self.text)
        _check_choice("status", self.status, CLAIM_STATUSES)
        if not isinstance(self.conclusion, ClaimConclusion) or self.conclusion.status != self.status:
            raise InvestigationReportError("conclusion must be a ClaimConclusion matching status")
        for name in ("has_evidence", "has_sourced_evidence"):
            if not isinstance(getattr(self, name), bool):
                raise InvestigationReportError(f"{name} must be a bool")
        _check_choice("evidence_level", self.evidence_level, EVIDENCE_LEVELS, allow_empty=True)
        for name in (
            "evidence_ids", "linked_evidence_ids", "supporting_evidence_ids",
            "contradicting_evidence_ids", "unknown_evidence_ids", "snapshot_ids",
        ):
            object.__setattr__(self, name, _canon_ids(name, getattr(self, name)))
        evidences = tuple(sorted(_check_sequence("evidences", self.evidences, EvidenceSummary), key=lambda e: e.evidence_id))
        groups = tuple(sorted(_check_sequence("groups", self.groups, GroupSummary), key=lambda g: g.group_id))
        relations = tuple(sorted(_check_sequence("relations", self.relations, SourceRelation), key=lambda r: r.relation_id))
        classifications = tuple(sorted(
            _check_sequence("classifications", self.classifications, RelationClassification),
            key=lambda c: (c.from_snapshot, c.to_snapshot),
        ))
        unknowns = _check_sequence("unknowns", self.unknowns, UnknownItem)
        for name, value in (
            ("evidences", evidences), ("groups", groups), ("relations", relations),
            ("classifications", classifications), ("unknowns", unknowns),
        ):
            object.__setattr__(self, name, value)
        if len({e.evidence_id for e in evidences}) != len(evidences):
            raise InvestigationReportError("duplicate evidence_id in claim report")
        if len({g.group_id for g in groups}) != len(groups):
            raise InvestigationReportError("duplicate group_id in claim report")
        if len({r.relation_id for r in relations}) != len(relations):
            raise InvestigationReportError("duplicate relation_id in claim report")
        if len({(c.from_snapshot, c.to_snapshot) for c in classifications}) != len(classifications):
            raise InvestigationReportError("duplicate classification pair in claim report")
        if self.recovery is not None and not isinstance(self.recovery, RecoverySummary):
            raise InvestigationReportError("recovery must be a RecoverySummary or None")

        if not isinstance(self.group_summary, Mapping) or len(self.group_summary) > 16:
            raise InvestigationReportError("group_summary must be a bounded mapping of counts")
        if any(not isinstance(k, str) or len(k.encode("utf-8")) > 64 for k in self.group_summary):
            raise InvestigationReportError("group_summary keys must be strings <= 64 bytes")
        if set(self.group_summary) != GROUP_SUMMARY_KEYS:
            raise InvestigationReportError(f"group_summary must contain exactly {sorted(GROUP_SUMMARY_KEYS)}")
        gs = {k: _check_count(f"group_summary.{k}", self.group_summary[k]) for k in sorted(GROUP_SUMMARY_KEYS)}
        object.__setattr__(self, "group_summary", gs)
        role_counts = {role: sum(1 for g in groups if g.role == role) for role in GROUP_ROLES}
        expected_gs = {
            "article_count": sum(len(g.snapshot_ids) for g in groups),
            "independent_group_count": role_counts["corroborating"],
            "origin_group_count": len(groups),
            "same_origin_copy_count": sum(len(g.snapshot_ids) for g in groups) - len(groups),
            "contradicting_group_count": role_counts["contradicting"],
            "unknown_group_count": role_counts["unknown"],
        }
        if gs != expected_gs:
            raise InvestigationReportError("group_summary counts do not match claim groups")

        if self.has_evidence != bool(evidences):
            raise InvestigationReportError("has_evidence must equal bool(evidences)")
        if self.has_sourced_evidence != any(e.is_sourced and e.is_linked for e in evidences):
            raise InvestigationReportError("has_sourced_evidence must reflect linked sourced evidence")
        if self.evidence_ids != tuple(e.evidence_id for e in evidences):
            raise InvestigationReportError("evidence_ids must match owned evidences")
        linked = {e.evidence_id for e in evidences if e.is_linked}
        if self.linked_evidence_ids != tuple(sorted(linked)):
            raise InvestigationReportError("linked_evidence_ids must match is_linked evidence")
        for bucket, stance in (
            (self.supporting_evidence_ids, "supporting"),
            (self.contradicting_evidence_ids, "contradicting"),
            (self.unknown_evidence_ids, "unknown"),
        ):
            if bucket != tuple(e.evidence_id for e in evidences if e.stance == stance):
                raise InvestigationReportError(f"{stance}_evidence_ids does not match evidence stances")
        expected_level = (
            max((e.level for e in evidences if e.is_linked), key=lambda lvl: _LEVEL_RANK[lvl])
            if linked else ""
        )
        if self.evidence_level != expected_level:
            raise InvestigationReportError("evidence_level must equal highest linked evidence level")
        cited = {sid for e in evidences for sid in e.snapshot_ids}
        if set(self.snapshot_ids) != cited or set().union(*(set(g.snapshot_ids) for g in groups)) != cited:
            raise InvestigationReportError("snapshot_ids and groups must cover all cited evidence snapshots")
        if any(u.claim_id != self.claim_id for u in unknowns):
            raise InvestigationReportError("unknown item belongs to a different claim")

        # Fail-closed conclusion gates (shared by builder and deserialization).
        if not self.has_sourced_evidence and (self.conclusion.is_settled or self.conclusion.is_affirmative):
            raise InvestigationReportError(f"claim {self.claim_id} has no linked sourced evidence and cannot settle")
        if self.status == "verified" and (
            self.evidence_level not in {"E3", "E4"} or gs["contradicting_group_count"] != 0
        ):
            raise InvestigationReportError("verified claim requires linked E3/E4 and zero contradicting groups")
        if self.status == "corroborated" and (
            _LEVEL_RANK.get(self.evidence_level, -1) < 2
            or gs["independent_group_count"] < 2
            or gs["contradicting_group_count"] != 0
        ):
            raise InvestigationReportError(
                "corroborated claim requires linked E2+, >=2 independent origin groups, and zero contradicting groups"
            )
        if (not self.has_sourced_evidence or not self.conclusion.is_settled) and not unknowns:
            raise InvestigationReportError(f"claim {self.claim_id} requires at least one explicit unknown item")

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id, "text": self.text, "status": self.status,
            "conclusion": self.conclusion.to_dict(), "has_evidence": self.has_evidence,
            "has_sourced_evidence": self.has_sourced_evidence, "evidence_level": self.evidence_level,
            "evidence_ids": list(self.evidence_ids), "linked_evidence_ids": list(self.linked_evidence_ids),
            "supporting_evidence_ids": list(self.supporting_evidence_ids),
            "contradicting_evidence_ids": list(self.contradicting_evidence_ids),
            "unknown_evidence_ids": list(self.unknown_evidence_ids),
            "evidences": [e.to_dict() for e in self.evidences],
            "groups": [g.to_dict() for g in self.groups], "group_summary": dict(self.group_summary),
            "snapshot_ids": list(self.snapshot_ids), "relations": [r.to_dict() for r in self.relations],
            "classifications": [c.to_dict() for c in self.classifications],
            "recovery": self.recovery.to_dict() if self.recovery is not None else None,
            "unknowns": [u.to_dict() for u in self.unknowns],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ClaimReport":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        raw_conclusion = data.get("conclusion")
        raw_recovery = data.get("recovery")
        raw_summary = data.get("group_summary")
        if not isinstance(raw_conclusion, Mapping):
            raise InvestigationReportError("conclusion must be a JSON object")
        if raw_recovery is not None and not isinstance(raw_recovery, Mapping):
            raise InvestigationReportError("recovery must be a JSON object or null")
        if not isinstance(raw_summary, Mapping):
            raise InvestigationReportError("group_summary must be a JSON object")
        try:
            return cls(
                claim_id=data["claim_id"], text=data["text"], status=data["status"],
                conclusion=ClaimConclusion.from_dict(raw_conclusion),
                has_evidence=data["has_evidence"], has_sourced_evidence=data["has_sourced_evidence"],
                evidence_level=data["evidence_level"],
                evidence_ids=_str_seq_field(data, "evidence_ids"),
                linked_evidence_ids=_str_seq_field(data, "linked_evidence_ids"),
                supporting_evidence_ids=_str_seq_field(data, "supporting_evidence_ids"),
                contradicting_evidence_ids=_str_seq_field(data, "contradicting_evidence_ids"),
                unknown_evidence_ids=_str_seq_field(data, "unknown_evidence_ids"),
                evidences=_parse_list(data, "evidences", EvidenceSummary.from_dict),
                groups=_parse_list(data, "groups", GroupSummary.from_dict),
                group_summary=dict(raw_summary), snapshot_ids=_str_seq_field(data, "snapshot_ids"),
                relations=tuple(SourceRelation.from_dict(r) for r in _require_object_list(cls.__name__, "relations", data.get("relations", ()))),
                classifications=tuple(RelationClassification.from_dict(c) for c in _require_object_list(cls.__name__, "classifications", data.get("classifications", ()))),
                recovery=RecoverySummary.from_dict(raw_recovery) if raw_recovery is not None else None,
                unknowns=_parse_list(data, "unknowns", UnknownItem.from_dict),
            )
        except KeyError as exc:
            raise InvestigationReportError(f"ClaimReport missing field {exc}") from exc
        except InvestigationContractError as exc:
            if isinstance(exc, InvestigationReportError):
                raise
            raise InvestigationReportError(f"invalid nested claim report field: {exc}") from exc


@dataclass(frozen=True, slots=True)
class ReportSummary:
    """Deterministic rollup of claim dispositions, unknowns, and I4 group counts."""

    total_claims: int
    verified: int
    corroborated: int
    refuted: int
    unresolved: int
    unverified: int
    affirmative_conclusions: int
    claims_with_unknowns: int
    total_unknowns: int
    evidence_count: int
    snapshot_count: int
    article_count: int
    independent_group_count: int
    origin_group_count: int
    same_origin_copy_count: int
    contradicting_group_count: int
    unknown_group_count: int

    FIELDS: ClassVar[frozenset[str]] = frozenset({
        "total_claims", "verified", "corroborated", "refuted", "unresolved",
        "unverified", "affirmative_conclusions", "claims_with_unknowns",
        "total_unknowns", "evidence_count", "snapshot_count", "article_count",
        "independent_group_count", "origin_group_count", "same_origin_copy_count",
        "contradicting_group_count", "unknown_group_count",
    })

    def __post_init__(self) -> None:
        for name in sorted(self.FIELDS):
            _check_count(name, getattr(self, name))
        if self.verified + self.corroborated + self.refuted + self.unresolved + self.unverified != self.total_claims:
            raise InvestigationReportError("claim status counts must sum to total_claims")
        if self.affirmative_conclusions != self.verified + self.corroborated:
            raise InvestigationReportError("affirmative_conclusions must equal verified + corroborated")
        if self.claims_with_unknowns > self.total_claims:
            raise InvestigationReportError("claims_with_unknowns cannot exceed total_claims")
        if self.article_count != self.snapshot_count:
            raise InvestigationReportError("article_count must equal snapshot_count")
        if self.independent_group_count + self.contradicting_group_count + self.unknown_group_count != self.origin_group_count:
            raise InvestigationReportError("group role counts must sum to origin_group_count")
        if self.same_origin_copy_count != max(0, self.article_count - self.origin_group_count):
            raise InvestigationReportError("same_origin_copy_count must equal article_count - origin_group_count")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ReportSummary":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        try:
            return cls(**{name: data[name] for name in sorted(cls.FIELDS)})
        except KeyError as exc:
            raise InvestigationReportError(f"ReportSummary missing field {exc}") from exc


@dataclass(frozen=True, slots=True)
class InvestigationReportDocument:
    """Assembled I5 Investigation Report (canonical JSON + fixed Markdown).

    Claims, evidences, groups, relations, and unknowns are canonically ordered
    so identical logical inputs produce byte-identical JSON regardless of input
    collection order.  ``as_of`` is recorded verbatim from the caller.
    """

    report_id: str
    investigation_id: str
    as_of: str
    generated_at: str
    request: InvestigationRequest
    summary: ReportSummary
    claims: tuple[ClaimReport, ...]
    timeline: tuple[SourceTimelineEntry, ...]
    groups: tuple[GroupSummary, ...]
    explicit_relations: tuple[SourceRelation, ...]
    effective_relations: tuple[SourceRelation, ...]
    classifications: tuple[RelationClassification, ...]
    unknowns: tuple[UnknownItem, ...]
    artifact_digests: tuple[str, ...] = ()
    schema: str = REPORT_SCHEMA

    FIELDS: ClassVar[frozenset[str]] = frozenset({
        "schema", "report_id", "investigation_id", "as_of", "generated_at",
        "request", "summary", "claims", "timeline", "groups",
        "explicit_relations", "effective_relations", "classifications",
        "unknowns", "artifact_digests",
    })

    def __post_init__(self) -> None:
        if self.schema != REPORT_SCHEMA:
            raise InvestigationReportError(f"schema must be {REPORT_SCHEMA!r}")
        _check_id("report_id", self.report_id)
        _check_id("investigation_id", self.investigation_id)
        _check_iso("as_of", self.as_of)
        _check_iso("generated_at", self.generated_at)
        if not isinstance(self.request, InvestigationRequest):
            raise InvestigationReportError("request must be an InvestigationRequest")
        if not isinstance(self.summary, ReportSummary):
            raise InvestigationReportError("summary must be a ReportSummary")
        for name, item_type in (
            ("claims", ClaimReport), ("timeline", SourceTimelineEntry), ("groups", GroupSummary),
            ("explicit_relations", SourceRelation), ("effective_relations", SourceRelation),
            ("classifications", RelationClassification), ("unknowns", UnknownItem),
        ):
            object.__setattr__(self, name, _check_sequence(name, getattr(self, name), item_type))
        claims, timeline, groups = self.claims, self.timeline, self.groups
        explicit, effective = self.explicit_relations, self.effective_relations
        digests = _check_sequence("artifact_digests", self.artifact_digests, str)
        if any(not _SHA256.match(d) for d in digests) or len(set(digests)) != len(digests):
            raise InvestigationReportError("artifact_digests must be unique sha256:<64 hex> digests")
        object.__setattr__(self, "artifact_digests", tuple(sorted(digests)))

        claim_ids = [c.claim_id for c in claims]
        if len(set(claim_ids)) != len(claim_ids) or claim_ids != sorted(claim_ids):
            raise InvestigationReportError("claims must have unique claim_ids sorted by claim_id")
        snap_ids = [t.snapshot_id for t in timeline]
        if len(set(snap_ids)) != len(snap_ids):
            raise InvestigationReportError("duplicate snapshot_id in timeline")
        if [t.sort_key for t in timeline] != sorted(t.sort_key for t in timeline):
            raise InvestigationReportError("timeline must be sorted by (captured_at, archived_at, retrieved_at, snapshot_id)")
        if [g.group_id for g in groups] != sorted(g.group_id for g in groups) or len({g.group_id for g in groups}) != len(groups):
            raise InvestigationReportError("groups must have unique group_ids sorted by group_id")
        for rels in (explicit, effective):
            if [r.relation_id for r in rels] != sorted(r.relation_id for r in rels) or len({r.relation_id for r in rels}) != len(rels):
                raise InvestigationReportError("relations must have unique relation_ids sorted by relation_id")
        if [ (c.from_snapshot, c.to_snapshot) for c in self.classifications ] != sorted(
            (c.from_snapshot, c.to_snapshot) for c in self.classifications
        ):
            raise InvestigationReportError("classifications must be sorted by (from_snapshot, to_snapshot)")
        if list(self.unknowns) != sorted(self.unknowns, key=lambda u: (u.claim_id, UNKNOWN_REASONS.index(u.reason), u.detail)):
            raise InvestigationReportError("unknowns must be sorted by (claim_id, reason, detail)")
        if any(u.claim_id not in set(claim_ids) for u in self.unknowns):
            raise InvestigationReportError("unknown item references unknown claim_id")

        counts = {status: sum(1 for c in claims if c.status == status) for status in CLAIM_STATUSES}
        if (
            self.summary.total_claims != len(claims)
            or any(getattr(self.summary, status) != counts[status] for status in CLAIM_STATUSES)
            or self.summary.evidence_count != sum(len(c.evidences) for c in claims)
            or self.summary.snapshot_count != len(timeline)
            or self.summary.total_unknowns != len(self.unknowns)
            or self.summary.claims_with_unknowns != sum(1 for c in claims if c.unknowns)
            or tuple(u for c in claims for u in c.unknowns) != self.unknowns
        ):
            raise InvestigationReportError("summary or flattened unknowns do not match claims/timeline")
        role_counts = {role: sum(1 for g in groups if g.role == role) for role in GROUP_ROLES}
        if (
            self.summary.origin_group_count != len(groups)
            or self.summary.independent_group_count != role_counts["corroborating"]
            or self.summary.contradicting_group_count != role_counts["contradicting"]
            or self.summary.unknown_group_count != role_counts["unknown"]
        ):
            raise InvestigationReportError("summary group counts do not match report groups")
        # Construction, from_dict, and to_canonical_bytes share one symmetric budget.
        _encode_canonical(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema, "report_id": self.report_id,
            "investigation_id": self.investigation_id, "as_of": self.as_of,
            "generated_at": self.generated_at, "request": self.request.to_dict(),
            "summary": self.summary.to_dict(), "claims": [c.to_dict() for c in self.claims],
            "timeline": [t.to_dict() for t in self.timeline], "groups": [g.to_dict() for g in self.groups],
            "explicit_relations": [r.to_dict() for r in self.explicit_relations],
            "effective_relations": [r.to_dict() for r in self.effective_relations],
            "classifications": [c.to_dict() for c in self.classifications],
            "unknowns": [u.to_dict() for u in self.unknowns],
            "artifact_digests": list(self.artifact_digests),
        }

    def to_canonical_bytes(self) -> bytes:
        """Canonical JSON bytes under the shared 500k-node / depth-24 / 4 MiB budget."""
        return _encode_canonical(self.to_dict())

    def to_markdown(self) -> str:
        """Render the fixed-layout Markdown report (pure, deterministic)."""
        from trustforge.investigation_report_render import render_markdown

        return render_markdown(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "InvestigationReportDocument":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        raw_request, raw_summary = data.get("request"), data.get("summary")
        if not isinstance(raw_request, Mapping):
            raise InvestigationReportError("request must be a JSON object")
        if not isinstance(raw_summary, Mapping):
            raise InvestigationReportError("summary must be a JSON object")
        try:
            return cls(
                schema=data.get("schema", REPORT_SCHEMA), report_id=data["report_id"],
                investigation_id=data["investigation_id"], as_of=data["as_of"],
                generated_at=data["generated_at"], request=InvestigationRequest.from_dict(raw_request),
                summary=ReportSummary.from_dict(raw_summary),
                claims=_parse_list(data, "claims", ClaimReport.from_dict),
                timeline=_parse_list(data, "timeline", SourceTimelineEntry.from_dict),
                groups=_parse_list(data, "groups", GroupSummary.from_dict),
                explicit_relations=tuple(SourceRelation.from_dict(r) for r in _require_object_list(cls.__name__, "explicit_relations", data.get("explicit_relations", ()))),
                effective_relations=tuple(SourceRelation.from_dict(r) for r in _require_object_list(cls.__name__, "effective_relations", data.get("effective_relations", ()))),
                classifications=tuple(RelationClassification.from_dict(c) for c in _require_object_list(cls.__name__, "classifications", data.get("classifications", ()))),
                unknowns=_parse_list(data, "unknowns", UnknownItem.from_dict),
                artifact_digests=_str_seq_field(data, "artifact_digests"),
            )
        except KeyError as exc:
            raise InvestigationReportError(f"InvestigationReportDocument missing field {exc}") from exc
        except InvestigationContractError as exc:
            if isinstance(exc, InvestigationReportError):
                raise
            raise InvestigationReportError(f"invalid nested report document field: {exc}") from exc

    @classmethod
    def from_canonical_bytes(cls, payload: bytes) -> "InvestigationReportDocument":
        if not isinstance(payload, bytes) or len(payload) > MAX_REPORT_PAYLOAD_BYTES:
            raise InvestigationReportError("report payload exceeds size limit")
        try:
            data = json.loads(
                payload.decode("utf-8"),
                object_pairs_hook=_reject_duplicate_keys,
                parse_constant=_reject_non_finite,
            )
        except InvestigationReportError:
            raise
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise InvestigationReportError(f"report payload is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise InvestigationReportError("report payload must be a JSON object")
        _validate_report_json(data, seen=set(), nodes=[0], depth=0)
        return cls.from_dict(data)


__all__ = [
    "GROUP_SUMMARY_KEYS",
    "MAX_REPORT_NODES",
    "MAX_REPORT_PAYLOAD_BYTES",
    "REPORT_SCHEMA",
    "STANCES",
    "TIMELINE_AVAILABILITY",
    "UNKNOWN_REASONS",
    "AttemptSummary",
    "ClaimConclusion",
    "ClaimReport",
    "EvidenceSummary",
    "FailureSummary",
    "GroupSummary",
    "InvestigationReportDocument",
    "InvestigationReportError",
    "RecoverySummary",
    "ReportSummary",
    "SourceTimelineEntry",
    "UnknownItem",
]
