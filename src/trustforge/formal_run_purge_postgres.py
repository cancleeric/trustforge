"""Bounded retention/GC for the PostgreSQL formal-run authority.

The purge job runs with a dedicated least-privilege DB role (not the API app
role): the API has no DELETE on content-guard/rate-limit tables.  The job takes
the formal authority transaction advisory lock before touching any authority
row, matching the store's single-writer semantics.  It deliberately never
purges nonterminal idempotency rows, budget rows, or the analysis projection
queue.
"""

from __future__ import annotations

from datetime import datetime

from .formal_run_idempotency import IdempotencyUnavailable, accepted_acquisition_epochs
from .formal_run_idempotency_postgres import FORMAL_RUN_AUTHORITY_LOCK_KEY
from .formal_run_postgres import FormalPgPool, redact_postgres_errors

# Terminal replay is 24h (coordinator).  The tombstone payload-free record is
# retained for at least 30 days after purge, and longer while its key epoch is
# still accepted by the authority.  Expired content guards and old admission
# windows are removed by the same daily job.
TOMBSTONE_RETENTION_SECONDS = 30 * 24 * 60 * 60
RATE_LIMIT_RETENTION_SECONDS = 7 * 24 * 60 * 60


@redact_postgres_errors("purge")
class PostgresFormalPurgeStore:
    """Daily/periodic retention cleanup using a purge-only database login."""

    def __init__(self, *, pool: FormalPgPool) -> None:
        self._pool = pool

    def purge(self, *, now: datetime | None = None) -> dict[str, int]:
        counts: dict[str, int] = {}
        with self._pool.connect() as db:
            # First statement of the explicit non-autocommit transaction.
            db.execute(
                "SELECT pg_advisory_xact_lock(?)",
                (FORMAL_RUN_AUTHORITY_LOCK_KEY,),
            )
            if now is None:
                row = db.execute("SELECT clock_timestamp() AS db_now").fetchone()
                if row is None or row["db_now"] is None:
                    raise IdempotencyUnavailable("formal-run purge database clock unavailable")
                now_dt = row["db_now"]
            else:
                now_dt = now
            if not isinstance(now_dt, datetime) or now_dt.tzinfo is None:
                raise IdempotencyUnavailable("formal-run purge clock is unavailable")
            now_ts = now_dt.timestamp()
            retain_until = now_ts + TOMBSTONE_RETENTION_SECONDS
            accepted = tuple(sorted(accepted_acquisition_epochs(now_dt)))

            cursor = db.execute(
                "UPDATE formal_run_idempotency_tombstone "
                "SET retain_until=? WHERE retain_until IS NULL",
                (retain_until,),
            )
            counts["tombstone_retention_initialized"] = max(cursor.rowcount, 0)

            cursor = db.execute(
                """INSERT INTO formal_run_idempotency_tombstone
                     (namespace, scope_locator, caller_key_id, caller_scope_hmac,
                      key_key_id, key_hmac, key_epoch, retain_until)
                   SELECT namespace, scope_locator, caller_key_id, caller_scope_hmac,
                          key_key_id, key_hmac, key_epoch, ?
                   FROM formal_run_idempotency
                   WHERE state='terminal_failed' AND expires_at IS NOT NULL
                     AND expires_at <= ?
                   ON CONFLICT (namespace, caller_key_id, caller_scope_hmac,
                                key_key_id, key_hmac)
                   DO UPDATE SET scope_locator=excluded.scope_locator,
                                 key_epoch=excluded.key_epoch,
                                 retain_until=COALESCE(
                                   formal_run_idempotency_tombstone.retain_until,
                                   excluded.retain_until)""",
                (retain_until, now_ts),
            )
            counts["terminal_tombstoned"] = max(cursor.rowcount, 0)

            cursor = db.execute(
                """DELETE FROM formal_run_idempotency
                   WHERE state='terminal_failed' AND expires_at IS NOT NULL
                     AND expires_at <= ?""",
                (now_ts,),
            )
            counts["terminal_rows_deleted"] = max(cursor.rowcount, 0)

            cursor = db.execute(
                """DELETE FROM formal_run_idempotency_tombstone
                   WHERE retain_until IS NOT NULL AND retain_until <= ?
                     AND key_epoch NOT IN (?, ?)""",
                (now_ts, *accepted),
            )
            counts["tombstones_deleted"] = max(cursor.rowcount, 0)

            cursor = db.execute(
                "DELETE FROM formal_run_content_guard WHERE expires_at <= ?",
                (now_ts,),
            )
            counts["content_guards_deleted"] = max(cursor.rowcount, 0)

            cursor = db.execute(
                "DELETE FROM formal_rate_limit WHERE window_start < ?",
                (int(now_ts - RATE_LIMIT_RETENTION_SECONDS),),
            )
            counts["rate_limits_deleted"] = max(cursor.rowcount, 0)
            db.commit()
        return counts


__all__ = [
    "PostgresFormalPurgeStore",
    "RATE_LIMIT_RETENTION_SECONDS",
    "TOMBSTONE_RETENTION_SECONDS",
]
