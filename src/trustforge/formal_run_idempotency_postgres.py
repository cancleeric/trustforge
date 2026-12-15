"""Shared PostgreSQL formal-run idempotency authority (GCP production)."""

from __future__ import annotations

from datetime import datetime, timedelta

import psycopg

from .formal_run_idempotency import IdempotencyUnavailable
from .formal_run_idempotency_sqlite import SqliteFormalRunIdempotencyStore
from .formal_run_postgres import FormalPgConnection, FormalPgPool, redact_postgres_errors

# Transaction-scoped advisory lock key.  Acquisition, bind, dispatch and
# settlement must all share this key so they preserve the single-writer
# semantics that SQLite gets from BEGIN IMMEDIATE.
FORMAL_RUN_AUTHORITY_LOCK_KEY = 0x5452464D4C4F434B

_REQUIRED_TABLES = frozenset(
    {
        "formal_run_idempotency",
        "formal_run_idempotency_tombstone",
        "formal_run_content_guard",
    }
)
_REQUIRED_INDEXES = frozenset(
    {
        "uq_formal_operation_scope",
        "uq_formal_job_scope",
        "uq_formal_reservation_scope",
        "uq_formal_provider_operation_scope",
    }
)


@redact_postgres_errors(
    "_initialize",
    "acquire",
    "bind",
    "bind_with_content_decision",
    "claim_dispatch",
    "pending_projection_token",
    "dispatch_resolution",
    "provider_operation",
    "reservation_details",
    "mark_execution_uncertain",
    "complete_dispatch",
    "fail_terminal",
    "tombstone",
)
class PostgresFormalRunIdempotencyStore(SqliteFormalRunIdempotencyStore):
    """PostgreSQL-backed shared authority; not for local-dev SQLite paths.

    The SQL state machine is shared with the SQLite adapter; this subclass
    supplies the PostgreSQL transport, explicit transaction advisory lock,
    database-clock lease comparison, and PostgreSQL integrity-error mapping.
    """

    _integrity_errors = (psycopg.IntegrityError,)

    def __init__(self, *, pool: FormalPgPool, environment: str = "production") -> None:
        if environment not in {"test", "development", "production", "prod"}:
            raise IdempotencyUnavailable(
                "unsupported PostgreSQL formal-run environment"
            )
        self._pool = pool
        self._environment = environment
        self._initialize()

    def _connect(self) -> FormalPgConnection:
        return self._pool.connect()

    def _initialize(self) -> None:
        with self._connect() as db:
            for table in sorted(_REQUIRED_TABLES):
                row = db.execute(
                    "SELECT to_regclass(?) AS relation", (table,)
                ).fetchone()
                if row is None or row["relation"] is None:
                    raise IdempotencyUnavailable(
                        "formal-run PostgreSQL schema is not migrated"
                    )
            lease_type = db.execute(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_schema=current_schema() "
                "AND table_name='formal_run_idempotency' "
                "AND column_name='lease_expires_at'"
            ).fetchone()
            if (
                lease_type is None
                or lease_type["data_type"] != "timestamp with time zone"
            ):
                raise IdempotencyUnavailable(
                    "formal-run PostgreSQL lease column is not timestamptz"
                )
            indexes = db.execute(
                "SELECT indexname FROM pg_indexes "
                "WHERE schemaname=current_schema() "
                "AND tablename='formal_run_idempotency'"
            ).fetchall()
            found = {str(row["indexname"]) for row in indexes}
            if _REQUIRED_INDEXES - found:
                raise IdempotencyUnavailable(
                    "formal-run PostgreSQL indexes are not migrated"
                )

    def _begin_write(self, db: FormalPgConnection) -> None:
        # This must be the first statement of the transaction.  The pooled
        # psycopg connection is non-autocommit, so this also starts the
        # transaction and holds the lock until commit/rollback.
        db.execute(
            "SELECT pg_advisory_xact_lock(?)", (FORMAL_RUN_AUTHORITY_LOCK_KEY,)
        )

    def _lease_now(self, db: FormalPgConnection, now: datetime) -> datetime:
        # Lease expiry must be comparable across API/worker instances even if
        # their wall clocks differ.  The application's `now` remains the
        # source for receipt/retention metadata, but leases use the database
        # clock as required by the pre-execution security review.
        del now
        row = db.execute("SELECT clock_timestamp() AS db_now").fetchone()
        value = row["db_now"] if row is not None else None
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise IdempotencyUnavailable("formal-run database clock is unavailable")
        return value

    def _lease_after(self, lease_now: datetime, lease_seconds: int) -> datetime:
        return lease_now + timedelta(seconds=lease_seconds)


__all__ = [
    "FORMAL_RUN_AUTHORITY_LOCK_KEY",
    "PostgresFormalRunIdempotencyStore",
]
