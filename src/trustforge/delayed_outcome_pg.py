"""PostgreSQL DML-only store for delayed outcome orchestration (#1115 R3).

Split out of ``delayed_outcome_runner`` to keep module size bounded.  Candidate
selection uses earliest-deadline-first (EDF) ordering over non-terminal
horizons backed by an expression index on ``source_event_identity`` (never a
full-table JSON scan), plus deterministic hourly hash-bucket rotation for
``latest_official`` revision monitoring.  No DDL is executed here.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any, Callable, Mapping

from .delayed_outcome_runner import (
    CONTRACT_VERSION,
    HORIZONS,
    MAX_LIMIT,
    MAX_SNAPSHOT_BYTES,
    VARIANTS,
    DelayedOutcomeRunnerError,
    TransientStoreError,
    _parse_datetime,
    _timestamp,
    is_complete_analysis_event,
    is_transient_error,
    logical_outcome_key,
    outcome_logical_key_fields,
)
from .learning_event_contract import (
    LearningEvent,
    LearningEventError,
    canonical_integrity_checksum,
    deserialize_learning_event,
    serialize_learning_event,
)

DEFAULT_REVISION_WINDOW_DAYS = 45
DEFAULT_REVISION_BUCKETS = 24
_UNCONFIGURED_SQLSTATES = frozenset({"42P01", "42501", "3D000", "3F000", "28P01", "28000"})
_RUNTIME_PAYLOAD_KEYS = frozenset({"labeled_at", "canonical_as_of"})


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


def _has_valid_stored_outcome_timeline(event: LearningEvent) -> bool:
    """Reject corrupt rows (e.g. labeled before maturity) during convergence."""

    try:
        labeled_at = _parse_datetime(event.available_time, "available_time")
        as_of = _parse_datetime(event.as_of_time, "as_of_time")
        observed_at = _parse_datetime(event.provenance.get("observed_at"), "observed_at")
        if (
            observed_at != labeled_at
            or event.payload.get("labeled_at") != event.available_time
            or labeled_at > as_of
        ):
            return False
        if event.payload.get("maturity") == "labeled":
            matures_at = _parse_datetime(event.payload.get("matures_at"), "matures_at")
            if labeled_at < matures_at:
                return False
            selected = event.provenance["source_record"].get("selected_prices")
            if not isinstance(selected, Mapping):
                return False
            for endpoint in ("start", "target"):
                price = selected.get(endpoint)
                if not isinstance(price, Mapping) or _parse_datetime(
                    price.get("available_at"), "price available_at"
                ) > labeled_at:
                    return False
        return True
    except (LearningEventError, KeyError, TypeError, AttributeError):
        return False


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
        or not isinstance(existing.provenance.get("source_record"), Mapping)
        or not isinstance(candidate.provenance.get("source_record"), Mapping)
        or not _has_valid_stored_outcome_timeline(existing)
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


def _candidate_cte(
    *,
    tenant_id: str,
    as_of: datetime,
    horizons: tuple[str, ...],
    market_data_variant: str,
    bucket_extra: str = "",
) -> tuple[str, tuple[Any, ...]]:
    """Index-backed candidate CTE using ``idx_learning_events_outcome_source``.

    ``next_due_at`` covers unobserved/pending horizons (lower-bound maturity)
    plus recoverable ``unavailable`` horizons (1h after they were recorded).
    Labeled and permanently unavailable horizons are excluded.  Placeholder
    order is fixed at $1..$9 (+ $10..$13 when ``bucket_extra`` is present).
    """

    terminal_probe = (
        "EXISTS (SELECT 1 FROM trustforge.learning_events AS o "
        "WHERE o.kind = 'delayed_outcome' AND o.tenant_id = p.tenant_id "
        "AND o.event_json->'payload'->>'source_event_identity' = p.identity "
        "AND o.event_json->'payload'->>'market_data_variant' = %s "
        "AND o.event_json->'payload'->>'contract_version' = %s "
        "AND o.event_json->'payload'->>'horizon' = r.horizon "
        "AND ((o.event_json->'payload'->>'maturity' = 'labeled' AND %s = 'as_first_known') "
        "OR (o.event_json->'payload'->>'maturity' = 'unavailable' "
        "AND o.event_json->'payload'->>'reason_code' <> 'CALENDAR_GAP' "
        "AND (%s = 'as_first_known' "
        "OR o.event_json->'payload'->>'reason_code' <> 'LATE_AFTER_CUTOFF'))))"
    )
    schedule_lateral = (
        "LEFT JOIN LATERAL (SELECT MIN(CASE "
        "WHEN o.identity IS NULL OR o.event_json->'payload'->>'maturity' = 'pending' "
        "THEN p.available_time + CASE r.horizon "
        "WHEN 'T+1' THEN INTERVAL '1 day' WHEN 'T+7' THEN INTERVAL '7 days' "
        "ELSE INTERVAL '14 days' END "
        "WHEN o.event_json->'payload'->>'maturity' = 'unavailable' "
        "THEN o.available_time + INTERVAL '1 hour' ELSE NULL END) AS next_due_at, "
        "BOOL_OR(o.identity IS NULL OR o.event_json->'payload'->>'maturity' = 'pending') "
        "AS has_fresh_due FROM req r "
        "LEFT JOIN LATERAL (SELECT o.identity, o.available_time, o.event_json "
        "FROM trustforge.learning_events AS o "
        "WHERE o.kind = 'delayed_outcome' AND o.tenant_id = p.tenant_id "
        "AND o.event_json->'payload'->>'source_event_identity' = p.identity "
        "AND o.event_json->'payload'->>'market_data_variant' = %s "
        "AND o.event_json->'payload'->>'contract_version' = %s "
        "AND o.event_json->'payload'->>'horizon' = r.horizon "
        "ORDER BY o.revision DESC LIMIT 1) o ON TRUE "
        "WHERE o.identity IS NULL OR NOT ("
        "o.event_json->'payload'->>'maturity' = 'labeled' "
        "OR (o.event_json->'payload'->>'maturity' = 'unavailable' "
        "AND o.event_json->'payload'->>'reason_code' NOT IN ('LATE_AFTER_CUTOFF', 'CALENDAR_GAP')))"
        ") sched ON TRUE"
    )
    cte = (
        "WITH req AS (SELECT unnest(%s::text[]) AS horizon), "
        "candidates AS (SELECT p.identity, p.available_time, p.event_json, "
        f"(SELECT COUNT(*) FROM req r WHERE {terminal_probe}) AS terminal_count, "
        "sched.next_due_at, COALESCE(sched.has_fresh_due, FALSE) AS has_fresh_due "
        f"FROM trustforge.learning_events AS p {schedule_lateral} "
        "WHERE p.kind = 'historical_non_evidentiary' AND p.tenant_id = %s "
        "AND p.available_time <= %s "
        "AND p.event_json->'payload'->>'event_type' = 'analysis-quality.v1' "
        "AND (p.event_json->'payload'->'failure' IS NULL OR ("
        "jsonb_typeof(p.event_json->'payload'->'failure') = 'object' "
        f"AND COALESCE(p.event_json->'payload'->'failure'->>'status', 'complete') = 'complete'))"
        f"{bucket_extra})"
    )
    params = (
        list(horizons),
        market_data_variant, CONTRACT_VERSION, market_data_variant, market_data_variant,
        market_data_variant, CONTRACT_VERSION,
        tenant_id,
        _timestamp(as_of),
    )
    return cte, params


def _due_query(
    *, tenant_id: str, as_of: datetime, limit: int,
    horizons: tuple[str, ...], market_data_variant: str,
) -> tuple[str, tuple[Any, ...]]:
    cte, params = _candidate_cte(
        tenant_id=tenant_id, as_of=as_of, horizons=horizons, market_data_variant=market_data_variant
    )
    sql = (
        f"{cte} SELECT event_json FROM candidates "
        "WHERE terminal_count < %s AND next_due_at <= %s "
        "ORDER BY has_fresh_due DESC, next_due_at ASC, available_time ASC, identity ASC LIMIT %s"
    )
    return sql, (*params, len(horizons), _timestamp(as_of), limit)


def _bucket_query(
    *, tenant_id: str, as_of: datetime, horizons: tuple[str, ...],
    market_data_variant: str, revision_window_days: int, revision_buckets: int,
    count_only: bool = False, limit: int = 0, offset: int = 0,
) -> tuple[str, tuple[Any, ...]]:
    """Count or page non-due candidates in the current hourly hash bucket.

    $10..$13 bind ``(as_of_iso, revision_window_days, revision_buckets,
    bucket_index)`` in exact SQL placeholder order.  Paging uses
    ``OFFSET (visit * page_size) % total`` so stride always equals page size.
    """

    bucket_extra = (
        " AND p.available_time >= %s::timestamptz - (%s * INTERVAL '1 day') "
        "AND MOD(('x' || SUBSTR(MD5(p.identity), 1, 7))::BIT(28)::INT, %s) = %s"
    )
    as_of_iso = _timestamp(as_of)
    bucket_index = int(as_of.astimezone(timezone.utc).timestamp() // 3600) % revision_buckets
    cte, base_params = _candidate_cte(
        tenant_id=tenant_id, as_of=as_of, horizons=horizons, market_data_variant=market_data_variant,
        bucket_extra=bucket_extra,
    )
    bucket_params = (
        *base_params, as_of_iso, revision_window_days, revision_buckets, bucket_index,
    )
    where_tail = "WHERE terminal_count < %s AND (next_due_at IS NULL OR next_due_at > %s)"
    if count_only:
        sql = f"{cte} SELECT COUNT(*) FROM candidates {where_tail}"
        return sql, (*bucket_params, len(horizons), as_of_iso)
    sql = (
        f"{cte} SELECT event_json FROM candidates {where_tail} "
        "ORDER BY available_time ASC, identity ASC LIMIT %s OFFSET %s"
    )
    return sql, (*bucket_params, len(horizons), as_of_iso, limit, offset)


class PostgresDelayedOutcomeStore:
    """Append-only Cloud SQL store with constraint-backed revision idempotency.

    Expects ``trustforge.learning_events`` to be provisioned out-of-process by
    CDO with ``PRIMARY KEY (identity)``, ``UNIQUE (logical_key, revision)``, and
    ``idx_learning_events_outcome_source``.  No DDL is executed here.
    """

    def __init__(
        self,
        connect: Callable[[], Any],
        *,
        revision_window_days: int = DEFAULT_REVISION_WINDOW_DAYS,
        revision_buckets: int = DEFAULT_REVISION_BUCKETS,
    ) -> None:
        if not callable(connect):
            raise ValueError("connect must be callable")
        if not 1 <= revision_window_days <= 365 or not 1 <= revision_buckets <= 168:
            raise ValueError("revision monitoring bounds are invalid")
        self._connect = connect
        self._revision_window_days = revision_window_days
        self._revision_buckets = revision_buckets

    def append(self, event: LearningEvent) -> str:
        encoded = serialize_learning_event(event)
        if len(encoded.encode("utf-8")) > MAX_SNAPSHOT_BYTES:
            raise LearningEventError("learning event exceeds size limit")
        if event.kind == "delayed_outcome":
            analysis_id, horizon, contract_version, market_data_variant = (
                outcome_logical_key_fields(event.payload)
            )
            key = logical_outcome_key(
                tenant_id=event.tenant_id,
                analysis_id=analysis_id,
                horizon=horizon,
                contract_version=contract_version,
                market_data_variant=market_data_variant,
            )
        else:
            key = canonical_integrity_checksum(
                {"tenant_id": event.tenant_id, "kind": event.kind, "entity_id": event.entity_id}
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
                        event.identity, event.tenant_id, event.kind, event.entity_id,
                        event.revision, key, event.available_time, encoded,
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
        if (
            not horizons
            or any(h not in HORIZONS for h in horizons)
            or market_data_variant not in VARIANTS
        ):
            raise DelayedOutcomeRunnerError("invalid_configuration")
        due_sql, due_params = _due_query(
            tenant_id=tenant_id, as_of=as_of, limit=limit,
            horizons=horizons, market_data_variant=market_data_variant,
        )
        bucket_kwargs = {
            "tenant_id": tenant_id, "as_of": as_of, "horizons": horizons,
            "market_data_variant": market_data_variant,
            "revision_window_days": self._revision_window_days,
            "revision_buckets": self._revision_buckets,
        }
        try:
            with self._connect() as conn:
                rows = list(conn.execute(due_sql, due_params).fetchall())
                remaining = limit - len(rows)
                if remaining > 0:
                    count_sql, count_params = _bucket_query(**bucket_kwargs, count_only=True)
                    count_row = conn.execute(count_sql, count_params).fetchone()
                    total = int(count_row[0]) if count_row else 0
                    if total > 0:
                        visit = int(
                            as_of.astimezone(timezone.utc).timestamp()
                            // (3600 * self._revision_buckets)
                        )
                        offset = (visit * remaining) % total
                        page_sql, page_params = _bucket_query(
                            **bucket_kwargs, limit=remaining, offset=offset
                        )
                        page_rows = list(conn.execute(page_sql, page_params).fetchall())
                        if len(page_rows) < remaining and offset > 0:
                            wrap_sql, wrap_params = _bucket_query(
                                **bucket_kwargs, limit=remaining - len(page_rows), offset=0
                            )
                            page_rows.extend(conn.execute(wrap_sql, wrap_params).fetchall())
                        rows.extend(page_rows)
        except Exception as exc:
            raise _translate_store_exception(exc) from None
        latest_by_id: dict[str, LearningEvent] = {}
        for row in rows:
            event = _decode_stored_event(row[0])
            if event.tenant_id != tenant_id or event.kind != "historical_non_evidentiary":
                raise LearningEventError("stored prediction tenant or kind mismatch")
            if not is_complete_analysis_event(event):
                continue
            analysis_id = str(event.payload["analysis_id"])
            current = latest_by_id.get(analysis_id)
            if current is None or _parse_datetime(
                event.available_time, "prediction available_time"
            ) > _parse_datetime(current.available_time, "prediction available_time"):
                latest_by_id[analysis_id] = event
        return list(latest_by_id.values())[:limit]
