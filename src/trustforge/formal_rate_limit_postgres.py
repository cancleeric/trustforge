"""Shared PostgreSQL admission limiter for anonymous formal analysis writes.

The formal HTTP endpoint is anonymous.  A process-local counter multiplies the
allowance by the number of Cloud Run instances, so the production path uses a
single atomic PostgreSQL fixed-window counter.  The client source (IP) is
hashed before storage; the freely minted browser-scope cookie is deliberately
not trusted as the abuse-control identity.
"""

from __future__ import annotations

import hashlib
import math

from .formal_run_idempotency import IdempotencyUnavailable
from .formal_run_postgres import FormalPgPool, redact_postgres_errors

_REQUIRED_TABLE = "formal_rate_limit"
_REQUIRED_INDEX = "idx_formal_rate_limit_window"


@redact_postgres_errors("_initialize", "try_increment")
class PostgresFormalRateLimitStore:
    """Atomic cross-instance fixed-window admission counter."""

    def __init__(self, *, pool: FormalPgPool) -> None:
        self._pool = pool
        self._initialize()

    def _initialize(self) -> None:
        with self._pool.connect() as db:
            for relation in (_REQUIRED_TABLE, _REQUIRED_INDEX):
                row = db.execute(
                    "SELECT to_regclass(?) AS relation", (relation,)
                ).fetchone()
                if row is None or row["relation"] is None:
                    raise IdempotencyUnavailable(
                        "formal-run PostgreSQL rate-limit schema is not migrated"
                    )

    def try_increment(
        self,
        bucket: str,
        key: str,
        window_seconds: int,
        max_requests: int,
        *,
        now: float | None = None,
    ) -> bool:
        """Count one attempt in the current fixed window and return allowance.

        The INSERT ... ON CONFLICT ... WHERE ... RETURNING statement is atomic
        across Cloud Run instances.  There is no multi-statement authority
        mutation, so this admission counter does not need the authority-store
        advisory lock.  A rejected attempt does not increment beyond the cap.
        """
        if not isinstance(bucket, str) or not bucket or len(bucket) > 128:
            raise ValueError("invalid rate-limit bucket")
        if not isinstance(key, str):
            raise ValueError("invalid rate-limit key")
        if (
            isinstance(window_seconds, bool)
            or not isinstance(window_seconds, int)
            or window_seconds <= 0
        ):
            raise ValueError("rate-limit window must be a positive integer")
        if isinstance(max_requests, bool) or not isinstance(max_requests, int):
            raise ValueError("rate-limit maximum must be an integer")
        if max_requests <= 0:
            return False
        key_hash = hashlib.sha256((key or "unknown").encode("utf-8")).hexdigest()
        window_start: int | None = None
        if now is not None:
            if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(float(now)):
                raise ValueError("rate-limit clock is invalid")
            window_start = int(float(now) // window_seconds) * window_seconds
        if window_start is None:
            window_sql = "(floor(extract(epoch from clock_timestamp()) / ?) * ?)::bigint"
            params = (
                bucket,
                key_hash,
                window_seconds,
                window_seconds,
                max_requests,
            )
        else:
            window_sql = "?"
            params = (bucket, key_hash, window_start, max_requests)
        sql = (
            "INSERT INTO formal_rate_limit "
            "(bucket, key_hash, window_start, request_count) "
            f"SELECT ?, ?, {window_sql}, 1 "
            "ON CONFLICT (bucket, key_hash, window_start) "
            "DO UPDATE SET request_count = formal_rate_limit.request_count + 1 "
            "WHERE formal_rate_limit.request_count < ? "
            "RETURNING request_count"
        )
        with self._pool.connect() as db:
            row = db.execute(sql, params).fetchone()
            db.commit()
        return row is not None


__all__ = ["PostgresFormalRateLimitStore"]
