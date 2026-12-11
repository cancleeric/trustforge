"""DML-only Cloud SQL PostgreSQL store for canonical learning events (#1114).

Persists ``learning-event.v1`` envelopes (including ``analysis-quality.v1``)
into ``trustforge.learning_events`` so one-shot Cloud Run Jobs never lose
events on an ephemeral container filesystem, and so #1115's
``PostgresDelayedOutcomeStore.list_predictions()`` reads upstream predictions
from the same table.

Schema provisioning belongs exclusively to CDO (``docs/db-steps/gcp-learning-events/``).
This module executes only parameterized ``INSERT`` / ``SELECT`` statements and
never runs DDL.  Missing tables (SQLSTATE ``42P01``) or insufficient privileges
(``42501``) fail closed with a sanitized :class:`PostgresLearningEventStoreError`.

Storage & trust boundaries:

* ``replay()`` reads in chronological PIT order (``available_time ASC,
  identity ASC``; unlike ``FileLearningEventStore`` which iterates identity-hash
  filenames), bounded by ``LIMIT maximum_event_count + 1``, per-event
  ``maximum_event_bytes``, and ``maximum_total_bytes``.
* PostgreSQL ``JSONB`` stores numbers as arbitrary-precision ``numeric`` (e.g.
  ``1e20`` may be returned as ``100000000000000000000``).  Idempotency checks
  therefore accept exact canonical bytes OR JSON numeric-semantic equality
  (``1e20`` == expanded integer, ``1.0`` == ``1``), while keeping booleans,
  strings, and null strictly distinct from numbers.  Unkeyed ``source_record``
  checksums still require canonical JSON numbers; arbitrary-precision decimals
  belong in canonical strings (as #1115 ``_persist_decimal`` does).
* ``learning-event.v1`` checksums are **unkeyed SHA-256** integrity digests.
  For ``analysis-quality.v1`` rows we additionally verify every
  ``source_record`` ↔ ``payload`` mirror field, PIT timestamps,
  ``evidence_snapshot_id == sha256(evidence_snapshot)``, builder-aligned
  field types/ranges, ``analysis-flow`` question digests, and
  failure/stage_metrics consistency.  A database owner who can recompute unkeyed digests is a trusted
  principal: minimize owner role membership and alert on Cloud SQL Audit Logs
  for ``session_replication_role`` / trigger changes (see runbook).
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import errno
import hashlib
import json
import math
import os
import re
from typing import Any, Callable, Mapping

from .learning_event_contract import (
    LearningEvent,
    LearningEventError,
    assert_append_only,
    canonical_integrity_checksum,
    deserialize_learning_event,
    serialize_learning_event,
)
from .learning_event_store import (
    DEFAULT_MAXIMUM_EVENT_BYTES,
    DEFAULT_MAXIMUM_EVENT_COUNT,
    DEFAULT_MAXIMUM_TOTAL_BYTES,
)

BACKEND_ENV = "TRUSTFORGE_LEARNING_EVENT_BACKEND"
ANALYSIS_BACKEND_ENV = "ANALYSIS_BACKEND"
TABLE = "trustforge.learning_events"

_SQLSTATE_RE = re.compile(r"^[0-9A-Z]{5}$")
_UNCONFIGURED_SQLSTATES = frozenset({"42P01", "42501", "3D000", "3F000", "28P01", "28000"})
_TRANSIENT_SQLSTATES = frozenset(
    {"08000", "08003", "08006", "40001", "40P01", "53300", "55P03", "57014", "57P03"}
)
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

_ENVELOPE_COLUMNS = (
    "identity, tenant_id, kind, entity_id, revision, logical_key, "
    "available_time, event_json"
)
_INSERT_SQL = (
    f"INSERT INTO trustforge.learning_events ({_ENVELOPE_COLUMNS}) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT DO NOTHING"
)
_SELECT_BY_IDENTITY_SQL = (
    f"SELECT {_ENVELOPE_COLUMNS} FROM trustforge.learning_events WHERE identity = %s"
)
_SELECT_BY_LOGICAL_REVISION_SQL = (
    f"SELECT {_ENVELOPE_COLUMNS} FROM trustforge.learning_events "
    "WHERE logical_key = %s AND revision = %s"
)
_REPLAY_SQL = (
    f"SELECT {_ENVELOPE_COLUMNS} FROM trustforge.learning_events "
    "WHERE tenant_id = %s "
    "ORDER BY available_time ASC, identity ASC "
    "LIMIT %s"
)

_ANALYSIS_QUALITY_TYPE = "analysis-quality.v1"
_ANALYSIS_MIRROR_FIELDS = (
    "analysis_id",
    "run_id",
    "question_id",
    "answer_id",
    "evidence_snapshot_id",
    "versions",
)
_CONFIDENCE_FIELDS = frozenset({"raw", "calibrated"})
_DECISION_FIELDS = frozenset({"direction", "state"})
_EVIDENCE_STAT_FIELDS = frozenset(
    {
        "supporting_count",
        "contrarian_count",
        "evidence_count",
        "average_trust",
        "independent_source_count",
        "source_distribution",
    }
)
_NONNEGATIVE_STAT_FIELDS = (
    "supporting_count",
    "contrarian_count",
    "evidence_count",
    "independent_source_count",
)
_QUALITY_FIELDS = frozenset({"freshness", "conflict", "missingness", "completeness"})
_STAGE_FIELDS = frozenset({"stage", "latency_ms", "status", "attempts", "failure"})
_FAILURE_FIELDS = frozenset({"status", "failed_stage", "code", "message", "retryable"})
_STAGE_STATUSES = frozenset({"complete", "failed", "skipped"})


class PostgresLearningEventStoreError(RuntimeError):
    """Sanitized PostgreSQL learning-event store failure (fail-closed)."""

    def __init__(self, message: str, *, sqlstate: str | None = None) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


class PostgresLearningEventStoreConfigError(PostgresLearningEventStoreError):
    """Missing or invalid PostgreSQL runtime configuration (fail-closed)."""


class PostgresLearningEventStoreTransientError(PostgresLearningEventStoreError):
    """Retryable connection, serialization, lock, or timeout failure."""


class LearningEventBackendConfigError(ValueError):
    """Unsupported learning-event backend selection (fail-closed, sanitized)."""


def resolve_learning_event_backend(env: Mapping[str, str] | None = None) -> str:
    """Return ``"file"`` (default/sqlite) or ``"postgres"``; fail closed on typos.

    ``TRUSTFORGE_LEARNING_EVENT_BACKEND`` is an explicit override (``postgres``
    or ``file``/``sqlite``).  When unset, ``ANALYSIS_BACKEND=postgres`` selects
    PostgreSQL and unset/``sqlite`` keeps the local ``FileLearningEventStore``.
    """

    source = os.environ if env is None else env
    explicit = source.get(BACKEND_ENV, "").strip().lower()
    if explicit:
        if explicit == "postgres":
            return "postgres"
        if explicit in {"file", "sqlite"}:
            return "file"
        raise LearningEventBackendConfigError("unsupported learning event backend")
    analysis = source.get(ANALYSIS_BACKEND_ENV, "sqlite").strip().lower() or "sqlite"
    if analysis == "postgres":
        return "postgres"
    if analysis == "sqlite":
        return "file"
    raise LearningEventBackendConfigError("unsupported analysis backend for learning event store")


def learning_event_logical_key(event: LearningEvent) -> str:
    """Return the canonical ``logical_key`` shared with #1115.

    ``delayed_outcome`` events validate ``(analysis_id, horizon,
    contract_version, market_data_variant)`` via #1115's shared
    ``outcome_logical_key_fields`` and hash via ``logical_outcome_key``; all
    other kinds (including ``analysis-quality.v1``) hash ``(tenant_id, kind,
    entity_id)``.  ``UNIQUE (logical_key, revision)`` therefore prevents
    revision forks across both writers with identical input acceptance.
    """

    if not isinstance(event, LearningEvent):
        raise LearningEventError("learning event is required")
    if event.kind == "delayed_outcome":
        from .delayed_outcome_runner import logical_outcome_key, outcome_logical_key_fields

        analysis_id, horizon, contract_version, market_data_variant = (
            outcome_logical_key_fields(event.payload)
        )
        return logical_outcome_key(
            tenant_id=event.tenant_id,
            analysis_id=analysis_id,
            horizon=horizon,
            contract_version=contract_version,
            market_data_variant=market_data_variant,
        )
    return canonical_integrity_checksum(
        {
            "tenant_id": event.tenant_id,
            "kind": event.kind,
            "entity_id": event.entity_id,
        }
    )


def _safe_sqlstate(exc: BaseException) -> str | None:
    sqlstate = getattr(exc, "sqlstate", None)
    if isinstance(sqlstate, str) and _SQLSTATE_RE.fullmatch(sqlstate):
        return sqlstate
    return None


def _is_psycopg_connection_error(exc: BaseException) -> bool:
    return any(
        cls.__module__.split(".", 1)[0] == "psycopg"
        and cls.__name__ in {"OperationalError", "InterfaceError"}
        for cls in type(exc).__mro__
    )


def _translate_store_exception(exc: BaseException) -> BaseException:
    if isinstance(exc, (LearningEventError, PostgresLearningEventStoreError)):
        return exc
    sqlstate = _safe_sqlstate(exc)
    suffix = f" (sqlstate={sqlstate})" if sqlstate else ""
    if sqlstate in _UNCONFIGURED_SQLSTATES:
        return PostgresLearningEventStoreError(
            f"PostgreSQL learning event store is unavailable or unconfigured{suffix}",
            sqlstate=sqlstate,
        )
    if (
        sqlstate in _TRANSIENT_SQLSTATES
        or isinstance(exc, (TimeoutError, ConnectionError))
        or _is_psycopg_connection_error(exc)
        or (isinstance(exc, OSError) and exc.errno in _TRANSIENT_ERRNOS)
    ):
        return PostgresLearningEventStoreTransientError(
            f"PostgreSQL learning event store transient failure{suffix}",
            sqlstate=sqlstate,
        )
    return PostgresLearningEventStoreError(
        f"PostgreSQL learning event store operation failed{suffix}",
        sqlstate=sqlstate,
    )


def _as_utc_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise LearningEventError("stored learning event timestamp is invalid") from None
    else:
        raise LearningEventError("stored learning event timestamp is invalid")
    if parsed.tzinfo is None:
        raise LearningEventError("stored learning event timestamp must include timezone")
    return parsed.astimezone(timezone.utc)


def _json_semantic_equal(left: Any, right: Any) -> bool:
    """Compare decoded JSON values with PostgreSQL ``JSONB numeric`` semantics."""

    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is bool and type(right) is bool and left == right
    if left is None or right is None:
        return left is None and right is None
    if isinstance(left, (int, float, Decimal)) or isinstance(right, (int, float, Decimal)):
        if not isinstance(left, (int, float, Decimal)) or not isinstance(
            right, (int, float, Decimal)
        ):
            return False
        try:
            return Decimal(str(left)) == Decimal(str(right))
        except InvalidOperation:
            return False
    if isinstance(left, str) or isinstance(right, str):
        return isinstance(left, str) and isinstance(right, str) and left == right
    if isinstance(left, Mapping) or isinstance(right, Mapping):
        if (
            not isinstance(left, Mapping)
            or not isinstance(right, Mapping)
            or set(left) != set(right)
        ):
            return False
        return all(_json_semantic_equal(left[key], right[key]) for key in left)
    if isinstance(left, (list, tuple)) or isinstance(right, (list, tuple)):
        if (
            not isinstance(left, (list, tuple))
            or not isinstance(right, (list, tuple))
            or len(left) != len(right)
        ):
            return False
        return all(_json_semantic_equal(a, b) for a, b in zip(left, right))
    return False


def _events_numerically_equal(existing: LearningEvent, candidate: LearningEvent) -> bool:
    """Tolerate lossless JSONB numeric re-rendering without masking real edits."""

    try:
        left = json.loads(
            serialize_learning_event(existing), parse_float=Decimal, parse_int=Decimal
        )
        right = json.loads(
            serialize_learning_event(candidate), parse_float=Decimal, parse_int=Decimal
        )
    except (TypeError, ValueError, RecursionError):
        return False
    return _json_semantic_equal(left, right)


def _raw_event_size(raw: Any) -> int:
    if isinstance(raw, str):
        return len(raw.encode("utf-8"))
    if isinstance(raw, bytes):
        return len(raw)
    if isinstance(raw, (dict, list)):
        try:
            return len(
                json.dumps(
                    raw,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
            )
        except (TypeError, ValueError, RecursionError):
            raise LearningEventError("stored learning event JSON is invalid") from None
    raise LearningEventError("stored learning event is invalid")


def _decode_stored_event(raw: Any) -> LearningEvent:
    if isinstance(raw, (dict, list)):
        try:
            raw = json.dumps(
                raw,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError, RecursionError):
            raise LearningEventError("stored learning event JSON is invalid") from None
    if not isinstance(raw, (str, bytes)):
        raise LearningEventError("stored learning event is invalid")
    event = deserialize_learning_event(raw)
    _verify_analysis_quality_binding(event)
    return event


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_unit_interval(value: Any) -> bool:
    """Match ``analysis_quality_event._unit_interval`` (rejects ``bool``)."""

    return type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1


def _verify_analysis_quality_binding(event: LearningEvent) -> None:
    """Bind ``analysis-quality.v1`` payload mirrors to ``source_record`` & envelope.

    ``build_analysis_quality_event`` hashes ``source_record`` only; changing it
    to include ``payload_checksum`` would alter canonical bytes of every
    existing event.  Instead we verify cross-field bindings and mirror the
    builder's exact field types/ranges without mutating canonical bytes.
    """

    payload = event.payload
    if payload.get("event_type") != _ANALYSIS_QUALITY_TYPE:
        return
    record = event.provenance.get("source_record")
    if (
        not isinstance(record, Mapping)
        or event.provenance.get("version") != _ANALYSIS_QUALITY_TYPE
    ):
        raise LearningEventError("analysis-quality.v1 provenance binding mismatch")
    versions = payload.get("versions")
    if (
        not isinstance(versions, Mapping)
        or not versions
        or any(not _is_nonempty_str(v) for v in versions.values())
        or versions.get("contract") != _ANALYSIS_QUALITY_TYPE
        or versions.get("schema") != _ANALYSIS_QUALITY_TYPE
    ):
        raise LearningEventError("analysis-quality.v1 versions binding mismatch")
    for field in _ANALYSIS_MIRROR_FIELDS:
        if field not in record or not _json_semantic_equal(record[field], payload.get(field)):
            raise LearningEventError(f"analysis-quality.v1 mirror field mismatch: {field}")
    for field in ("coin", "mode", "question_type", "question"):
        if not _is_nonempty_str(payload.get(field)):
            raise LearningEventError(f"analysis-quality.v1 {field} is invalid")
    analysis_id = payload["analysis_id"]
    if analysis_id.startswith("real-analysis-") and payload["run_id"] != analysis_id[
        len("real-analysis-") :
    ]:
        raise LearningEventError("analysis-quality.v1 run_id does not match analysis_id")
    question_id = payload["question_id"]
    if (
        event.provenance.get("source") == "analysis-flow"
        and question_id.startswith("real-question-")
    ):
        expected_qid = (
            f"real-question-{hashlib.sha256(payload['question'].encode('utf-8')).hexdigest()[:16]}"
        )
        if question_id != expected_qid:
            raise LearningEventError(
                "analysis-quality.v1 question_id does not match question digest"
            )

    pit = record.get("pit")
    if not isinstance(pit, Mapping) or set(pit) != {
        "event_time", "available_time", "as_of_time", "source_available_times",
    }:
        raise LearningEventError("analysis-quality.v1 pit binding mismatch")
    if (
        pit["event_time"] != event.event_time
        or pit["available_time"] != event.available_time
        or pit["as_of_time"] != event.as_of_time
    ):
        raise LearningEventError("analysis-quality.v1 pit timestamp mismatch")
    source_times = pit["source_available_times"]
    available_dt = _as_utc_datetime(event.available_time)
    if not isinstance(source_times, (list, tuple)) or not source_times:
        raise LearningEventError("analysis-quality.v1 source_available_times invalid")
    for value in source_times:
        if not isinstance(value, str) or _as_utc_datetime(value) > available_dt:
            raise LearningEventError("analysis-quality.v1 source_available_times invalid")

    confidence = payload.get("confidence")
    if (
        not isinstance(confidence, Mapping)
        or set(confidence) != _CONFIDENCE_FIELDS
        or any(not _is_unit_interval(v) for v in confidence.values())
    ):
        raise LearningEventError("analysis-quality.v1 confidence binding invalid")

    decision = payload.get("decision")
    if (
        not isinstance(decision, Mapping)
        or set(decision) != _DECISION_FIELDS
        or not _is_nonempty_str(decision.get("direction"))
        or not _is_nonempty_str(decision.get("state"))
    ):
        raise LearningEventError("analysis-quality.v1 decision binding invalid")

    evidence_snapshot = payload.get("evidence_snapshot")
    if not isinstance(evidence_snapshot, (list, tuple)):
        raise LearningEventError("analysis-quality.v1 evidence_snapshot must be a list")
    if canonical_integrity_checksum(evidence_snapshot) != record["evidence_snapshot_id"]:
        raise LearningEventError("analysis-quality.v1 evidence_snapshot checksum mismatch")
    for item in evidence_snapshot:
        if not isinstance(item, Mapping) or not _is_unit_interval(item.get("trust")):
            raise LearningEventError("analysis-quality.v1 evidence trust invalid")

    stats = payload.get("evidence_stats")
    if not isinstance(stats, Mapping) or set(stats) != _EVIDENCE_STAT_FIELDS:
        raise LearningEventError("analysis-quality.v1 evidence_stats invalid")
    if any(
        type(stats.get(field)) is not int or stats[field] < 0
        for field in _NONNEGATIVE_STAT_FIELDS
    ):
        raise LearningEventError("analysis-quality.v1 evidence_stats count invalid")
    distribution = stats["source_distribution"]
    if (
        not _is_unit_interval(stats["average_trust"])
        or not isinstance(distribution, Mapping)
        or not distribution
        or any(not _is_nonempty_str(k) for k in distribution)
        or any(type(v) is not int or v < 0 for v in distribution.values())
        or sum(distribution.values()) != stats["evidence_count"]
        or stats["supporting_count"] + stats["contrarian_count"] > stats["evidence_count"]
        or stats["independent_source_count"] > stats["evidence_count"]
        or len(evidence_snapshot) != stats["evidence_count"]
    ):
        raise LearningEventError("analysis-quality.v1 evidence_stats count mismatch")

    quality = payload.get("quality")
    if (
        not isinstance(quality, Mapping)
        or set(quality) != _QUALITY_FIELDS
        or any(not _is_nonempty_str(quality.get(k)) for k in ("freshness", "conflict", "completeness"))
        or not _is_unit_interval(quality.get("missingness"))
    ):
        raise LearningEventError("analysis-quality.v1 quality binding invalid")

    failure = payload.get("failure")
    stage_metrics = payload.get("stage_metrics")
    if (
        not isinstance(failure, Mapping)
        or set(failure) != _FAILURE_FIELDS
        or type(failure.get("retryable")) is not bool
        or not isinstance(stage_metrics, (list, tuple))
        or not stage_metrics
    ):
        raise LearningEventError("analysis-quality.v1 failure/stage_metrics invalid")
    seen_stages: set[str] = set()
    failed_stages: list[Mapping[str, Any]] = []
    for metric in stage_metrics:
        if not isinstance(metric, Mapping) or set(metric) != _STAGE_FIELDS:
            raise LearningEventError("analysis-quality.v1 stage_metric schema invalid")
        stage = metric.get("stage")
        if not _is_nonempty_str(stage) or stage in seen_stages:
            raise LearningEventError("analysis-quality.v1 stage_metric stage invalid")
        seen_stages.add(stage)
        metric_status = metric.get("status")
        if metric_status not in _STAGE_STATUSES:
            raise LearningEventError("analysis-quality.v1 stage_metric status invalid")
        if type(metric.get("latency_ms")) is not int or metric["latency_ms"] < 0:
            raise LearningEventError("analysis-quality.v1 stage_metric latency_ms invalid")
        if type(metric.get("attempts")) is not int or metric["attempts"] < 1:
            raise LearningEventError("analysis-quality.v1 stage_metric attempts invalid")
        metric_failure = metric.get("failure")
        if metric_status == "failed":
            if (
                not isinstance(metric_failure, Mapping)
                or set(metric_failure) != {"code", "message"}
                or not _is_nonempty_str(metric_failure.get("code"))
                or not _is_nonempty_str(metric_failure.get("message"))
            ):
                raise LearningEventError("analysis-quality.v1 stage_metric failure invalid")
            failed_stages.append(metric)
        elif metric_failure is not None:
            raise LearningEventError("analysis-quality.v1 non-failed stage failure must be null")

    status = failure.get("status")
    if status == "complete":
        if (
            any(failure.get(k) is not None for k in ("failed_stage", "code", "message"))
            or failure["retryable"] is not False
            or failed_stages
        ):
            raise LearningEventError("analysis-quality.v1 complete failure block inconsistent")
    elif status == "partial":
        # Builder contract: top-level failure may be a summary (e.g. "PARTIAL")
        # while the failed stage metric carries the detailed error message.
        if (
            not _is_nonempty_str(failure.get("failed_stage"))
            or not _is_nonempty_str(failure.get("code"))
            or not _is_nonempty_str(failure.get("message"))
            or failure["failed_stage"] not in {m["stage"] for m in failed_stages}
        ):
            raise LearningEventError("analysis-quality.v1 partial failure block inconsistent")
    else:
        raise LearningEventError("analysis-quality.v1 unknown failure status")


def _verify_envelope_binding(
    event: LearningEvent,
    *,
    identity: Any,
    tenant_id: Any,
    kind: Any,
    entity_id: Any,
    revision: Any,
    logical_key: Any,
    available_time: Any,
) -> None:
    if (
        identity != event.identity
        or tenant_id != event.tenant_id
        or kind != event.kind
        or entity_id != event.entity_id
        or isinstance(revision, bool)
        or not isinstance(revision, int)
        or revision != event.revision
        or logical_key != learning_event_logical_key(event)
        or _as_utc_datetime(available_time) != _as_utc_datetime(event.available_time)
    ):
        raise LearningEventError("stored learning event envelope binding mismatch")


class PostgresLearningEventStore:
    """Append-only Cloud SQL store with #1115-compatible revision idempotency.

    Expects ``trustforge.learning_events`` to be provisioned out-of-process by
    CDO.  Runtime executes DML only; no DDL, no local SQLite/file dependency.
    Idempotency accepts identical canonical bytes, lossless PostgreSQL JSONB
    numeric re-rendering (e.g. ``1e20`` vs expanded integer, ``1.0`` vs ``1``),
    and #1115 ``_semantically_equivalent_outcome`` retries for
    ``delayed_outcome``; booleans/strings/null remain strictly typed.
    """

    def __init__(
        self,
        connect: Callable[[], Any] | None = None,
        *,
        maximum_event_bytes: int = DEFAULT_MAXIMUM_EVENT_BYTES,
        maximum_event_count: int = DEFAULT_MAXIMUM_EVENT_COUNT,
        maximum_total_bytes: int = DEFAULT_MAXIMUM_TOTAL_BYTES,
    ) -> None:
        if connect is not None and not callable(connect):
            raise ValueError("connect must be callable")
        for name, value in (
            ("maximum_event_bytes", maximum_event_bytes),
            ("maximum_event_count", maximum_event_count),
            ("maximum_total_bytes", maximum_total_bytes),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        self._connect = connect
        self.maximum_event_bytes = maximum_event_bytes
        self.maximum_event_count = maximum_event_count
        self.maximum_total_bytes = maximum_total_bytes

    @classmethod
    def from_env(cls) -> "PostgresLearningEventStore":
        """Build a store using the shared password-file DB env contract lazily."""

        return cls()

    def _open_connection(self):
        if self._connect is not None:
            return self._connect()
        from .pg_connect import connect_from_env

        try:
            return connect_from_env()
        except RuntimeError:
            raise PostgresLearningEventStoreConfigError(
                "PostgreSQL learning event store configuration is missing or invalid"
            ) from None

    def append(self, event: LearningEvent) -> str:
        if not isinstance(event, LearningEvent):
            raise LearningEventError("learning event is required")
        encoded = serialize_learning_event(event).encode("utf-8")
        if len(encoded) > self.maximum_event_bytes:
            raise LearningEventError("learning event exceeds size limit")
        canonical = encoded.decode("utf-8")
        key = learning_event_logical_key(event)
        try:
            with self._open_connection() as conn:
                cursor = conn.execute(
                    _INSERT_SQL,
                    (
                        event.identity,
                        event.tenant_id,
                        event.kind,
                        event.entity_id,
                        event.revision,
                        key,
                        event.available_time,
                        canonical,
                    ),
                )
                if cursor.rowcount == 1:
                    return "created"
                row = conn.execute(_SELECT_BY_IDENTITY_SQL, (event.identity,)).fetchone()
                if row is None:
                    row = conn.execute(
                        _SELECT_BY_LOGICAL_REVISION_SQL,
                        (key, event.revision),
                    ).fetchone()
        except Exception as exc:
            raise _translate_store_exception(exc) from None

        if row is None or len(row) != 8:
            raise LearningEventError("learning event append conflict could not be resolved")
        if _raw_event_size(row[7]) > self.maximum_event_bytes:
            raise LearningEventError("stored learning event exceeds size limit")
        existing = _decode_stored_event(row[7])
        _verify_envelope_binding(
            existing,
            identity=row[0],
            tenant_id=row[1],
            kind=row[2],
            entity_id=row[3],
            revision=row[4],
            logical_key=row[5],
            available_time=row[6],
        )
        if serialize_learning_event(existing).encode("utf-8") == encoded:
            return "idempotent"
        if existing.identity == event.identity:
            if _events_numerically_equal(existing, event):
                return "idempotent"
            if (
                event.kind == "delayed_outcome"
                and isinstance(existing.provenance.get("source_record"), Mapping)
                and isinstance(event.provenance.get("source_record"), Mapping)
            ):
                from .delayed_outcome_pg import _semantically_equivalent_outcome

                if _semantically_equivalent_outcome(existing, event):
                    return "idempotent"
            assert_append_only(existing, event)
            raise LearningEventError("learning event append failed")
        raise LearningEventError("learning event logical revision conflict")

    def replay(self, *, trusted_tenant_id: str) -> list[LearningEvent]:
        """Return tenant events ordered by ``available_time ASC, identity ASC``.

        Bounded in SQL by ``LIMIT maximum_event_count + 1`` and checked against
        per-event ``maximum_event_bytes`` before decoding and
        ``maximum_total_bytes`` across the result.
        """

        if not isinstance(trusted_tenant_id, str) or not trusted_tenant_id.strip():
            raise LearningEventError("trusted_tenant_id is required")
        try:
            with self._open_connection() as conn:
                rows = list(
                    conn.execute(
                        _REPLAY_SQL, (trusted_tenant_id, self.maximum_event_count + 1)
                    ).fetchall()
                )
        except Exception as exc:
            raise _translate_store_exception(exc) from None

        if len(rows) > self.maximum_event_count:
            raise LearningEventError("learning event replay exceeds store limit")
        events: list[LearningEvent] = []
        total_bytes = 0
        for row in rows:
            if row is None or len(row) != 8:
                raise LearningEventError("stored learning event row is invalid")
            raw_bytes = _raw_event_size(row[7])
            if raw_bytes > self.maximum_event_bytes:
                raise LearningEventError("stored learning event exceeds size limit")
            event = _decode_stored_event(row[7])
            _verify_envelope_binding(
                event,
                identity=row[0],
                tenant_id=row[1],
                kind=row[2],
                entity_id=row[3],
                revision=row[4],
                logical_key=row[5],
                available_time=row[6],
            )
            if event.tenant_id != trusted_tenant_id:
                raise LearningEventError("stored learning event tenant mismatch")
            total_bytes += raw_bytes
            if total_bytes > self.maximum_total_bytes:
                raise LearningEventError("learning event replay exceeds store limit")
            events.append(event)
        return events

    def snapshot(self, *, trusted_tenant_id: str) -> tuple[str, ...]:
        return tuple(
            serialize_learning_event(event)
            for event in self.replay(trusted_tenant_id=trusted_tenant_id)
        )


__all__ = [
    "ANALYSIS_BACKEND_ENV",
    "BACKEND_ENV",
    "LearningEventBackendConfigError",
    "PostgresLearningEventStore",
    "PostgresLearningEventStoreConfigError",
    "PostgresLearningEventStoreError",
    "PostgresLearningEventStoreTransientError",
    "learning_event_logical_key",
    "resolve_learning_event_backend",
]
