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
"""
from __future__ import annotations

from datetime import datetime, timezone
import errno
import json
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
DELAYED_OUTCOME_CONTRACT_VERSION = "delayed-outcome.v1"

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

_INSERT_SQL = (
    "INSERT INTO trustforge.learning_events "
    "(identity, tenant_id, kind, entity_id, revision, logical_key, "
    "available_time, event_json) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT DO NOTHING"
)
_SELECT_BY_IDENTITY_SQL = (
    "SELECT identity, logical_key, event_json "
    "FROM trustforge.learning_events WHERE identity = %s"
)
_SELECT_BY_LOGICAL_REVISION_SQL = (
    "SELECT identity, logical_key, event_json "
    "FROM trustforge.learning_events WHERE logical_key = %s AND revision = %s"
)
_REPLAY_SQL = (
    "SELECT identity, tenant_id, kind, entity_id, revision, logical_key, "
    "available_time, event_json "
    "FROM trustforge.learning_events "
    "WHERE tenant_id = %s "
    "ORDER BY available_time ASC, identity ASC"
)


class PostgresLearningEventStoreError(RuntimeError):
    """Sanitized PostgreSQL learning-event store failure (fail-closed)."""

    def __init__(self, message: str, *, sqlstate: str | None = None) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


class PostgresLearningEventStoreTransientError(PostgresLearningEventStoreError):
    """Retryable connection, serialization, lock, or timeout failure."""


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
        raise ValueError("unsupported learning event backend")
    analysis = source.get(ANALYSIS_BACKEND_ENV, "sqlite").strip().lower() or "sqlite"
    if analysis == "postgres":
        return "postgres"
    if analysis == "sqlite":
        return "file"
    raise ValueError("unsupported analysis backend for learning event store")


def learning_event_logical_key(event: LearningEvent) -> str:
    """Return the canonical ``logical_key`` shared with #1115.

    ``delayed_outcome`` events hash ``(tenant_id, prediction_id, horizon,
    contract_version, market_data_variant)``; all other kinds (including
    ``analysis-quality.v1``) hash ``(tenant_id, kind, entity_id)``.  This matches
    #1115's ``PostgresDelayedOutcomeStore.append`` so ``UNIQUE (logical_key,
    revision)`` prevents revision forks across both writers.
    """

    if not isinstance(event, LearningEvent):
        raise LearningEventError("learning event is required")
    if event.kind == "delayed_outcome":
        contract_version = event.payload.get(
            "contract_version", DELAYED_OUTCOME_CONTRACT_VERSION
        )
        market_data_variant = event.payload.get("market_data_variant")
        if not isinstance(contract_version, str) or not contract_version.strip():
            raise LearningEventError("delayed_outcome contract_version is required")
        if not isinstance(market_data_variant, str) or not market_data_variant.strip():
            raise LearningEventError("delayed_outcome market_data_variant is required")
        return canonical_integrity_checksum(
            {
                "tenant_id": event.tenant_id,
                "prediction_id": str(event.payload["analysis_id"]),
                "horizon": str(event.payload["horizon"]),
                "contract_version": contract_version,
                "market_data_variant": market_data_variant,
            }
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
    return deserialize_learning_event(raw)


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

        return connect_from_env()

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

        if row is None or len(row) != 3:
            raise LearningEventError("learning event append conflict could not be resolved")
        existing = _decode_stored_event(row[2])
        _verify_envelope_binding(
            existing,
            identity=row[0],
            tenant_id=existing.tenant_id,
            kind=existing.kind,
            entity_id=existing.entity_id,
            revision=existing.revision,
            logical_key=row[1],
            available_time=existing.available_time,
        )
        if serialize_learning_event(existing).encode("utf-8") == encoded:
            return "idempotent"
        if existing.identity == event.identity:
            assert_append_only(existing, event)
            raise LearningEventError("learning event append failed")
        raise LearningEventError("learning event logical revision conflict")

    def replay(self, *, trusted_tenant_id: str) -> list[LearningEvent]:
        if not isinstance(trusted_tenant_id, str) or not trusted_tenant_id.strip():
            raise LearningEventError("trusted_tenant_id is required")
        try:
            with self._open_connection() as conn:
                rows = list(conn.execute(_REPLAY_SQL, (trusted_tenant_id,)).fetchall())
        except Exception as exc:
            raise _translate_store_exception(exc) from None

        events: list[LearningEvent] = []
        total_bytes = 0
        for row in rows:
            if row is None or len(row) != 8:
                raise LearningEventError("stored learning event row is invalid")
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
            total_bytes += len(serialize_learning_event(event).encode("utf-8"))
            if (
                len(events) >= self.maximum_event_count
                or total_bytes > self.maximum_total_bytes
            ):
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
    "PostgresLearningEventStore",
    "PostgresLearningEventStoreError",
    "PostgresLearningEventStoreTransientError",
    "learning_event_logical_key",
    "resolve_learning_event_backend",
]
