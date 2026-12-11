"""Production one-shot T+1/T+7/T+14 delayed outcome orchestration (#1115).

This module is the GCP Cloud Run Job counterpart to the fixture-only
``delayed_outcome_labeler``.  It never treats fixture registries as production
authorities and never fabricates outcomes when no authoritative market-data
source is configured.  Persistence is DML-only against a pre-provisioned
append-only ``trustforge.learning_events`` table (schema/migrations belong to
CDO); revision allocation is protected by PostgreSQL constraints rather than
process-local locks.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
import errno
import hashlib
import json
import logging
import math
import os
import random
import re
import time
import unicodedata
from typing import Any, Callable, Mapping, Protocol, Sequence, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .delayed_outcome_labeler import FixtureAuthorityRegistry, OutcomeAppendPort
from .learning_event_contract import (
    LearningEvent,
    LearningEventError,
    canonical_integrity_checksum,
    deserialize_learning_event,
    make_learning_event,
    serialize_learning_event,
)
from .three_track_wiring import FLAG_NAME as THREE_TRACK_FLAG_NAME

logger = logging.getLogger(__name__)

DELAYED_OUTCOMES_FLAG = "TRUSTFORGE_DELAYED_OUTCOMES_ENABLED"
AUTHORITY_ENV = "TRUSTFORGE_MARKET_DATA_AUTHORITY"
LIMIT_ENV = "TRUSTFORGE_DELAYED_OUTCOMES_LIMIT"
VARIANT_ENV = "TRUSTFORGE_DELAYED_OUTCOMES_VARIANT"
TENANT_ENV = "TRUSTFORGE_DELAYED_OUTCOMES_TENANT"

CONTRACT_VERSION = "delayed-outcome.v1"
PROVENANCE_SOURCE = "delayed-outcome-runner"
HORIZONS: Mapping[str, int] = {"T+1": 1, "T+7": 7, "T+14": 14}
VARIANTS = frozenset({"as_first_known", "latest_official"})
DIRECTIONS: Mapping[str, int | None] = {
    "bullish": 1,
    "bearish": -1,
    "neutral": 0,
    "abstain": None,
}
LATE_CUTOFF = timedelta(hours=72)
DEFAULT_LIMIT = 200
MAX_LIMIT = 1_000
MAX_REVISIONS_PER_LOGICAL_KEY = 100
MAX_CALENDAR_SESSIONS = 10_000
MAX_PRICE_RECORDS = 10_000
MAX_SNAPSHOT_BYTES = 1024 * 1024
MAX_TEXT_BYTES = 4096
DEFAULT_BATCH_DEADLINE_SECONDS = 480.0
MAX_BATCH_DEADLINE_SECONDS = 540.0
MAX_ITEM_RETRY_BUDGET_SECONDS = 120.0

EXIT_OK = 0
EXIT_ITEM_FAILURE = 1
EXIT_PRECONDITION_FAILED = 2

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_SAFE_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_FORBIDDEN_AUTHORITY_TOKENS = (
    "fixture", "synthetic", "mock", "dummy", "fake", "sandbox", "stub", "sample",
)
_TRANSIENT_SQLSTATES = frozenset(
    {"08000", "08003", "08006", "40001", "40P01", "53300", "55P03", "57014", "57P03"}
)
_UNCONFIGURED_SQLSTATES = frozenset({"42P01", "42501", "3D000"})
_TRANSIENT_ERRNOS = frozenset(
    {
        errno.ECONNRESET,
        errno.ECONNREFUSED,
        errno.ETIMEDOUT,
        errno.EPIPE,
        errno.EHOSTUNREACH,
        errno.ENETUNREACH,
    }
)
_STATE_EQUIVALENCE_FIELDS = (
    "source_event_identity",
    "market_data_revision",
    "maturity",
    "reason_code",
    "start_session",
    "target_session",
    "matures_at",
)
_PERCENT_QUANTUM = Decimal("0.00000001")
_PRICE_QUANTUM = Decimal("0.00000001")

T = TypeVar("T")


def _sanitize_code(code: Any) -> str:
    return code if isinstance(code, str) and _SAFE_CODE_RE.fullmatch(code) else "unexpected_item_error"


class DelayedOutcomeRunnerError(RuntimeError):
    """Typed failure whose ``code`` is safe for logs and summary JSON."""

    def __init__(self, code: str, *, retryable: bool = False) -> None:
        safe_code = _sanitize_code(code)
        super().__init__(safe_code)
        self.code = safe_code
        self.retryable = retryable


class TransientAuthorityError(DelayedOutcomeRunnerError):
    """Retryable market-data authority timeout, 5xx, or transport failure."""

    def __init__(self, code: str = "authority_transient") -> None:
        super().__init__(code, retryable=True)


class TransientStoreError(DelayedOutcomeRunnerError):
    """Retryable PostgreSQL serialization/deadlock/connection failure."""

    def __init__(self, code: str = "store_transient") -> None:
        super().__init__(code, retryable=True)


def flag_enabled(value: str | None) -> bool:
    return isinstance(value, str) and value.strip().lower() in _TRUTHY


def _parse_datetime(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise LearningEventError(f"{field} must be ISO-8601")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise LearningEventError(f"{field} must be ISO-8601") from None
    if parsed.tzinfo is None:
        raise LearningEventError(f"{field} must include timezone")
    return parsed.astimezone(timezone.utc)


def _timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _required_text(value: Any, field: str, *, max_bytes: int = MAX_TEXT_BYTES) -> str:
    if type(value) is not str or not value.strip() or len(value.encode("utf-8")) > max_bytes:
        raise LearningEventError(f"{field} is invalid")
    return value


def _normalize_identifier(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


def _has_forbidden_token(value: str) -> bool:
    normalized = _normalize_identifier(value)
    return any(token in normalized for token in _FORBIDDEN_AUTHORITY_TOKENS)


def _is_fixture_methodology(value: str) -> bool:
    compact = re.sub(r"[\s_\-]+", "", _normalize_identifier(value))
    return compact == "splitv1"


def _price_decimal(value: Any) -> Decimal:
    if not isinstance(value, str):
        raise LearningEventError("price must be a decimal string")
    try:
        decimal = Decimal(value)
    except InvalidOperation:
        raise LearningEventError("price is invalid") from None
    if not decimal.is_finite() or decimal <= 0:
        raise LearningEventError("price must be finite and positive")
    significant = len(decimal.as_tuple().digits)
    fractional = max(0, -decimal.as_tuple().exponent)
    if significant > 18 or fractional > 8 or decimal != decimal.quantize(_PRICE_QUANTUM):
        raise LearningEventError("price exceeds numeric contract")
    return decimal


def _persist_decimal(value: Decimal) -> str:
    quantized = value.quantize(_PERCENT_QUANTUM, rounding=ROUND_HALF_EVEN)
    if quantized == 0:
        quantized = Decimal("0.00000000")
    return format(quantized, "f")


class CalendarGapError(LearningEventError):
    """Venue calendar has an unresolved ``unknown`` session on the required path."""

    def __init__(self, session_label: str) -> None:
        super().__init__("CALENDAR_GAP")
        self.session_label = session_label


# --------------------------------------------------------------------------- #
# Authoritative market-data value objects and ports
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CalendarSession:
    label: str
    status: str
    scheduled_close_at: str | None

    def __post_init__(self) -> None:
        _required_text(self.label, "session label", max_bytes=32)
        try:
            parsed = datetime.strptime(self.label, "%Y-%m-%d")
        except ValueError:
            raise LearningEventError("session label must be ISO date") from None
        if parsed.strftime("%Y-%m-%d") != self.label:
            raise LearningEventError("session label must be ISO date")
        if self.status not in {"open", "closed", "unknown"}:
            raise LearningEventError("session status is invalid")
        if self.status == "open":
            if self.scheduled_close_at is None:
                raise LearningEventError("open session close is required")
            _parse_datetime(self.scheduled_close_at, "session scheduled_close_at")
        elif self.scheduled_close_at is not None:
            raise LearningEventError("closed or unknown session must not have a close")


@dataclass(frozen=True)
class VenueCalendar:
    """Versioned venue calendar supplied by a trusted production authority."""

    calendar_id: str
    timezone: str
    version_available_at: str
    continuous_24_7: bool
    prediction_cutoff_minutes: int
    publication_lag_hours: int
    sessions: tuple[CalendarSession, ...]

    def __post_init__(self) -> None:
        _required_text(self.calendar_id, "calendar_id")
        _required_text(self.timezone, "calendar timezone", max_bytes=128)
        _parse_datetime(self.version_available_at, "calendar version_available_at")
        if type(self.continuous_24_7) is not bool:
            raise LearningEventError("continuous_24_7 must be boolean")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise LearningEventError("calendar timezone must be a valid IANA zone") from None
        expected_buffer = 5 if self.continuous_24_7 else 15
        expected_sla = 1 if self.continuous_24_7 else 4
        if (
            self.prediction_cutoff_minutes != expected_buffer
            or self.publication_lag_hours != expected_sla
        ):
            raise LearningEventError("calendar cutoff or publication SLA is not approved")
        if (
            type(self.sessions) is not tuple
            or not self.sessions
            or len(self.sessions) > MAX_CALENDAR_SESSIONS
            or any(type(item) is not CalendarSession for item in self.sessions)
        ):
            raise LearningEventError("calendar sessions are invalid")
        zone = ZoneInfo(self.timezone)
        previous_label: str | None = None
        previous_close: datetime | None = None
        for session in self.sessions:
            if previous_label is not None and session.label <= previous_label:
                raise LearningEventError("calendar session labels are not ordered")
            previous_label = session.label
            if session.status == "open":
                close = _parse_datetime(session.scheduled_close_at or "", "session close")
                if previous_close is not None and close <= previous_close:
                    raise LearningEventError("calendar sessions are not ordered")
                if not self.continuous_24_7 and close.astimezone(zone).date().isoformat() != session.label:
                    raise LearningEventError("session close local date must match session label")
                previous_close = close
        if self.continuous_24_7:
            if self.timezone != "UTC":
                raise LearningEventError("24/7 calendar timezone must be UTC")
            for index, session in enumerate(self.sessions):
                if session.status != "open":
                    raise LearningEventError("24/7 calendar sessions must all be open")
                label = datetime.strptime(session.label, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                close = _parse_datetime(session.scheduled_close_at or "", "24/7 close")
                if close != label + timedelta(days=1):
                    raise LearningEventError("24/7 session close must be next UTC midnight")
                if index:
                    prior = datetime.strptime(
                        self.sessions[index - 1].label, "%Y-%m-%d"
                    ).replace(tzinfo=timezone.utc)
                    if label != prior + timedelta(days=1):
                        raise LearningEventError("24/7 session labels must be daily")

    @property
    def manifest_digest(self) -> str:
        return canonical_integrity_checksum(_calendar_manifest(self))

    def resolve(
        self,
        prediction_available: datetime,
        horizon_sessions: int,
    ) -> tuple[CalendarSession, CalendarSession] | None:
        buffer = timedelta(minutes=self.prediction_cutoff_minutes)
        start_index: int | None = None
        for index, session in enumerate(self.sessions):
            if session.status == "closed":
                continue
            if session.status == "unknown":
                # Every session close has local date == session.label (enforced above),
                # so once local next-midnight minus cutoff has passed, this unknown
                # session could never have been an eligible start and is skipped.
                local_next_midnight = (
                    datetime.strptime(session.label, "%Y-%m-%d")
                    .replace(tzinfo=ZoneInfo(self.timezone))
                    + timedelta(days=1)
                ).astimezone(timezone.utc)
                if prediction_available >= local_next_midnight - buffer:
                    continue
                raise CalendarGapError(session.label)
            close = _parse_datetime(session.scheduled_close_at or "", "session close")
            if prediction_available <= close - buffer:
                start_index = index
                break
        if start_index is None:
            return None
        remaining = horizon_sessions
        for session in self.sessions[start_index + 1 :]:
            if session.status == "unknown":
                raise CalendarGapError(session.label)
            if session.status == "closed":
                continue
            remaining -= 1
            if remaining == 0:
                return self.sessions[start_index], session
        return None


@dataclass(frozen=True)
class AuthoritativePrice:
    session_label: str
    adjusted_close: str
    event_at: str
    available_at: str
    provider: str
    dataset_version: str
    methodology_version: str
    content_hash: str

    def __post_init__(self) -> None:
        for field_name in (
            "session_label",
            "adjusted_close",
            "event_at",
            "available_at",
            "provider",
            "dataset_version",
            "methodology_version",
            "content_hash",
        ):
            _required_text(getattr(self, field_name), f"price {field_name}")
        if not _SHA256.fullmatch(self.content_hash):
            raise LearningEventError("PRICE_LINEAGE_MISSING")
        _price_decimal(self.adjusted_close)
        if _parse_datetime(self.event_at, "price event_at") > _parse_datetime(
            self.available_at, "price available_at"
        ):
            raise LearningEventError("price timeline is invalid")


@dataclass(frozen=True)
class MarketDataSnapshot:
    """Complete authoritative price snapshot bound to one instrument/calendar."""

    authority_id: str
    instrument: str
    calendar_digest: str
    as_of: str
    prices: tuple[AuthoritativePrice, ...]

    def __post_init__(self) -> None:
        _required_text(self.authority_id, "snapshot authority_id", max_bytes=128)
        _required_text(self.instrument, "snapshot instrument", max_bytes=256)
        if not _SHA256.fullmatch(self.calendar_digest):
            raise LearningEventError("snapshot calendar_digest is invalid")
        _parse_datetime(self.as_of, "snapshot as_of")
        if (
            type(self.prices) is not tuple
            or len(self.prices) > MAX_PRICE_RECORDS
            or any(type(item) is not AuthoritativePrice for item in self.prices)
        ):
            raise LearningEventError("snapshot prices are invalid")
        digests = [
            canonical_integrity_checksum(_price_manifest(item)) for item in self.prices
        ]
        if len(set(digests)) != len(digests):
            raise LearningEventError("snapshot prices contain duplicates")
        encoded = json.dumps(
            [_price_manifest(item) for item in self.prices],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        if len(encoded) > MAX_SNAPSHOT_BYTES:
            raise LearningEventError("snapshot exceeds aggregate byte limit")


class MarketDataAuthorityPort(Protocol):
    """PIT-safe venue calendar and split-adjusted official close authority."""

    authority_id: str

    def calendar_for(self, instrument: str, *, as_of: datetime) -> VenueCalendar | None: ...

    def price_snapshot(
        self,
        instrument: str,
        session_labels: tuple[str, ...],
        *,
        as_of: datetime,
    ) -> MarketDataSnapshot: ...


class OutcomeStateStorePort(OutcomeAppendPort, Protocol):
    """Durable prediction source and monotonic outcome revision reader."""

    def list_predictions(
        self,
        *,
        tenant_id: str,
        as_of: datetime,
        limit: int,
        horizons: tuple[str, ...] = ("T+1", "T+7", "T+14"),
        market_data_variant: str = "as_first_known",
    ) -> list[LearningEvent]: ...

    def current_outcome(
        self,
        *,
        tenant_id: str,
        analysis_id: str,
        horizon: str,
        contract_version: str,
        market_data_variant: str,
    ) -> LearningEvent | None: ...


def validate_production_authority(authority: MarketDataAuthorityPort) -> None:
    """Reject fixture/synthetic registries masquerading as production authority."""

    authority_id = getattr(authority, "authority_id", None)
    if (
        isinstance(authority, FixtureAuthorityRegistry)
        or type(authority_id) is not str
        or not authority_id.strip()
        or len(authority_id.encode("utf-8")) > 128
        or _has_forbidden_token(authority_id)
        or not callable(getattr(authority, "calendar_for", None))
        or not callable(getattr(authority, "price_snapshot", None))
    ):
        raise DelayedOutcomeRunnerError("authority_unconfigured")


def _validate_production_calendar(calendar: VenueCalendar, authority_id: str) -> None:
    if type(calendar) is not VenueCalendar or _has_forbidden_token(calendar.calendar_id):
        raise LearningEventError("calendar authority is not a production venue calendar")
    if _has_forbidden_token(authority_id):
        raise LearningEventError("market-data authority is not a production authority")


def _validate_production_price(price: AuthoritativePrice, session: CalendarSession) -> None:
    lineage = (price.provider, price.dataset_version, price.methodology_version)
    if any(_has_forbidden_token(part) for part in lineage) or _is_fixture_methodology(
        price.methodology_version
    ):
        raise LearningEventError("fixture market-data lineage cannot close production outcomes")
    if price.content_hash != canonical_price_content_hash(price):
        raise LearningEventError("price content hash does not match record")
    if price.session_label != session.label or _parse_datetime(
        price.event_at, "price event_at"
    ) != _parse_datetime(session.scheduled_close_at or "", "session close"):
        raise LearningEventError("price lineage does not match calendar sessions")


def _calendar_manifest(calendar: VenueCalendar) -> dict[str, Any]:
    return {
        "calendar_id": calendar.calendar_id,
        "timezone": calendar.timezone,
        "version_available_at": calendar.version_available_at,
        "continuous_24_7": calendar.continuous_24_7,
        "prediction_cutoff_minutes": calendar.prediction_cutoff_minutes,
        "publication_lag_hours": calendar.publication_lag_hours,
        "sessions": [
            {
                "label": session.label,
                "status": session.status,
                "scheduled_close_at": session.scheduled_close_at,
            }
            for session in calendar.sessions
        ],
    }


def canonical_price_content_hash(price: AuthoritativePrice) -> str:
    return canonical_integrity_checksum(
        {
            "session_label": price.session_label,
            "adjusted_close": price.adjusted_close,
            "event_at": price.event_at,
            "available_at": price.available_at,
            "provider": price.provider,
            "dataset_version": price.dataset_version,
            "methodology_version": price.methodology_version,
        }
    )


def _price_lineage(price: AuthoritativePrice) -> dict[str, str]:
    return {
        "session_label": price.session_label,
        "provider": price.provider,
        "dataset_version": price.dataset_version,
        "methodology_version": price.methodology_version,
        "event_at": price.event_at,
        "available_at": price.available_at,
        "content_hash": price.content_hash,
    }


def _price_manifest(price: AuthoritativePrice | None) -> dict[str, str] | None:
    if price is None:
        return None
    return {**_price_lineage(price), "adjusted_close": price.adjusted_close}


def _market_data_revision(
    calendar: VenueCalendar,
    variant: str,
    start: AuthoritativePrice | None,
    target: AuthoritativePrice | None,
) -> str:
    manifest = {
        "calendar": _calendar_manifest(calendar),
        "variant": variant,
        "selected": {"start": _price_manifest(start), "target": _price_manifest(target)},
    }
    encoded = json.dumps(
        manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    if len(encoded) > MAX_SNAPSHOT_BYTES:
        raise LearningEventError("market-data revision manifest exceeds byte limit")
    return canonical_integrity_checksum(manifest)


def logical_outcome_key(
    *,
    tenant_id: str,
    analysis_id: str,
    horizon: str,
    contract_version: str = CONTRACT_VERSION,
    market_data_variant: str,
) -> str:
    return canonical_integrity_checksum(
        {
            "tenant_id": tenant_id,
            "prediction_id": analysis_id,
            "horizon": horizon,
            "contract_version": contract_version,
            "market_data_variant": market_data_variant,
        }
    )


def _outcome_id(identity_inputs: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        dict(identity_inputs), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _short_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------- #
# #501 outcome state machine (production authority inputs)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _OutcomeState:
    maturity: str
    reason_code: str | None
    start_session: CalendarSession | None
    target_session: CalendarSession | None
    start_price: AuthoritativePrice | None
    target_price: AuthoritativePrice | None
    matures_at: datetime | None
    late_cutoff: datetime | None
    market_data_revision: str


def _validate_analysis(analysis: LearningEvent, tenant_id: str) -> tuple[str, str, str]:
    if not tenant_id or analysis.tenant_id != tenant_id:
        raise LearningEventError("trusted tenant does not match analysis")
    if (
        analysis.kind != "historical_non_evidentiary"
        or analysis.payload.get("event_type") != "analysis-quality.v1"
    ):
        raise LearningEventError("delayed outcome source must be analysis-quality.v1")
    analysis_id = _required_text(analysis.payload.get("analysis_id"), "analysis_id", max_bytes=512)
    coin = _required_text(analysis.payload.get("coin"), "analysis coin", max_bytes=64)
    decision = analysis.payload.get("decision")
    if not hasattr(decision, "get") or decision.get("direction") not in DIRECTIONS:
        raise LearningEventError("analysis decision direction is unsupported")
    return analysis_id, coin, str(decision["direction"])


def _select_price(
    snapshot: MarketDataSnapshot,
    session: CalendarSession,
    visible_at: datetime,
    variant: str,
) -> AuthoritativePrice | None:
    matches = [
        item
        for item in snapshot.prices
        if item.session_label == session.label
        and _parse_datetime(item.available_at, "price available_at") <= visible_at
    ]
    for item in matches:
        _validate_production_price(item, session)
    if not matches:
        return None
    ordered = sorted(
        matches,
        key=lambda item: (
            _parse_datetime(item.available_at, "price available_at"),
            json.dumps(
                _price_manifest(item), sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ),
        ),
    )
    return ordered[0] if variant == "as_first_known" else ordered[-1]


def compute_outcome_state(
    analysis: LearningEvent,
    *,
    tenant_id: str,
    calendar: VenueCalendar,
    snapshot: MarketDataSnapshot | None,
    horizon: str,
    variant: str,
    labeled_at: datetime,
    as_of: datetime,
    predecessor: LearningEvent | None,
    authority_id: str | None = None,
) -> _OutcomeState:
    if horizon not in HORIZONS:
        raise LearningEventError("unsupported outcome horizon")
    if variant not in VARIANTS:
        raise LearningEventError("unsupported market data variant")
    _, coin, direction = _validate_analysis(analysis, tenant_id)
    if labeled_at > as_of:
        raise LearningEventError("labeled_at cannot be after as_of")
    calendar_available = _parse_datetime(calendar.version_available_at, "calendar version_available_at")
    if calendar_available > labeled_at or calendar_available > as_of:
        raise LearningEventError("calendar version is not available at outcome PIT")

    resolved, pre_maturity, pre_reason = _resolve_sessions(
        analysis, calendar=calendar, horizon=horizon, labeled_at=labeled_at
    )
    if resolved is None:
        return _empty_state(calendar, variant, pre_maturity, pre_reason)

    start_session, target_session = resolved
    matures_at = _parse_datetime(
        target_session.scheduled_close_at or "", "target close"
    ) + timedelta(hours=calendar.publication_lag_hours)
    late_cutoff = matures_at + LATE_CUTOFF
    if snapshot is None:
        raise LearningEventError("authoritative price snapshot is required")
    snapshot_as_of = _parse_datetime(snapshot.as_of, "snapshot as_of")
    if (
        snapshot.instrument != coin
        or snapshot.calendar_digest != calendar.manifest_digest
        or (authority_id is not None and snapshot.authority_id != authority_id)
        or snapshot_as_of < labeled_at
        or snapshot_as_of > as_of
    ):
        raise LearningEventError("price snapshot does not match instrument, calendar, or PIT")

    start_price = _select_price(snapshot, start_session, labeled_at, variant)
    target_price = _select_price(snapshot, target_session, labeled_at, variant)
    if start_price is not None and target_price is not None and (
        start_price.provider != target_price.provider
        or start_price.dataset_version != target_price.dataset_version
        or start_price.methodology_version != target_price.methodology_version
    ):
        raise LearningEventError("PRICE_LINEAGE_MISSING")
    revision = _market_data_revision(calendar, variant, start_price, target_price)

    if labeled_at < matures_at:
        maturity, reason = "pending", "WAITING_OFFICIAL_CLOSE"
    elif start_price is None or target_price is None:
        missing = "START_CLOSE_MISSING" if start_price is None else "TARGET_CLOSE_MISSING"
        if labeled_at <= late_cutoff:
            maturity, reason = "pending", "WAITING_LATE_DATA_CUTOFF"
        else:
            maturity = "unavailable"
            reason = "LATE_AFTER_CUTOFF" if variant == "latest_official" else missing
    else:
        late_selected = any(
            _parse_datetime(price.available_at, "price available_at") > late_cutoff
            for price in (start_price, target_price)
        )
        if late_selected and (
            predecessor is None
            or predecessor.payload.get("maturity") != "unavailable"
            or predecessor.payload.get("reason_code") != "LATE_AFTER_CUTOFF"
        ):
            raise LearningEventError(
                "late-after-cutoff recovery requires unavailable predecessor"
            )
        maturity = "labeled"
        if variant == "latest_official" and late_selected:
            reason = "LATE_AFTER_CUTOFF"
        elif DIRECTIONS[direction] not in {-1, 1}:
            reason = "PREDICTION_NOT_DIRECTIONAL"
        else:
            reason = None
    return _OutcomeState(
        maturity, reason, start_session, target_session, start_price, target_price,
        matures_at, late_cutoff, revision,
    )


def _validate_supersession(
    previous: LearningEvent | None,
    *,
    tenant_id: str,
    analysis_id: str,
    analysis_identity: str,
    horizon: str,
    variant: str,
    outcome_version: int,
    candidate_outcome_id: str,
    labeled_at: datetime,
    as_of: datetime,
) -> str | None:
    if previous is None:
        if outcome_version != 1:
            raise LearningEventError("outcome revision requires predecessor")
        return None
    payload = previous.payload
    if (
        previous.kind != "delayed_outcome"
        or previous.tenant_id != tenant_id
        or payload.get("prediction_id") != analysis_id
        or payload.get("source_event_identity") != analysis_identity
        or payload.get("horizon") != horizon
        or payload.get("contract_version") != CONTRACT_VERSION
        or payload.get("market_data_variant") != variant
        or previous.revision != outcome_version - 1
        or payload.get("outcome_version") != outcome_version - 1
        or not _SHA256.fullmatch(str(payload.get("outcome_id", "")))
        or previous.entity_id != payload.get("outcome_id")
        or payload.get("outcome_id") == candidate_outcome_id
        or payload.get("supersedes_outcome_id") == payload.get("outcome_id")
        or _parse_datetime(previous.available_time, "predecessor available_time") > labeled_at
        or _parse_datetime(previous.as_of_time, "predecessor as_of_time") > as_of
    ):
        raise LearningEventError("supersession must reference same-tenant logical predecessor")
    return str(payload["outcome_id"])


def build_delayed_outcome_event(
    analysis: LearningEvent,
    *,
    tenant_id: str,
    authority_id: str,
    calendar: VenueCalendar,
    horizon: str,
    variant: str,
    state: _OutcomeState,
    labeled_at: datetime,
    as_of: datetime,
    outcome_version: int,
    predecessor: LearningEvent | None,
) -> LearningEvent:
    """Build one immutable production ``delayed_outcome`` revision."""

    if type(outcome_version) is not int or outcome_version < 1:
        raise LearningEventError("outcome_version must be positive")
    _, _, direction = _validate_analysis(analysis, tenant_id)
    analysis_id = str(analysis.payload["analysis_id"])
    labeled_iso = _timestamp(labeled_at)
    as_of_iso = _timestamp(as_of)
    identity_inputs = {
        "tenant_id": tenant_id,
        "prediction_id": analysis_id,
        "horizon": horizon,
        "contract_version": CONTRACT_VERSION,
        "market_data_variant": variant,
        "market_data_revision": state.market_data_revision,
        "outcome_version": outcome_version,
    }
    outcome_id = _outcome_id(identity_inputs)
    supersedes_id = _validate_supersession(
        predecessor,
        tenant_id=tenant_id,
        analysis_id=analysis_id,
        analysis_identity=analysis.identity,
        horizon=horizon,
        variant=variant,
        outcome_version=outcome_version,
        candidate_outcome_id=outcome_id,
        labeled_at=labeled_at,
        as_of=as_of,
    )

    maturity = state.maturity
    reason = state.reason_code
    metrics: dict[str, Any] = {
        "return_pct": None,
        "direction_sign": None,
        "directional_return_pct": None,
        "risk_abs_move_pct": None,
        "risk_downside_pct": None,
        "hit": None,
    }
    lineage: dict[str, Any] | None = None
    if maturity == "labeled":
        if state.start_price is None or state.target_price is None:
            raise LearningEventError("labeled outcome requires both authoritative prices")
        start = _price_decimal(state.start_price.adjusted_close)
        target = _price_decimal(state.target_price.adjusted_close)
        with localcontext() as context:
            context.prec = 34
            context.rounding = ROUND_HALF_EVEN
            raw_return = (target / start - Decimal(1)) * Decimal(100)
            sign = DIRECTIONS[direction]
            directional = raw_return * sign if sign in {-1, 1} else None
            metrics = {
                "return_pct": _persist_decimal(raw_return),
                "direction_sign": sign,
                "directional_return_pct": (
                    _persist_decimal(directional) if directional is not None else None
                ),
                "risk_abs_move_pct": _persist_decimal(abs(raw_return)),
                "risk_downside_pct": _persist_decimal(min(raw_return, Decimal(0))),
                "hit": directional > 0 if directional is not None else None,
            }
        lineage = {
            "adjustment_basis": "split_adjusted_price_return",
            "cash_dividend_included": False,
            "start": _price_lineage(state.start_price),
            "target": _price_lineage(state.target_price),
        }

    payload = {
        "event_type": CONTRACT_VERSION,
        "classification": "non_evidentiary_outcome",
        "eligible_as_evidence": False,
        "outcome_id": outcome_id,
        "analysis_id": analysis_id,
        "identity_inputs": identity_inputs,
        "prediction_id": analysis_id,
        "source_event_identity": analysis.identity,
        "horizon": horizon,
        "contract_version": CONTRACT_VERSION,
        "market_data_variant": variant,
        "market_data_revision": state.market_data_revision,
        "outcome_version": outcome_version,
        "maturity": maturity,
        "status": maturity,
        "reason_code": reason,
        "start_session": state.start_session.label if state.start_session else None,
        "target_session": state.target_session.label if state.target_session else None,
        "matures_at": _timestamp(state.matures_at) if state.matures_at else None,
        "labeled_at": labeled_iso,
        "canonical_as_of": as_of_iso,
        "supersedes_outcome_id": supersedes_id,
        "lineage": lineage,
        **metrics,
    }
    calendar_manifest = _calendar_manifest(calendar)
    source_record = {
        "fixture_only": False,
        "authority_id": authority_id,
        "analysis_identity": analysis.identity,
        "prediction_direction": direction,
        "calendar_id": calendar.calendar_id,
        "calendar_version_available_at": calendar.version_available_at,
        "calendar_manifest": calendar_manifest,
        "calendar_manifest_checksum": canonical_integrity_checksum(calendar_manifest),
        "market_data_revision": state.market_data_revision,
        "selected_prices": {
            "start": _price_manifest(state.start_price),
            "target": _price_manifest(state.target_price),
        },
        "identity_inputs": identity_inputs,
        "payload_checksum": canonical_integrity_checksum(payload),
    }
    return make_learning_event(
        kind="delayed_outcome",
        tenant_id=tenant_id,
        entity_id=outcome_id,
        revision=outcome_version,
        event_time=analysis.event_time,
        available_time=labeled_iso,
        as_of_time=as_of_iso,
        provenance={
            "source": PROVENANCE_SOURCE,
            "collector": "trustforge",
            "observed_at": labeled_iso,
            "tenant_id": tenant_id,
            "source_record": source_record,
            "version": CONTRACT_VERSION,
            "checksum": canonical_integrity_checksum(source_record),
        },
        payload=payload,
    )


def _same_observation(previous: LearningEvent, state: _OutcomeState, analysis: LearningEvent) -> bool:
    candidate_values = {
        "source_event_identity": analysis.identity,
        "market_data_revision": state.market_data_revision,
        "maturity": state.maturity,
        "reason_code": state.reason_code,
        "start_session": state.start_session.label if state.start_session else None,
        "target_session": state.target_session.label if state.target_session else None,
        "matures_at": _timestamp(state.matures_at) if state.matures_at else None,
    }
    return all(previous.payload.get(key) == value for key, value in candidate_values.items())


def _is_terminal(previous: LearningEvent | None, variant: str) -> bool:
    if previous is None:
        return False
    maturity = previous.payload.get("maturity")
    if maturity == "labeled":
        return variant == "as_first_known"
    if maturity == "unavailable":
        if variant == "as_first_known":
            return True
        # External calendar gaps and late/missing closes can be repaired by a
        # newer authoritative calendar/price snapshot for latest_official.
        return previous.payload.get("reason_code") == "INVALID_PREDICTION_TIMELINE"
    return False


# --------------------------------------------------------------------------- #
# Bounded retry with exponential backoff, jitter, and total time budget
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay_seconds: float = 0.5
    max_delay_seconds: float = 8.0
    total_budget_seconds: float = 45.0
    jitter_ratio: float = 0.2

    def __post_init__(self) -> None:
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 10:
            raise ValueError("max_attempts must be between 1 and 10")
        for name in ("base_delay_seconds", "max_delay_seconds", "total_budget_seconds"):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
            ):
                raise ValueError(f"{name} must be finite and non-negative")
        if self.max_delay_seconds < self.base_delay_seconds:
            raise ValueError("max_delay_seconds must be >= base_delay_seconds")
        if self.total_budget_seconds > MAX_ITEM_RETRY_BUDGET_SECONDS:
            raise ValueError("total_budget_seconds exceeds hard cap")
        if (
            isinstance(self.jitter_ratio, bool)
            or not isinstance(self.jitter_ratio, (int, float))
            or not math.isfinite(self.jitter_ratio)
            or not 0 <= self.jitter_ratio <= 1
        ):
            raise ValueError("jitter_ratio must be in [0, 1]")


def _is_psycopg_connection_error(exc: BaseException) -> bool:
    # Lazy MRO inspection avoids a top-level psycopg dependency while still
    # classifying OperationalError/InterfaceError (sqlstate may be None).
    return any(
        cls.__module__.startswith("psycopg")
        and cls.__name__ in {"OperationalError", "InterfaceError"}
        for cls in type(exc).__mro__
    )


def is_transient_error(exc: BaseException) -> bool:
    if isinstance(exc, DelayedOutcomeRunnerError):
        return exc.retryable
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    sqlstate = getattr(exc, "sqlstate", None)
    if isinstance(sqlstate, str) and sqlstate in _TRANSIENT_SQLSTATES:
        return True
    if _is_psycopg_connection_error(exc):
        return True
    if isinstance(exc, OSError) and exc.errno in _TRANSIENT_ERRNOS:
        return True
    return False


def execute_with_retry(
    operation: Callable[[int], T],
    *,
    policy: RetryPolicy,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    rng: random.Random | None = None,
) -> tuple[T, int]:
    """Run ``operation(attempt)`` with bounded retries; return ``(result, attempts)``."""

    jitter_rng = rng if rng is not None else random.Random()
    started = monotonic()
    for attempt in range(1, policy.max_attempts + 1):
        if attempt > 1 and monotonic() - started >= policy.total_budget_seconds:
            raise DelayedOutcomeRunnerError("retry_budget_exhausted", retryable=True)
        try:
            return operation(attempt), attempt
        except Exception as exc:
            if not is_transient_error(exc):
                raise
            if attempt >= policy.max_attempts:
                raise DelayedOutcomeRunnerError("retry_exhausted", retryable=True) from None
            exponential = min(
                policy.max_delay_seconds,
                policy.base_delay_seconds * (2 ** (attempt - 1)),
            )
            jitter = jitter_rng.uniform(-1.0, 1.0) * exponential * policy.jitter_ratio
            delay = min(policy.max_delay_seconds, max(0.0, exponential + jitter))
            remaining = policy.total_budget_seconds - (monotonic() - started)
            if remaining <= 0 or delay > remaining:
                raise DelayedOutcomeRunnerError("retry_budget_exhausted", retryable=True) from None
            if delay > 0:
                sleep(delay)
    raise DelayedOutcomeRunnerError("retry_exhausted", retryable=True)


def _safe_error_code(exc: BaseException) -> str:
    if isinstance(exc, DelayedOutcomeRunnerError):
        return _sanitize_code(exc.code)
    if isinstance(exc, LearningEventError):
        return "contract_validation_failed"
    return "unexpected_item_error"


# --------------------------------------------------------------------------- #
# Batch orchestration
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class RunnerConfig:
    tenant_id: str = "trustforge"
    market_data_variant: str = "as_first_known"
    horizons: tuple[str, ...] = ("T+1", "T+7", "T+14")
    default_limit: int = DEFAULT_LIMIT
    max_revisions_per_key: int = MAX_REVISIONS_PER_LOGICAL_KEY

    def __post_init__(self) -> None:
        _required_text(self.tenant_id, "tenant_id", max_bytes=256)
        if self.market_data_variant not in VARIANTS:
            raise ValueError("unsupported market_data_variant")
        if not self.horizons or any(h not in HORIZONS for h in self.horizons):
            raise ValueError("horizons must be a non-empty subset of T+1/T+7/T+14")
        if type(self.default_limit) is not int or not 1 <= self.default_limit <= MAX_LIMIT:
            raise ValueError("default_limit is out of bounds")
        if (
            type(self.max_revisions_per_key) is not int
            or not 1 <= self.max_revisions_per_key <= MAX_REVISIONS_PER_LOGICAL_KEY
        ):
            raise ValueError("max_revisions_per_key is out of bounds")


@dataclass(frozen=True)
class ObservationResult:
    action: str
    due: bool
    maturity: str | None
    reason_code: str | None
    matures_at: str | None
    outcome_id: str | None
    outcome_version: int | None
    append_status: str | None = None


class DelayedOutcomeRunner:
    """One-shot batch closer; isolates per-item failures and never fakes authority."""

    def __init__(
        self,
        *,
        store: OutcomeStateStorePort,
        authority: MarketDataAuthorityPort,
        config: RunnerConfig | None = None,
        retry_policy: RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
    ) -> None:
        self._store = store
        self._authority = authority
        self._config = config or RunnerConfig()
        self._retry_policy = retry_policy or RetryPolicy()
        self._sleep = sleep
        self._monotonic = monotonic
        self._rng = rng

    def _retry(
        self,
        operation: Callable[[int], T],
        *,
        budget_cap: float | None = None,
    ) -> tuple[T, int]:
        policy = self._retry_policy
        if budget_cap is not None:
            if budget_cap <= 0:
                raise DelayedOutcomeRunnerError("deadline_exceeded", retryable=True)
            policy = replace(policy, total_budget_seconds=min(policy.total_budget_seconds, budget_cap))
        return execute_with_retry(
            operation,
            policy=policy,
            sleep=self._sleep,
            monotonic=self._monotonic,
            rng=self._rng,
        )

    def _observe_one(
        self,
        analysis: LearningEvent,
        *,
        horizon: str,
        as_of: datetime,
        dry_run: bool,
    ) -> ObservationResult:
        config = self._config
        analysis_id, coin, _ = _validate_analysis(analysis, config.tenant_id)
        previous = self._store.current_outcome(
            tenant_id=config.tenant_id,
            analysis_id=analysis_id,
            horizon=horizon,
            contract_version=CONTRACT_VERSION,
            market_data_variant=config.market_data_variant,
        )
        if previous is not None:
            if previous.tenant_id != config.tenant_id or previous.kind != "delayed_outcome":
                raise LearningEventError("stored outcome tenant or kind mismatch")
            if _parse_datetime(previous.available_time, "previous available_time") > as_of:
                raise LearningEventError("as_of precedes current outcome revision")
            if _is_terminal(previous, config.market_data_variant):
                return ObservationResult(
                    action="already_terminal",
                    due=True,
                    maturity=str(previous.payload.get("maturity")),
                    reason_code=previous.payload.get("reason_code"),
                    matures_at=previous.payload.get("matures_at"),
                    outcome_id=str(previous.payload.get("outcome_id")),
                    outcome_version=previous.revision,
                )
            if previous.revision >= config.max_revisions_per_key:
                raise DelayedOutcomeRunnerError("revision_budget_exceeded")

        calendar = self._authority.calendar_for(coin, as_of=as_of)
        if calendar is None:
            raise DelayedOutcomeRunnerError("calendar_unconfigured")
        _validate_production_calendar(calendar, self._authority.authority_id)

        # Resolve sessions once so only the exact start/target labels are fetched.
        resolved, pre_maturity, pre_reason = _resolve_sessions(
            analysis, calendar=calendar, horizon=horizon, labeled_at=as_of
        )
        if resolved is None:
            state = _empty_state(calendar, config.market_data_variant, pre_maturity, pre_reason)
        else:
            start_session, target_session = resolved
            target_matures_at = _parse_datetime(
                target_session.scheduled_close_at or "", "target close"
            ) + timedelta(hours=calendar.publication_lag_hours)
            if as_of < target_matures_at:
                return ObservationResult(
                    action="not_due",
                    due=False,
                    maturity="pending",
                    reason_code="WAITING_OFFICIAL_CLOSE",
                    matures_at=_timestamp(target_matures_at),
                    outcome_id=str(previous.payload["outcome_id"]) if previous else None,
                    outcome_version=previous.revision if previous else None,
                )
            snapshot = self._authority.price_snapshot(
                coin,
                (start_session.label, target_session.label),
                as_of=as_of,
            )
            state = compute_outcome_state(
                analysis,
                tenant_id=config.tenant_id,
                calendar=calendar,
                snapshot=snapshot,
                horizon=horizon,
                variant=config.market_data_variant,
                labeled_at=as_of,
                as_of=as_of,
                predecessor=previous,
                authority_id=self._authority.authority_id,
            )

        matures_iso = _timestamp(state.matures_at) if state.matures_at else None
        due = state.maturity == "unavailable" or (
            state.matures_at is not None and as_of >= state.matures_at
        )
        if not due:
            return ObservationResult(
                action="not_due",
                due=False,
                maturity=state.maturity,
                reason_code=state.reason_code,
                matures_at=matures_iso,
                outcome_id=str(previous.payload["outcome_id"]) if previous else None,
                outcome_version=previous.revision if previous else None,
            )
        if previous is not None and _same_observation(previous, state, analysis):
            return ObservationResult(
                action="idempotent",
                due=True,
                maturity=state.maturity,
                reason_code=state.reason_code,
                matures_at=matures_iso,
                outcome_id=str(previous.payload["outcome_id"]),
                outcome_version=previous.revision,
                append_status="idempotent",
            )

        version = 1 if previous is None else previous.revision + 1
        event = build_delayed_outcome_event(
            analysis,
            tenant_id=config.tenant_id,
            authority_id=self._authority.authority_id,
            calendar=calendar,
            horizon=horizon,
            variant=config.market_data_variant,
            state=state,
            labeled_at=as_of,
            as_of=as_of,
            outcome_version=version,
            predecessor=previous,
        )
        action = "supersede" if previous is not None else "create"
        if dry_run:
            return ObservationResult(
                action=action,
                due=True,
                maturity=state.maturity,
                reason_code=state.reason_code,
                matures_at=matures_iso,
                outcome_id=str(event.payload["outcome_id"]),
                outcome_version=version,
            )
        append_status = self._store.append(event)
        if append_status not in {"created", "idempotent"}:
            raise TransientStoreError("append_unconfirmed")
        return ObservationResult(
            action="idempotent" if append_status == "idempotent" else action,
            due=True,
            maturity=state.maturity,
            reason_code=state.reason_code,
            matures_at=matures_iso,
            outcome_id=str(event.payload["outcome_id"]),
            outcome_version=version,
            append_status=append_status,
        )

    def run(
        self,
        *,
        as_of: datetime,
        limit: int | None = None,
        dry_run: bool = False,
        horizons: Sequence[str] | None = None,
        deadline_seconds: float = DEFAULT_BATCH_DEADLINE_SECONDS,
    ) -> dict[str, Any]:
        config = self._config
        validate_production_authority(self._authority)
        if as_of.tzinfo is None:
            raise DelayedOutcomeRunnerError("invalid_as_of")
        as_of = as_of.astimezone(timezone.utc)
        effective_limit = config.default_limit if limit is None else limit
        if type(effective_limit) is not int or not 1 <= effective_limit <= MAX_LIMIT:
            raise DelayedOutcomeRunnerError("invalid_limit")
        selected_horizons = tuple(horizons) if horizons is not None else config.horizons
        if not selected_horizons or any(h not in HORIZONS for h in selected_horizons):
            raise DelayedOutcomeRunnerError("invalid_horizon")
        if type(dry_run) is not bool:
            raise DelayedOutcomeRunnerError("invalid_dry_run")
        if (
            isinstance(deadline_seconds, bool)
            or not isinstance(deadline_seconds, (int, float))
            or not math.isfinite(deadline_seconds)
            or not 0 < deadline_seconds <= MAX_BATCH_DEADLINE_SECONDS
        ):
            raise DelayedOutcomeRunnerError("invalid_configuration")

        batch_started = self._monotonic()
        list_attempts = 0
        try:
            predictions, list_attempts = self._retry(
                lambda _attempt: self._store.list_predictions(
                    tenant_id=config.tenant_id,
                    as_of=as_of,
                    limit=effective_limit,
                    horizons=selected_horizons,
                    market_data_variant=config.market_data_variant,
                )
            )
        except Exception as exc:
            code = _safe_error_code(exc)
            logger.error(
                "delayed_outcomes batch_status=prediction_source_failed error_code=%s", code
            )
            return _summary(
                status=code if code == "store_unconfigured" else "failed",
                dry_run=dry_run, as_of=as_of, config=config, effective_limit=effective_limit,
                predictions_scanned=0, due_by_horizon=Counter(), actions=Counter(),
                closed=0, failed=1, errors=[{"scope": "list_predictions", "error_code": code}],
                dry_run_items=[], list_attempts=list_attempts, batch_error=code,
            )

        eligible = [
            ev for ev in predictions
            if ev.payload.get("event_type") == "analysis-quality.v1"
            and ev.payload.get("failure", {}).get("status", "complete") == "complete"
        ]
        skipped_ineligible = len(predictions) - len(eligible)
        due_by_horizon: Counter[str] = Counter()
        actions: Counter[str] = Counter()
        errors: list[dict[str, str]] = []
        dry_run_items: list[dict[str, Any]] = []
        closed = 0
        unprocessed = 0
        store_unconfigured = False

        for index, analysis in enumerate(eligible):
            analysis_id = str(analysis.payload.get("analysis_id", ""))
            analysis_digest = _short_digest(analysis_id)
            for horizon_index, horizon in enumerate(selected_horizons):
                remaining_batch = deadline_seconds - (self._monotonic() - batch_started)
                if remaining_batch <= 0:
                    unprocessed = (len(eligible) - index) * len(selected_horizons) - horizon_index
                    break
                try:
                    result, attempts = self._retry(
                        lambda _attempt, ev=analysis, h=horizon: self._observe_one(
                            ev, horizon=h, as_of=as_of, dry_run=dry_run
                        ),
                        budget_cap=remaining_batch,
                    )
                except Exception as exc:
                    code = _safe_error_code(exc)
                    if code == "store_unconfigured":
                        store_unconfigured = True
                    if code == "deadline_exceeded":
                        unprocessed = (len(eligible) - index) * len(selected_horizons) - horizon_index
                        break
                    actions["failed"] += 1
                    errors.append(
                        {"analysis_digest": analysis_digest, "horizon": horizon, "error_code": code}
                    )
                    logger.warning(
                        "delayed_outcomes item_status=failed analysis_digest=%s horizon=%s error_code=%s",
                        analysis_digest, horizon, code,
                    )
                    continue

                actions[result.action] += 1
                if result.due:
                    due_by_horizon[horizon] += 1
                if result.maturity == "labeled" and result.action in {"create", "supersede"} and not dry_run:
                    closed += 1
                if dry_run:
                    dry_run_items.append(
                        {
                            "analysis_digest": analysis_digest, "horizon": horizon,
                            "due": result.due, "action": result.action,
                            "maturity": result.maturity, "reason_code": result.reason_code,
                            "matures_at": result.matures_at, "outcome_version": result.outcome_version,
                        }
                    )
                logger.info(
                    "delayed_outcomes item_status=%s analysis_digest=%s horizon=%s "
                    "maturity=%s outcome_version=%s attempts=%s dry_run=%s",
                    result.action, analysis_digest, horizon, result.maturity,
                    result.outcome_version, attempts, dry_run,
                )
            if unprocessed:
                break

        failed = actions["failed"]
        deadline_hit = unprocessed > 0
        batch_error = "store_unconfigured" if store_unconfigured else None
        if store_unconfigured:
            status = "store_unconfigured"
        elif deadline_hit:
            status = "deadline_exceeded"
            batch_error = "deadline_exceeded"
        else:
            status = "completed" if failed == 0 else "completed_with_failures"
        summary = _summary(
            status=status, dry_run=dry_run, as_of=as_of, config=config,
            effective_limit=effective_limit, predictions_scanned=len(predictions),
            due_by_horizon=due_by_horizon, actions=actions, closed=closed, failed=failed,
            errors=errors, dry_run_items=dry_run_items, list_attempts=list_attempts,
            batch_error=batch_error, skipped_ineligible=skipped_ineligible, unprocessed=unprocessed,
        )
        logger.info(
            "delayed_outcomes batch_status=%s dry_run=%s scanned=%s due=%s "
            "created=%s superseded=%s closed=%s idempotent=%s failed=%s unprocessed=%s",
            status, dry_run, len(predictions), sum(due_by_horizon.values()),
            summary["created"], summary["superseded"], closed, summary["idempotent"],
            failed, unprocessed,
        )
        return summary


def _resolve_sessions(
    analysis: LearningEvent,
    *,
    calendar: VenueCalendar,
    horizon: str,
    labeled_at: datetime,
) -> tuple[tuple[CalendarSession, CalendarSession] | None, str, str | None]:
    prediction_event = _parse_datetime(analysis.event_time, "prediction event_time")
    prediction_available = _parse_datetime(analysis.available_time, "prediction available_time")
    if prediction_event > prediction_available:
        return None, "unavailable", "INVALID_PREDICTION_TIMELINE"
    try:
        resolved = calendar.resolve(prediction_available, HORIZONS[horizon])
    except CalendarGapError as exc:
        local_today = labeled_at.astimezone(ZoneInfo(calendar.timezone)).date().isoformat()
        if exc.session_label >= local_today:
            return None, "pending", "NOT_MATURE"
        return None, "unavailable", "CALENDAR_GAP"
    if resolved is None:
        return None, "pending", "NOT_MATURE"
    return resolved, "pending", None


def _empty_state(
    calendar: VenueCalendar,
    variant: str,
    maturity: str,
    reason: str | None,
) -> _OutcomeState:
    return _OutcomeState(
        maturity, reason, None, None, None, None, None, None,
        _market_data_revision(calendar, variant, None, None),
    )


def _summary(
    *,
    status: str,
    dry_run: bool,
    as_of: datetime,
    config: RunnerConfig,
    effective_limit: int,
    predictions_scanned: int,
    due_by_horizon: Counter[str],
    actions: Counter[str],
    closed: int,
    failed: int,
    errors: list[dict[str, str]],
    dry_run_items: list[dict[str, Any]],
    list_attempts: int,
    batch_error: str | None,
    skipped_ineligible: int = 0,
    unprocessed: int = 0,
) -> dict[str, Any]:
    would_create = actions["create"] if dry_run else 0
    would_supersede = actions["supersede"] if dry_run else 0
    would_close = sum(
        1
        for item in dry_run_items
        if item["due"] and item["maturity"] == "labeled" and item["action"] in {"create", "supersede"}
    ) if dry_run else 0
    summary: dict[str, Any] = {
        "status": status,
        "dry_run": dry_run,
        "as_of": _timestamp(as_of),
        "contract_version": CONTRACT_VERSION,
        "market_data_variant": config.market_data_variant,
        "limit": effective_limit,
        "predictions_scanned": predictions_scanned,
        "skipped_ineligible": skipped_ineligible,
        "unprocessed": unprocessed,
        "due_by_horizon": {h: due_by_horizon[h] for h in config.horizons},
        "created": 0 if dry_run else actions["create"],
        "superseded": 0 if dry_run else actions["supersede"],
        "closed": closed,
        "would_create": would_create,
        "would_supersede": would_supersede,
        "would_close": would_close,
        "idempotent": actions["idempotent"],
        "already_terminal": actions["already_terminal"],
        "not_due": actions["not_due"],
        "failed": failed,
        "errors": errors,
        "list_attempts": list_attempts,
    }
    if dry_run:
        summary["dry_run_items"] = dry_run_items
    if batch_error is not None:
        summary["batch_error"] = batch_error
    return summary


# --------------------------------------------------------------------------- #
# PostgreSQL DML-only idempotent store (schema provisioned by CDO)
# --------------------------------------------------------------------------- #


def _translate_store_exception(exc: BaseException) -> BaseException:
    if isinstance(exc, (LearningEventError, DelayedOutcomeRunnerError)):
        return exc
    sqlstate = getattr(exc, "sqlstate", None)
    if isinstance(sqlstate, str) and sqlstate in _UNCONFIGURED_SQLSTATES:
        return DelayedOutcomeRunnerError("store_unconfigured")
    if is_transient_error(exc):
        return TransientStoreError()
    return DelayedOutcomeRunnerError("store_error")


def _decode_stored_event(raw: Any) -> LearningEvent:
    if isinstance(raw, (dict, list)):
        raw = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if not isinstance(raw, (str, bytes)):
        raise LearningEventError("stored learning event is invalid")
    return deserialize_learning_event(raw)


_RUNTIME_PAYLOAD_KEYS = frozenset({"labeled_at", "canonical_as_of"})


def _semantically_equivalent_outcome(existing: LearningEvent, candidate: LearningEvent) -> bool:
    """Same logical outcome revision ignoring per-execution wall-clock stamps."""

    if (
        existing.kind != "delayed_outcome"
        or candidate.kind != "delayed_outcome"
        or existing.identity != candidate.identity
        or existing.tenant_id != candidate.tenant_id
        or existing.entity_id != candidate.entity_id
        or existing.revision != candidate.revision
        or existing.event_time != candidate.event_time
    ):
        return False
    existing_payload = {k: v for k, v in existing.payload.items() if k not in _RUNTIME_PAYLOAD_KEYS}
    candidate_payload = {k: v for k, v in candidate.payload.items() if k not in _RUNTIME_PAYLOAD_KEYS}
    existing_record = {
        k: v for k, v in existing.provenance["source_record"].items() if k != "payload_checksum"
    }
    candidate_record = {
        k: v for k, v in candidate.provenance["source_record"].items() if k != "payload_checksum"
    }
    return (
        canonical_integrity_checksum(existing_payload) == canonical_integrity_checksum(candidate_payload)
        and canonical_integrity_checksum(existing_record) == canonical_integrity_checksum(candidate_record)
    )


class PostgresDelayedOutcomeStore:
    """Append-only Cloud SQL store with constraint-backed revision idempotency.

    Expects ``trustforge.learning_events`` to be provisioned out-of-process by
    CDO with ``PRIMARY KEY (identity)`` and ``UNIQUE (logical_key, revision)``.
    No DDL is executed here.
    """

    def __init__(self, connect: Callable[[], Any]) -> None:
        if not callable(connect):
            raise ValueError("connect must be callable")
        self._connect = connect

    def append(self, event: LearningEvent) -> str:
        encoded = serialize_learning_event(event)
        if len(encoded.encode("utf-8")) > MAX_SNAPSHOT_BYTES:
            raise LearningEventError("learning event exceeds size limit")
        if event.kind == "delayed_outcome":
            key = logical_outcome_key(
                tenant_id=event.tenant_id,
                analysis_id=str(event.payload["analysis_id"]),
                horizon=str(event.payload["horizon"]),
                contract_version=str(event.payload["contract_version"]),
                market_data_variant=str(event.payload["market_data_variant"]),
            )
        else:
            key = canonical_integrity_checksum(
                {
                    "tenant_id": event.tenant_id,
                    "kind": event.kind,
                    "entity_id": event.entity_id,
                }
            )
        try:
            with self._connect() as conn:
                cursor = conn.execute(
                    "INSERT INTO trustforge.learning_events "
                    "(identity, tenant_id, kind, entity_id, revision, logical_key, "
                    "available_time, event_json) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT DO NOTHING",
                    (
                        event.identity,
                        event.tenant_id,
                        event.kind,
                        event.entity_id,
                        event.revision,
                        key,
                        event.available_time,
                        encoded,
                    ),
                )
                if cursor.rowcount == 1:
                    return "created"
                row = conn.execute(
                    "SELECT event_json FROM trustforge.learning_events WHERE identity = %s",
                    (event.identity,),
                ).fetchone()
                if row is None and event.kind == "delayed_outcome":
                    row = conn.execute(
                        "SELECT event_json FROM trustforge.learning_events "
                        "WHERE logical_key = %s AND revision = %s",
                        (key, event.revision),
                    ).fetchone()
        except Exception as exc:
            raise _translate_store_exception(exc) from None
        if row is not None:
            existing = _decode_stored_event(row[0])
            if serialize_learning_event(existing) == encoded or _semantically_equivalent_outcome(
                existing, event
            ):
                return "idempotent"
            if existing.identity == event.identity:
                raise LearningEventError("learning event identity conflict")
        # A different identity already holds (logical_key, revision): re-read and converge.
        raise TransientStoreError("concurrent_outcome_revision")

    def current_outcome(
        self,
        *,
        tenant_id: str,
        analysis_id: str,
        horizon: str,
        contract_version: str,
        market_data_variant: str,
    ) -> LearningEvent | None:
        key = logical_outcome_key(
            tenant_id=tenant_id,
            analysis_id=analysis_id,
            horizon=horizon,
            contract_version=contract_version,
            market_data_variant=market_data_variant,
        )
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT event_json FROM trustforge.learning_events "
                    "WHERE logical_key = %s AND tenant_id = %s AND kind = 'delayed_outcome' "
                    "ORDER BY revision DESC LIMIT 1",
                    (key, tenant_id),
                ).fetchone()
        except Exception as exc:
            raise _translate_store_exception(exc) from None
        if row is None:
            return None
        event = _decode_stored_event(row[0])
        if (
            event.tenant_id != tenant_id
            or event.kind != "delayed_outcome"
            or event.payload.get("analysis_id") != analysis_id
            or event.payload.get("horizon") != horizon
            or event.payload.get("contract_version") != contract_version
            or event.payload.get("market_data_variant") != market_data_variant
        ):
            raise LearningEventError("stored outcome logical key mismatch")
        return event

    def list_predictions(
        self,
        *,
        tenant_id: str,
        as_of: datetime,
        limit: int,
        horizons: tuple[str, ...] = ("T+1", "T+7", "T+14"),
        market_data_variant: str = "as_first_known",
    ) -> list[LearningEvent]:
        if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
            raise DelayedOutcomeRunnerError("invalid_limit")
        if not horizons or any(h not in HORIZONS for h in horizons) or market_data_variant not in VARIANTS:
            raise DelayedOutcomeRunnerError("invalid_configuration")
        # Exclude predictions already terminal on every requested horizon for this
        # variant so >limit backlogs cannot starve newly matured predictions.
        terminal_sql = (
            "(o.event_json->'payload'->>'maturity' = 'labeled' AND %s = 'as_first_known') "
            "OR (o.event_json->'payload'->>'maturity' = 'unavailable' AND "
            "(%s = 'as_first_known' OR o.event_json->'payload'->>'reason_code' "
            "NOT IN ('LATE_AFTER_CUTOFF', 'CALENDAR_GAP')))"
        )
        sql = (
            "SELECT p.event_json FROM trustforge.learning_events AS p "
            "WHERE p.kind = 'historical_non_evidentiary' AND p.tenant_id = %s "
            "AND p.available_time <= %s "
            "AND p.event_json->'payload'->>'event_type' = 'analysis-quality.v1' "
            "AND COALESCE(p.event_json->'payload'->'failure'->>'status', 'complete') = 'complete' "
            "AND (SELECT COUNT(DISTINCT o.event_json->'payload'->>'horizon') "
            "FROM trustforge.learning_events AS o "
            "WHERE o.kind = 'delayed_outcome' AND o.tenant_id = p.tenant_id "
            "AND o.event_json->'payload'->>'analysis_id' = p.event_json->'payload'->>'analysis_id' "
            "AND o.event_json->'payload'->>'market_data_variant' = %s "
            "AND o.event_json->'payload'->>'horizon' = ANY(%s) "
            f"AND ({terminal_sql})) < %s "
            "ORDER BY p.available_time DESC, p.entity_id ASC LIMIT %s"
        )
        params = (
            tenant_id, _timestamp(as_of), market_data_variant, list(horizons),
            market_data_variant, market_data_variant, len(horizons), limit,
        )
        try:
            with self._connect() as conn:
                rows = conn.execute(sql, params).fetchall()
        except Exception as exc:
            raise _translate_store_exception(exc) from None
        latest_by_id: dict[str, LearningEvent] = {}
        for row in rows:
            event = _decode_stored_event(row[0])
            if event.tenant_id != tenant_id or event.kind != "historical_non_evidentiary":
                raise LearningEventError("stored prediction tenant or kind mismatch")
            if (
                event.payload.get("event_type") != "analysis-quality.v1"
                or event.payload.get("failure", {}).get("status", "complete") != "complete"
            ):
                continue
            analysis_id = str(event.payload["analysis_id"])
            current = latest_by_id.get(analysis_id)
            if current is None or _parse_datetime(
                event.available_time, "prediction available_time"
            ) > _parse_datetime(current.available_time, "prediction available_time"):
                latest_by_id[analysis_id] = event
        ordered = sorted(latest_by_id.values(), key=lambda ev: ev.identity)
        ordered.sort(
            key=lambda ev: _parse_datetime(ev.available_time, "available_time"), reverse=True
        )
        return ordered[:limit]


def validate_production_delayed_outcome(
    event: LearningEvent,
    *,
    source_analysis: LearningEvent,
    trusted_authority: MarketDataAuthorityPort,
    predecessor: LearningEvent | None = None,
) -> None:
    """Fail-closed canonical validation of a runner outcome against live authority.

    Re-fetches the PIT calendar and price snapshot from ``trusted_authority`` at
    the event's ``as_of_time`` and requires byte-exact canonical recomputation.
    """

    validate_production_authority(trusted_authority)
    source_record = event.provenance.get("source_record")
    if (
        event.kind != "delayed_outcome"
        or event.provenance.get("source") != PROVENANCE_SOURCE
        or not isinstance(source_record, Mapping)
        or source_record.get("fixture_only") is not False
        or source_record.get("authority_id") != trusted_authority.authority_id
    ):
        raise LearningEventError("production delayed outcome provenance is invalid")
    payload = event.payload
    if (
        payload.get("event_type") != CONTRACT_VERSION
        or payload.get("classification") != "non_evidentiary_outcome"
        or payload.get("eligible_as_evidence") is not False
        or not isinstance(payload.get("identity_inputs"), Mapping)
        or _outcome_id(payload["identity_inputs"]) != payload.get("outcome_id")
        or event.entity_id != payload.get("outcome_id")
    ):
        raise LearningEventError("production delayed outcome identity is invalid")
    _, coin, direction = _validate_analysis(source_analysis, event.tenant_id)
    calendar_manifest = source_record.get("calendar_manifest")
    if (
        not isinstance(calendar_manifest, Mapping)
        or source_record.get("prediction_direction") != direction
        or source_record.get("analysis_identity") != source_analysis.identity
        or payload.get("source_event_identity") != source_analysis.identity
        or event.event_time != source_analysis.event_time
    ):
        raise LearningEventError("source analysis semantic binding is invalid")
    as_of = _parse_datetime(event.as_of_time, "outcome as_of_time")
    labeled_at = _parse_datetime(event.available_time, "outcome available_time")
    auth_calendar = trusted_authority.calendar_for(coin, as_of=as_of)
    if (
        auth_calendar is None
        or auth_calendar.manifest_digest != canonical_integrity_checksum(calendar_manifest)
    ):
        raise LearningEventError("calendar manifest is not trusted for source analysis instrument")
    _validate_production_calendar(auth_calendar, trusted_authority.authority_id)
    selected = source_record.get("selected_prices")
    if not isinstance(selected, Mapping) or set(selected) != {"start", "target"}:
        raise LearningEventError("canonical selected prices are invalid")
    labels = tuple(
        label for label in (payload.get("start_session"), payload.get("target_session"))
        if isinstance(label, str)
    )
    auth_snapshot = (
        trusted_authority.price_snapshot(coin, labels, as_of=as_of) if labels else None
    )
    horizon = str(payload.get("horizon"))
    variant = str(payload.get("market_data_variant"))
    state = compute_outcome_state(
        source_analysis, tenant_id=event.tenant_id, calendar=auth_calendar,
        snapshot=auth_snapshot, horizon=horizon, variant=variant,
        labeled_at=labeled_at, as_of=as_of, predecessor=predecessor,
        authority_id=trusted_authority.authority_id,
    )
    if dict(selected) != {
        "start": _price_manifest(state.start_price),
        "target": _price_manifest(state.target_price),
    }:
        raise LearningEventError("selected prices do not match authoritative snapshot selection")
    expected = build_delayed_outcome_event(
        source_analysis, tenant_id=event.tenant_id, authority_id=trusted_authority.authority_id,
        calendar=auth_calendar, horizon=horizon, variant=variant, state=state,
        labeled_at=labeled_at, as_of=as_of, outcome_version=event.revision, predecessor=predecessor,
    )
    if serialize_learning_event(expected) != serialize_learning_event(event):
        raise LearningEventError("production outcome does not match authoritative recomputation")


_AUTHORITY_FACTORIES: dict[str, Callable[[Mapping[str, str]], MarketDataAuthorityPort]] = {}


def register_market_data_authority(
    name: str,
    factory: Callable[[Mapping[str, str]], MarketDataAuthorityPort] | None,
) -> None:
    """Register (or clear with ``None``) an approved production authority factory."""

    if _has_forbidden_token(name) or not name.strip() or len(name.encode("utf-8")) > 128:
        raise ValueError("authority name is not a valid production identifier")
    if factory is None:
        _AUTHORITY_FACTORIES.pop(name, None)
        return
    if not callable(factory):
        raise ValueError("authority factory must be callable")
    _AUTHORITY_FACTORIES[name] = factory


def resolve_market_data_authority(
    environ: Mapping[str, str] | None = None,
) -> MarketDataAuthorityPort | None:
    """Return a registered production authority, or ``None`` (fail closed).

    No production provider/asset scope is approved yet (#501 §9.1), so the
    registry is empty by default and the CLI reports ``authority_unconfigured``.
    """

    env = os.environ if environ is None else environ
    selector = env.get(AUTHORITY_ENV, "").strip()
    if not selector or _normalize_identifier(selector) in {"none", "off", "disabled"}:
        return None
    if _has_forbidden_token(selector):
        logger.warning("delayed_outcomes authority_selector_rejected reason=non_production_authority")
        return None
    factory = _AUTHORITY_FACTORIES.get(selector)
    if factory is None:
        logger.warning("delayed_outcomes authority_selector_unavailable")
        return None
    try:
        authority = factory(env)
        validate_production_authority(authority)
    except DelayedOutcomeRunnerError:
        logger.warning("delayed_outcomes authority_factory_rejected")
        return None
    return authority
