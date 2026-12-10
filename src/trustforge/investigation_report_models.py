"""Investigation Mode I5 report DTOs, invariants, and canonical codec (#1462).

Pure data shapes and validation boundary for :mod:`trustforge.investigation_report`.
No IO, network, randomness, or wall-clock reads.  Canonical JSON encoding and
decoding share ``MAX_REPORT_PAYLOAD_BYTES`` (4 MiB) fail-closed so every
serialized report document is guaranteed to deserialize.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, ClassVar, Iterable, Mapping, Sequence

from trustforge.investigation_contract import (
    CLAIM_STATUSES,
    EVIDENCE_LEVELS,
    EVIDENCE_LEVEL_DESCRIPTIONS,
    SNAPSHOT_KINDS,
    SOURCE_INDEPENDENCE,
    InvestigationContractError,
    InvestigationRequest,
    SourceRelation,
    canonical_json_bytes,
)
from trustforge.investigation_fixtures import FIXTURE_CATEGORIES, SourceFixture
from trustforge.investigation_recovery import (
    ATTEMPT_AVAILABILITY,
    ATTEMPT_OUTCOMES,
    RECOVERY_RUNGS,
    REPRODUCTION_RUNG,
    ClaimRecoveryResult,
    RecoveryAttempt,
    RecoveryFailure,
)
from trustforge.investigation_relations import (
    GROUP_ROLES,
    RELATION_KINDS,
    RelationClassification,
)

REPORT_SCHEMA = "trustforge.investigation.report/v1"

STANCES: tuple[str, ...] = ("supporting", "contradicting", "unknown")

UNKNOWN_REASONS: tuple[str, ...] = (
    "no_evidence",
    "no_captured_source",
    "insufficient_evidence",
    "unresolved_contradiction",
    "unresolved_source",
    "unknown_relation",
    "mixed_stance",
)

TIMELINE_AVAILABILITY: tuple[str, ...] = (*ATTEMPT_AVAILABILITY, "unknown")

MAX_REPORT_PAYLOAD_BYTES = 4_194_304
_MAX_COLLECTION_ITEMS = 10_000
_MAX_TEXT = 4096

_LEVEL_RANK: Mapping[str, int] = {level: rank for rank, level in enumerate(EVIDENCE_LEVELS)}


class InvestigationReportError(InvestigationContractError):
    """An I5 report input, scope, or derived invariant is invalid."""


# ---------------------------------------------------------------------------
# Pure validators (offline, self-contained; no clock / IO)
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
        raise InvestigationReportError(
            f"{name} must use YYYY-MM-DDTHH:MM:SSZ, got {value!r}"
        )
    digits = value[:4] + value[5:7] + value[8:10] + value[11:13] + value[14:16] + value[17:19]
    if not (
        digits.isascii()
        and digits.isdigit()
        and value[4] == "-"
        and value[7] == "-"
        and value[10] == "T"
        and value[13] == ":"
        and value[16] == ":"
        and value[19] == "Z"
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


def _parse_list(data: Mapping[str, Any], field_name: str, parser: Any) -> tuple[Any, ...]:
    return tuple(parser(item) for item in _require_object_list("payload", field_name, data[field_name]))


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InvestigationReportError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _reject_non_finite(value: str) -> Any:
    raise InvestigationReportError(f"non-finite JSON number is not allowed: {value}")


def _stance_for_roles(roles: Sequence[str]) -> str:
    if not roles:
        return "unknown"
    role_set = set(roles)
    if role_set == {"corroborating"}:
        return "supporting"
    if role_set == {"contradicting"}:
        return "contradicting"
    return "unknown"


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

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "rung", "retrieval_method", "failure_reason", "availability", "fixture_id",
            "provider", "error_type", "http_status", "detail",
        }
    )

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
        return cls(
            rung=failure.rung,
            retrieval_method=failure.retrieval_method,
            failure_reason=failure.failure_reason,
            availability=failure.availability,
            fixture_id=failure.fixture_id,
            provider=failure.provider,
            error_type=failure.error_type,
            http_status=failure.http_status,
            detail=failure.detail,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "FailureSummary":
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
            raise InvestigationReportError(f"FailureSummary missing field {exc}") from exc


@dataclass(frozen=True, slots=True)
class AttemptSummary:
    """Serializable projection of an I3 :class:`RecoveryAttempt`.

    ``requested_url`` and ``retrieved_at`` are enriched from I2 fixtures when
    supplied; ``snapshot_id`` may reference a deduplicated same-origin capture
    that is not cited by the claim's evidence.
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

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "rung", "outcome", "availability", "retrieval_method", "fixture_id",
            "snapshot_id", "evidence_id", "evidence_level", "http_status",
            "failure_reason", "is_original_source", "detail", "requested_url",
            "retrieved_at", "failures",
        }
    )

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
        return cls(
            rung=attempt.rung,
            outcome=attempt.outcome,
            availability=attempt.availability,
            retrieval_method=attempt.retrieval_method,
            fixture_id=attempt.fixture_id,
            snapshot_id=attempt.snapshot_id,
            evidence_id=attempt.evidence_id,
            evidence_level=attempt.evidence_level,
            http_status=attempt.http_status,
            failure_reason=attempt.failure_reason,
            is_original_source=attempt.is_original_source,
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
                rung=data["rung"],
                outcome=data["outcome"],
                availability=data["availability"],
                retrieval_method=data["retrieval_method"],
                fixture_id=data.get("fixture_id", ""),
                snapshot_id=data.get("snapshot_id", ""),
                evidence_id=data.get("evidence_id", ""),
                evidence_level=data.get("evidence_level", ""),
                http_status=data.get("http_status"),
                failure_reason=data.get("failure_reason", ""),
                is_original_source=data.get("is_original_source", False),
                detail=data.get("detail", ""),
                requested_url=data.get("requested_url", ""),
                retrieved_at=data.get("retrieved_at", ""),
                failures=tuple(FailureSummary.from_dict(f) for f in raw_failures),
            )
        except KeyError as exc:
            raise InvestigationReportError(f"AttemptSummary missing field {exc}") from exc


@dataclass(frozen=True, slots=True)
class RecoverySummary:
    """Per-claim I3 ladder disposition, attempts, and structured failures."""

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
        if isinstance(self.target_urls, (str, bytes)) or not isinstance(self.target_urls, (list, tuple)):
            raise InvestigationReportError("target_urls must be a sequence of strings")
        for url in self.target_urls:
            _check_text("target_urls entry", url)
        object.__setattr__(self, "target_urls", tuple(sorted(set(self.target_urls))))
        attempts = _check_sequence("attempts", self.attempts, AttemptSummary)
        failures = _check_sequence("failures", self.failures, FailureSummary)
        object.__setattr__(self, "attempts", attempts)
        object.__setattr__(self, "failures", failures)
        if tuple(f for a in attempts for f in a.failures) != failures:
            raise InvestigationReportError("recovery failures must equal flattened attempt failures")

    @classmethod
    def from_result(
        cls, result: ClaimRecoveryResult, fixture_by_id: Mapping[str, SourceFixture]
    ) -> "RecoverySummary":
        attempts = tuple(
            AttemptSummary.from_attempt(a, fixture_by_id.get(a.fixture_id))
            for a in result.attempts
        )
        return cls(
            settled_rung=result.settled_rung,
            evidence_level=result.evidence_level,
            is_original_source=result.is_original_source,
            target_urls=result.target_urls,
            attempts=attempts,
            failures=tuple(f for a in attempts for f in a.failures),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "settled_rung": self.settled_rung,
            "evidence_level": self.evidence_level,
            "is_original_source": self.is_original_source,
            "target_urls": list(self.target_urls),
            "attempts": [a.to_dict() for a in self.attempts],
            "failures": [f.to_dict() for f in self.failures],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RecoverySummary":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        raw_urls = data.get("target_urls", ())
        if isinstance(raw_urls, (str, bytes)) or not isinstance(raw_urls, (list, tuple)):
            raise InvestigationReportError("target_urls must be a list of strings")
        try:
            return cls(
                settled_rung=data["settled_rung"],
                evidence_level=data["evidence_level"],
                is_original_source=data["is_original_source"],
                target_urls=tuple(raw_urls),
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

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "evidence_id", "claim_id", "level", "level_description", "independence",
            "stance", "is_linked", "is_sourced", "is_original_source", "snapshot_ids",
            "group_ids", "group_roles", "reproduced_from", "note", "attempts",
        }
    )

    def __post_init__(self) -> None:
        _check_id("evidence_id", self.evidence_id)
        _check_id("claim_id", self.claim_id)
        _check_choice("level", self.level, EVIDENCE_LEVELS)
        if self.level_description != EVIDENCE_LEVEL_DESCRIPTIONS[self.level]:
            raise InvestigationReportError(
                f"level_description does not match EVIDENCE_LEVEL_DESCRIPTIONS[{self.level!r}]"
            )
        _check_choice("independence", self.independence, SOURCE_INDEPENDENCE)
        _check_choice("stance", self.stance, STANCES)
        for name in ("is_linked", "is_sourced", "is_original_source"):
            if not isinstance(getattr(self, name), bool):
                raise InvestigationReportError(f"{name} must be a bool")
        for name in ("snapshot_ids", "group_ids", "group_roles"):
            value = getattr(self, name)
            if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
                raise InvestigationReportError(f"{name} must be a sequence of strings")
            object.__setattr__(self, name, tuple(value))
        for sid in self.snapshot_ids:
            _check_id("snapshot_ids entry", sid)
        for gid in self.group_ids:
            _check_id("group_ids entry", gid)
        for role in self.group_roles:
            _check_choice("group_roles entry", role, GROUP_ROLES)
        if len(set(self.group_ids)) != len(self.group_ids):
            raise InvestigationReportError("group_ids contains duplicates")
        if len(set(self.group_roles)) != len(self.group_roles):
            raise InvestigationReportError("group_roles contains duplicates")
        if self.is_sourced != bool(self.snapshot_ids):
            raise InvestigationReportError("is_sourced must equal bool(snapshot_ids)")
        if self.level == "E0" and self.snapshot_ids:
            raise InvestigationReportError("E0 evidence must not cite snapshots")
        if self.level != "E0" and not self.snapshot_ids:
            raise InvestigationReportError(f"{self.level} evidence must cite at least one snapshot")
        if self.is_original_source and (self.level != "E3" or len(self.snapshot_ids) != 1):
            raise InvestigationReportError(
                "is_original_source=True requires standalone E3 evidence on one live snapshot"
            )
        expected_stance = _stance_for_roles(self.group_roles)
        if self.stance != expected_stance:
            raise InvestigationReportError(
                f"stance {self.stance!r} does not match group_roles {self.group_roles!r}"
            )
        _check_text("reproduced_from", self.reproduced_from, allow_empty=True)
        _check_text("note", self.note, allow_empty=True)
        attempts = _check_sequence("attempts", self.attempts, AttemptSummary)
        object.__setattr__(self, "attempts", attempts)
        if any(a.evidence_id != self.evidence_id for a in attempts):
            raise InvestigationReportError("evidence attempts must reference this evidence_id")

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "claim_id": self.claim_id,
            "level": self.level,
            "level_description": self.level_description,
            "independence": self.independence,
            "stance": self.stance,
            "is_linked": self.is_linked,
            "is_sourced": self.is_sourced,
            "is_original_source": self.is_original_source,
            "snapshot_ids": list(self.snapshot_ids),
            "group_ids": list(self.group_ids),
            "group_roles": list(self.group_roles),
            "reproduced_from": self.reproduced_from,
            "note": self.note,
            "attempts": [a.to_dict() for a in self.attempts],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "EvidenceSummary":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        seqs: dict[str, tuple[str, ...]] = {}
        for name in ("snapshot_ids", "group_ids", "group_roles"):
            raw = data.get(name, ())
            if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
                raise InvestigationReportError(f"{name} must be a list of strings")
            seqs[name] = tuple(raw)
        try:
            return cls(
                evidence_id=data["evidence_id"],
                claim_id=data["claim_id"],
                level=data["level"],
                level_description=data["level_description"],
                independence=data["independence"],
                stance=data["stance"],
                is_linked=data["is_linked"],
                is_sourced=data["is_sourced"],
                is_original_source=data["is_original_source"],
                snapshot_ids=seqs["snapshot_ids"],
                group_ids=seqs["group_ids"],
                group_roles=seqs["group_roles"],
                reproduced_from=data.get("reproduced_from", ""),
                note=data.get("note", ""),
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

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "group_id", "anchor_snapshot_id", "snapshot_ids", "canonical_urls",
            "member_kinds", "role", "evidence_ids", "article_count",
        }
    )

    def __post_init__(self) -> None:
        _check_id("group_id", self.group_id)
        _check_id("anchor_snapshot_id", self.anchor_snapshot_id)
        for name in ("snapshot_ids", "canonical_urls", "member_kinds", "evidence_ids"):
            value = getattr(self, name)
            if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
                raise InvestigationReportError(f"{name} must be a sequence of strings")
            if name == "snapshot_ids" and not value:
                raise InvestigationReportError("snapshot_ids must not be empty")
            object.__setattr__(self, name, tuple(value))
        if self.anchor_snapshot_id not in self.snapshot_ids:
            raise InvestigationReportError("anchor_snapshot_id must belong to snapshot_ids")
        for kind in self.member_kinds:
            _check_choice("member_kinds entry", kind, RELATION_KINDS)
        _check_choice("role", self.role, GROUP_ROLES)
        for eid in self.evidence_ids:
            _check_id("evidence_ids entry", eid)

    @property
    def article_count(self) -> int:
        return len(self.snapshot_ids)

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "anchor_snapshot_id": self.anchor_snapshot_id,
            "snapshot_ids": list(self.snapshot_ids),
            "canonical_urls": list(self.canonical_urls),
            "member_kinds": list(self.member_kinds),
            "role": self.role,
            "evidence_ids": list(self.evidence_ids),
            "article_count": self.article_count,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "GroupSummary":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        if "article_count" in data:
            _check_count("article_count", data["article_count"])
        seqs: dict[str, tuple[str, ...]] = {}
        for name in ("snapshot_ids", "canonical_urls", "member_kinds", "evidence_ids"):
            raw = data.get(name, ())
            if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
                raise InvestigationReportError(f"{name} must be a list of strings")
            seqs[name] = tuple(raw)
        try:
            group = cls(
                group_id=data["group_id"],
                anchor_snapshot_id=data["anchor_snapshot_id"],
                snapshot_ids=seqs["snapshot_ids"],
                canonical_urls=seqs["canonical_urls"],
                member_kinds=seqs["member_kinds"],
                role=data.get("role", "unknown"),
                evidence_ids=seqs["evidence_ids"],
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

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"status", "headline", "detail", "is_settled", "is_affirmative"}
    )

    def __post_init__(self) -> None:
        _check_choice("status", self.status, CLAIM_STATUSES)
        _check_text("headline", self.headline)
        _check_text("detail", self.detail)
        if not isinstance(self.is_settled, bool) or not isinstance(self.is_affirmative, bool):
            raise InvestigationReportError("is_settled and is_affirmative must be bools")
        settled = self.status in {"corroborated", "verified", "refuted"}
        affirmative = self.status in {"corroborated", "verified"}
        if self.is_settled != settled or self.is_affirmative != affirmative:
            raise InvestigationReportError(
                "is_settled/is_affirmative must match the I1 claim status semantics"
            )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ClaimConclusion":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        try:
            return cls(
                status=data["status"],
                headline=data["headline"],
                detail=data["detail"],
                is_settled=data["is_settled"],
                is_affirmative=data["is_affirmative"],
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
        if isinstance(self.evidence_ids, (str, bytes)) or not isinstance(
            self.evidence_ids, (list, tuple)
        ):
            raise InvestigationReportError("evidence_ids must be a sequence of strings")
        for eid in self.evidence_ids:
            _check_id("evidence_ids entry", eid)
        object.__setattr__(self, "evidence_ids", tuple(sorted(set(self.evidence_ids))))

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "reason": self.reason,
            "detail": self.detail,
            "evidence_ids": list(self.evidence_ids),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "UnknownItem":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        raw = data.get("evidence_ids", ())
        if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
            raise InvestigationReportError("evidence_ids must be a list of strings")
        try:
            return cls(
                claim_id=data["claim_id"],
                reason=data["reason"],
                detail=data["detail"],
                evidence_ids=tuple(raw),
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

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "snapshot_id", "source_id", "uri", "kind", "captured_at", "retrieved_at",
            "content_hash", "group_id", "canonical_url", "archived_at", "category",
            "availability", "retrieval_method", "http_status", "is_original_source",
            "excerpt", "claim_ids", "evidence_ids",
        }
    )

    def __post_init__(self) -> None:
        for name in ("snapshot_id", "source_id", "group_id"):
            _check_id(name, getattr(self, name))
        _check_text("uri", self.uri)
        _check_text("canonical_url", self.canonical_url, allow_empty=True)
        _check_choice("kind", self.kind, SNAPSHOT_KINDS)
        _check_iso("captured_at", self.captured_at)
        _check_iso("retrieved_at", self.retrieved_at)
        _check_iso("archived_at", self.archived_at, allow_empty=True)
        if self.archived_at and self.archived_at > self.retrieved_at:
            raise InvestigationReportError("archived_at must not be after retrieved_at")
        _check_text("content_hash", self.content_hash)
        _check_choice("category", self.category, (*FIXTURE_CATEGORIES, "unknown"))
        _check_choice("availability", self.availability, TIMELINE_AVAILABILITY)
        _check_text("retrieval_method", self.retrieval_method, allow_empty=True)
        _check_http_status("http_status", self.http_status)
        if not isinstance(self.is_original_source, bool):
            raise InvestigationReportError("is_original_source must be a bool")
        if self.is_original_source and self.category not in {"live_original", "unknown"}:
            raise InvestigationReportError(
                f"is_original_source=True is incompatible with category {self.category!r}"
            )
        _check_text("excerpt", self.excerpt, allow_empty=True)
        for name in ("claim_ids", "evidence_ids"):
            value = getattr(self, name)
            if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
                raise InvestigationReportError(f"{name} must be a sequence of strings")
            object.__setattr__(self, name, tuple(value))
        for cid in self.claim_ids:
            _check_id("claim_ids entry", cid)
        for eid in self.evidence_ids:
            _check_id("evidence_ids entry", eid)

    @property
    def sort_key(self) -> tuple[str, str, str, str]:
        return (self.captured_at, self.archived_at, self.retrieved_at, self.snapshot_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "source_id": self.source_id,
            "uri": self.uri,
            "kind": self.kind,
            "captured_at": self.captured_at,
            "retrieved_at": self.retrieved_at,
            "content_hash": self.content_hash,
            "group_id": self.group_id,
            "canonical_url": self.canonical_url,
            "archived_at": self.archived_at,
            "category": self.category,
            "availability": self.availability,
            "retrieval_method": self.retrieval_method,
            "http_status": self.http_status,
            "is_original_source": self.is_original_source,
            "excerpt": self.excerpt,
            "claim_ids": list(self.claim_ids),
            "evidence_ids": list(self.evidence_ids),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SourceTimelineEntry":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        seqs: dict[str, tuple[str, ...]] = {}
        for name in ("claim_ids", "evidence_ids"):
            raw = data.get(name, ())
            if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
                raise InvestigationReportError(f"{name} must be a list of strings")
            seqs[name] = tuple(raw)
        try:
            return cls(
                snapshot_id=data["snapshot_id"],
                source_id=data["source_id"],
                uri=data["uri"],
                kind=data["kind"],
                captured_at=data["captured_at"],
                retrieved_at=data["retrieved_at"],
                content_hash=data["content_hash"],
                group_id=data["group_id"],
                canonical_url=data.get("canonical_url", ""),
                archived_at=data.get("archived_at", ""),
                category=data.get("category", "unknown"),
                availability=data.get("availability", "unknown"),
                retrieval_method=data.get("retrieval_method", ""),
                http_status=data.get("http_status"),
                is_original_source=data.get("is_original_source", False),
                excerpt=data.get("excerpt", ""),
                claim_ids=seqs["claim_ids"],
                evidence_ids=seqs["evidence_ids"],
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

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "claim_id", "text", "status", "conclusion", "has_evidence",
            "has_sourced_evidence", "evidence_level", "evidence_ids",
            "linked_evidence_ids", "supporting_evidence_ids",
            "contradicting_evidence_ids", "unknown_evidence_ids", "evidences",
            "groups", "group_summary", "snapshot_ids", "relations",
            "classifications", "recovery", "unknowns",
        }
    )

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
            value = getattr(self, name)
            if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
                raise InvestigationReportError(f"{name} must be a sequence of strings")
            object.__setattr__(self, name, tuple(value))
        evidences = _check_sequence("evidences", self.evidences, EvidenceSummary)
        groups = _check_sequence("groups", self.groups, GroupSummary)
        relations = _check_sequence("relations", self.relations, SourceRelation)
        classifications = _check_sequence("classifications", self.classifications, RelationClassification)
        unknowns = _check_sequence("unknowns", self.unknowns, UnknownItem)
        object.__setattr__(self, "evidences", evidences)
        object.__setattr__(self, "groups", groups)
        object.__setattr__(self, "relations", relations)
        object.__setattr__(self, "classifications", classifications)
        object.__setattr__(self, "unknowns", unknowns)
        if self.recovery is not None and not isinstance(self.recovery, RecoverySummary):
            raise InvestigationReportError("recovery must be a RecoverySummary or None")
        if not isinstance(self.group_summary, Mapping):
            raise InvestigationReportError("group_summary must be a mapping of counts")
        summary_copy = {str(k): _check_count(f"group_summary.{k}", v) for k, v in self.group_summary.items()}
        object.__setattr__(self, "group_summary", summary_copy)

        if self.has_evidence != bool(evidences):
            raise InvestigationReportError("has_evidence must equal bool(evidences)")
        if self.has_sourced_evidence != any(e.is_sourced and e.is_linked for e in evidences):
            raise InvestigationReportError("has_sourced_evidence must reflect linked sourced evidence")
        if tuple(sorted(e.evidence_id for e in evidences)) != tuple(sorted(self.evidence_ids)):
            raise InvestigationReportError("evidence_ids must match owned evidences")
        linked = {e.evidence_id for e in evidences if e.is_linked}
        if linked != set(self.linked_evidence_ids):
            raise InvestigationReportError("linked_evidence_ids must match is_linked evidence")
        for bucket, stance in (
            (self.supporting_evidence_ids, "supporting"),
            (self.contradicting_evidence_ids, "contradicting"),
            (self.unknown_evidence_ids, "unknown"),
        ):
            if set(bucket) != {e.evidence_id for e in evidences if e.stance == stance}:
                raise InvestigationReportError(f"{stance}_evidence_ids does not match evidence stances")
        expected_level = (
            max((e.level for e in evidences if e.is_linked), key=lambda lvl: _LEVEL_RANK[lvl])
            if linked
            else ""
        )
        if self.evidence_level != expected_level:
            raise InvestigationReportError("evidence_level must equal highest linked evidence level")
        cited = {sid for e in evidences for sid in e.snapshot_ids}
        if set(self.snapshot_ids) != cited:
            raise InvestigationReportError("snapshot_ids must cover all cited evidence snapshots")
        if any(u.claim_id != self.claim_id for u in unknowns):
            raise InvestigationReportError("unknown item belongs to a different claim")
        # Fail-closed gate: no sourced linked evidence -> never settled/affirmative,
        # and every non-settled or unsourced claim must list explicit unknowns.
        if not self.has_sourced_evidence and (self.conclusion.is_settled or self.conclusion.is_affirmative):
            raise InvestigationReportError(
                f"claim {self.claim_id} has no linked sourced evidence and cannot emit a settled conclusion"
            )
        if (not self.has_sourced_evidence or not self.conclusion.is_settled) and not unknowns:
            raise InvestigationReportError(
                f"claim {self.claim_id} requires at least one explicit unknown item"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "text": self.text,
            "status": self.status,
            "conclusion": self.conclusion.to_dict(),
            "has_evidence": self.has_evidence,
            "has_sourced_evidence": self.has_sourced_evidence,
            "evidence_level": self.evidence_level,
            "evidence_ids": list(self.evidence_ids),
            "linked_evidence_ids": list(self.linked_evidence_ids),
            "supporting_evidence_ids": list(self.supporting_evidence_ids),
            "contradicting_evidence_ids": list(self.contradicting_evidence_ids),
            "unknown_evidence_ids": list(self.unknown_evidence_ids),
            "evidences": [e.to_dict() for e in self.evidences],
            "groups": [g.to_dict() for g in self.groups],
            "group_summary": dict(self.group_summary),
            "snapshot_ids": list(self.snapshot_ids),
            "relations": [r.to_dict() for r in self.relations],
            "classifications": [c.to_dict() for c in self.classifications],
            "recovery": self.recovery.to_dict() if self.recovery is not None else None,
            "unknowns": [u.to_dict() for u in self.unknowns],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ClaimReport":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        raw_conclusion = data.get("conclusion")
        if not isinstance(raw_conclusion, Mapping):
            raise InvestigationReportError("conclusion must be a JSON object")
        raw_recovery = data.get("recovery")
        if raw_recovery is not None and not isinstance(raw_recovery, Mapping):
            raise InvestigationReportError("recovery must be a JSON object or null")
        raw_summary = data.get("group_summary")
        if not isinstance(raw_summary, Mapping):
            raise InvestigationReportError("group_summary must be a JSON object")
        seqs: dict[str, tuple[str, ...]] = {}
        for name in (
            "evidence_ids", "linked_evidence_ids", "supporting_evidence_ids",
            "contradicting_evidence_ids", "unknown_evidence_ids", "snapshot_ids",
        ):
            raw = data.get(name, ())
            if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
                raise InvestigationReportError(f"{name} must be a list of strings")
            seqs[name] = tuple(raw)
        try:
            return cls(
                claim_id=data["claim_id"],
                text=data["text"],
                status=data["status"],
                conclusion=ClaimConclusion.from_dict(raw_conclusion),
                has_evidence=data["has_evidence"],
                has_sourced_evidence=data["has_sourced_evidence"],
                evidence_level=data["evidence_level"],
                evidence_ids=seqs["evidence_ids"],
                linked_evidence_ids=seqs["linked_evidence_ids"],
                supporting_evidence_ids=seqs["supporting_evidence_ids"],
                contradicting_evidence_ids=seqs["contradicting_evidence_ids"],
                unknown_evidence_ids=seqs["unknown_evidence_ids"],
                evidences=_parse_list(data, "evidences", EvidenceSummary.from_dict),
                groups=_parse_list(data, "groups", GroupSummary.from_dict),
                group_summary=dict(raw_summary),
                snapshot_ids=seqs["snapshot_ids"],
                relations=tuple(
                    SourceRelation.from_dict(r)
                    for r in _require_object_list(cls.__name__, "relations", data.get("relations", ()))
                ),
                classifications=tuple(
                    RelationClassification.from_dict(c)
                    for c in _require_object_list(
                        cls.__name__, "classifications", data.get("classifications", ())
                    )
                ),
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

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "total_claims", "verified", "corroborated", "refuted", "unresolved",
            "unverified", "affirmative_conclusions", "claims_with_unknowns",
            "total_unknowns", "evidence_count", "snapshot_count", "article_count",
            "independent_group_count", "origin_group_count", "same_origin_copy_count",
            "contradicting_group_count", "unknown_group_count",
        }
    )

    def __post_init__(self) -> None:
        for name in self.FIELDS:
            _check_count(name, getattr(self, name))
        if (
            self.verified + self.corroborated + self.refuted + self.unresolved + self.unverified
            != self.total_claims
        ):
            raise InvestigationReportError("claim status counts must sum to total_claims")
        if self.affirmative_conclusions != self.verified + self.corroborated:
            raise InvestigationReportError("affirmative_conclusions must equal verified + corroborated")
        if self.claims_with_unknowns > self.total_claims:
            raise InvestigationReportError("claims_with_unknowns cannot exceed total_claims")
        if self.article_count != self.snapshot_count:
            raise InvestigationReportError("article_count must equal snapshot_count")
        if self.independent_group_count + self.contradicting_group_count + self.unknown_group_count != (
            self.origin_group_count
        ):
            raise InvestigationReportError("group role counts must sum to origin_group_count")
        if self.same_origin_copy_count != max(0, self.article_count - self.origin_group_count):
            raise InvestigationReportError("same_origin_copy_count must equal article_count - origin_group_count")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ReportSummary":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        try:
            return cls(**{name: data[name] for name in cls.FIELDS})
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

    FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "schema", "report_id", "investigation_id", "as_of", "generated_at",
            "request", "summary", "claims", "timeline", "groups",
            "explicit_relations", "effective_relations", "classifications",
            "unknowns", "artifact_digests",
        }
    )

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
        claims = _check_sequence("claims", self.claims, ClaimReport)
        timeline = _check_sequence("timeline", self.timeline, SourceTimelineEntry)
        groups = _check_sequence("groups", self.groups, GroupSummary)
        explicit = _check_sequence("explicit_relations", self.explicit_relations, SourceRelation)
        effective = _check_sequence("effective_relations", self.effective_relations, SourceRelation)
        classifications = _check_sequence(
            "classifications", self.classifications, RelationClassification
        )
        unknowns = _check_sequence("unknowns", self.unknowns, UnknownItem)
        for name, value in (
            ("claims", claims), ("timeline", timeline), ("groups", groups),
            ("explicit_relations", explicit), ("effective_relations", effective),
            ("classifications", classifications), ("unknowns", unknowns),
        ):
            object.__setattr__(self, name, value)
        digests = _check_sequence("artifact_digests", self.artifact_digests, str)
        object.__setattr__(self, "artifact_digests", digests)
        if len(set(digests)) != len(digests):
            raise InvestigationReportError("artifact_digests contains duplicates")

        claim_ids = [c.claim_id for c in claims]
        if len(set(claim_ids)) != len(claim_ids):
            raise InvestigationReportError("duplicate claim_id in document")
        if claim_ids != sorted(claim_ids):
            raise InvestigationReportError("claims must be sorted by claim_id")
        snap_ids = [t.snapshot_id for t in timeline]
        if len(set(snap_ids)) != len(snap_ids):
            raise InvestigationReportError("duplicate snapshot_id in timeline")
        if tuple(sorted(t.sort_key for t in timeline)) != tuple(t.sort_key for t in timeline):
            raise InvestigationReportError(
                "timeline must be sorted by (captured_at, archived_at, retrieved_at, snapshot_id)"
            )
        if [g.group_id for g in groups] != sorted(g.group_id for g in groups):
            raise InvestigationReportError("groups must be sorted by group_id")
        if [r.relation_id for r in explicit] != sorted(r.relation_id for r in explicit) or [
            r.relation_id for r in effective
        ] != sorted(r.relation_id for r in effective):
            raise InvestigationReportError("relations must be sorted by relation_id")
        if unknowns != tuple(sorted(unknowns, key=lambda u: (u.claim_id, UNKNOWN_REASONS.index(u.reason), u.detail))):
            raise InvestigationReportError("unknowns must be sorted by (claim_id, reason, detail)")
        if any(u.claim_id not in set(claim_ids) for u in unknowns):
            raise InvestigationReportError("unknown item references unknown claim_id")

        counts = {status: 0 for status in CLAIM_STATUSES}
        for claim in claims:
            counts[claim.status] += 1
        if (
            self.summary.total_claims != len(claims)
            or any(getattr(self.summary, status) != counts[status] for status in CLAIM_STATUSES)
            or self.summary.evidence_count != sum(len(c.evidences) for c in claims)
            or self.summary.snapshot_count != len(timeline)
            or self.summary.total_unknowns != len(unknowns)
            or self.summary.claims_with_unknowns != sum(1 for c in claims if c.unknowns)
            or tuple(u for c in claims for u in c.unknowns) != unknowns
        ):
            raise InvestigationReportError("summary or flattened unknowns do not match claims/timeline")
        role_counts = {role: 0 for role in GROUP_ROLES}
        for group in groups:
            role_counts[group.role] += 1
        if (
            self.summary.origin_group_count != len(groups)
            or self.summary.independent_group_count != role_counts["corroborating"]
            or self.summary.contradicting_group_count != role_counts["contradicting"]
            or self.summary.unknown_group_count != role_counts["unknown"]
        ):
            raise InvestigationReportError("summary group counts do not match report groups")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "report_id": self.report_id,
            "investigation_id": self.investigation_id,
            "as_of": self.as_of,
            "generated_at": self.generated_at,
            "request": self.request.to_dict(),
            "summary": self.summary.to_dict(),
            "claims": [c.to_dict() for c in self.claims],
            "timeline": [t.to_dict() for t in self.timeline],
            "groups": [g.to_dict() for g in self.groups],
            "explicit_relations": [r.to_dict() for r in self.explicit_relations],
            "effective_relations": [r.to_dict() for r in self.effective_relations],
            "classifications": [c.to_dict() for c in self.classifications],
            "unknowns": [u.to_dict() for u in self.unknowns],
            "artifact_digests": list(self.artifact_digests),
        }

    def to_canonical_bytes(self) -> bytes:
        """Canonical JSON bytes, fail-closed at ``MAX_REPORT_PAYLOAD_BYTES``."""
        try:
            encoded = canonical_json_bytes(self.to_dict())
        except (InvestigationContractError, UnicodeEncodeError) as exc:
            raise InvestigationReportError(f"report is not canonically serializable: {exc}") from exc
        if len(encoded) > MAX_REPORT_PAYLOAD_BYTES:
            raise InvestigationReportError(
                f"report exceeds {MAX_REPORT_PAYLOAD_BYTES}-byte canonical limit"
            )
        return encoded

    def to_markdown(self) -> str:
        """Render the fixed-layout Markdown report (pure, deterministic)."""
        from trustforge.investigation_report_render import render_markdown

        return render_markdown(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "InvestigationReportDocument":
        _strict_fields(cls.__name__, data, cls.FIELDS)
        raw_request = data.get("request")
        raw_summary = data.get("summary")
        if not isinstance(raw_request, Mapping):
            raise InvestigationReportError("request must be a JSON object")
        if not isinstance(raw_summary, Mapping):
            raise InvestigationReportError("summary must be a JSON object")
        raw_digests = data.get("artifact_digests", ())
        if isinstance(raw_digests, (str, bytes)) or not isinstance(raw_digests, (list, tuple)):
            raise InvestigationReportError("artifact_digests must be a list of strings")
        try:
            return cls(
                schema=data.get("schema", REPORT_SCHEMA),
                report_id=data["report_id"],
                investigation_id=data["investigation_id"],
                as_of=data["as_of"],
                generated_at=data["generated_at"],
                request=InvestigationRequest.from_dict(raw_request),
                summary=ReportSummary.from_dict(raw_summary),
                claims=_parse_list(data, "claims", ClaimReport.from_dict),
                timeline=_parse_list(data, "timeline", SourceTimelineEntry.from_dict),
                groups=_parse_list(data, "groups", GroupSummary.from_dict),
                explicit_relations=tuple(
                    SourceRelation.from_dict(r)
                    for r in _require_object_list(
                        cls.__name__, "explicit_relations", data.get("explicit_relations", ())
                    )
                ),
                effective_relations=tuple(
                    SourceRelation.from_dict(r)
                    for r in _require_object_list(
                        cls.__name__, "effective_relations", data.get("effective_relations", ())
                    )
                ),
                classifications=tuple(
                    RelationClassification.from_dict(c)
                    for c in _require_object_list(
                        cls.__name__, "classifications", data.get("classifications", ())
                    )
                ),
                unknowns=_parse_list(data, "unknowns", UnknownItem.from_dict),
                artifact_digests=tuple(raw_digests),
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
        return cls.from_dict(data)


__all__ = [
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
