"""PostgreSQL transport helpers for the formal-run shared authority.

The formal-run store must speak to PostgreSQL from an explicit, non-autocommit
transaction so its transaction-scoped advisory lock is effective.  The generic
``pg_shim`` connection is deliberately autocommit for the analysis-flow port;
it must not be used for this authority.
"""

from __future__ import annotations

import functools
import logging
import os
import queue
import threading
from collections.abc import Callable, Iterable
from typing import Any

from .formal_run_idempotency import IdempotencyUnavailable
from .pg_connect import connection_params_from_env
import psycopg

from .pg_shim import PgCursor, translate_sql


_logger = logging.getLogger(__name__)


def redact_postgres_errors(*operations: str):
    """Map psycopg failures to a generic public error without leaking DSNs.

    Server diagnostics retain only the operation, exception class and SQLSTATE.
    The exception message (which may contain host/DSN details) is never logged
    or chained into the public IdempotencyUnavailable error.
    """

    def decorate(cls):
        for operation in operations:
            original = getattr(cls, operation)

            @functools.wraps(original)
            def wrapped(
                self,
                *args,
                __original=original,
                __operation=operation,
                **kwargs,
            ):
                try:
                    return __original(self, *args, **kwargs)
                except psycopg.Error as exc:
                    _logger.error(
                        "formal-run PostgreSQL operation failed operation=%s type=%s sqlstate=%s",
                        __operation,
                        type(exc).__name__,
                        getattr(exc, "sqlstate", None),
                    )
                    raise IdempotencyUnavailable(
                        "formal-run PostgreSQL authority is unavailable"
                    ) from None

            setattr(cls, operation, wrapped)
        return cls

    return decorate


def _pool_size_from_env() -> int:
    raw = os.getenv("TRUSTFORGE_FORMAL_RUN_DB_POOL_SIZE", "2").strip()
    try:
        size = int(raw)
    except ValueError as exc:
        raise IdempotencyUnavailable(
            "TRUSTFORGE_FORMAL_RUN_DB_POOL_SIZE must be an integer"
        ) from exc
    if size < 1 or size > 8:
        raise IdempotencyUnavailable(
            "TRUSTFORGE_FORMAL_RUN_DB_POOL_SIZE must be between 1 and 8"
        )
    return size


def make_formal_run_connect(
    *, env: Any = None
) -> Callable[[], Any]:
    """Build a lazy psycopg connection factory for the formal authority.

    Connection options retain the bounded connect/statement/lock timeouts from
    ``pg_connect.connection_params_from_env``.  ``autocommit`` is explicitly
    False; the store's first statement in a write transaction is the advisory
    lock.
    """
    params = connection_params_from_env(env=env)
    base_options = str(params.get("options", "")).strip()
    params["options"] = (base_options + " -c search_path=trustforge").strip()

    def _connect():
        import psycopg

        return psycopg.connect(**params, autocommit=False)

    return _connect


class FormalPgConnection:
    """Small sqlite3-like wrapper over a non-autocommit psycopg connection.

    The wrapper intentionally does not translate BEGIN/COMMIT itself: callers
    begin a write transaction by executing the advisory lock as their first
    statement and finish with commit/rollback.  Read-only/with-block exits also
    commit their short transaction so pooled connections never stay open.
    """

    def __init__(self, raw: Any, *, release: Callable[[Any], None] | None = None) -> None:
        self._raw = raw
        self._release = release
        self._closed = False

    def execute(self, sql: str, params: Iterable[object] = ()) -> PgCursor:
        if self._closed:
            raise RuntimeError("formal-run PostgreSQL connection is closed")
        translated = translate_sql(sql)
        if translated == "":
            return PgCursor(None, noop=True)
        cursor = self._raw.cursor()
        cursor.execute(translated, tuple(params) if params else None)
        return PgCursor(cursor)

    def executemany(self, sql: str, seq_of_params: Iterable[Iterable[object]]) -> PgCursor:
        if self._closed:
            raise RuntimeError("formal-run PostgreSQL connection is closed")
        translated = translate_sql(sql)
        if translated == "":
            return PgCursor(None, noop=True)
        cursor = self._raw.cursor()
        cursor.executemany(translated, [tuple(item) for item in seq_of_params])
        return PgCursor(cursor)

    def commit(self) -> None:
        if self._closed:
            raise RuntimeError("formal-run PostgreSQL connection is closed")
        self._raw.commit()

    def rollback(self) -> None:
        if self._closed:
            raise RuntimeError("formal-run PostgreSQL connection is closed")
        self._raw.rollback()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._release is not None:
            self._release(self._raw)
        else:
            self._raw.close()

    def __enter__(self) -> "FormalPgConnection":
        return self

    def __exit__(self, exc_type, exc, _traceback) -> bool:
        if self._closed:
            return False
        try:
            if exc_type is None:
                self._raw.commit()
            else:
                self._raw.rollback()
        finally:
            self.close()
        return False


class FormalPgPool:
    """A deliberately small bounded connection pool.

    psycopg_pool is not part of the runtime dependency set.  The formal
    authority is low-volume, so a bounded semaphore + idle queue is sufficient
    and keeps the Cloud SQL connection budget explicit.
    """

    def __init__(self, *, connect: Callable[[], Any], max_size: int) -> None:
        if max_size < 1:
            raise ValueError("formal-run pool size must be positive")
        self._connect = connect
        self._max_size = max_size
        self._slots = threading.BoundedSemaphore(max_size)
        self._idle: queue.LifoQueue[Any] = queue.LifoQueue(maxsize=max_size)
        self._closed = threading.Event()

    @property
    def max_size(self) -> int:
        return self._max_size

    def _acquire_raw(self) -> Any:
        self._slots.acquire()
        try:
            while True:
                try:
                    raw = self._idle.get_nowait()
                except queue.Empty:
                    return self._connect()
                if getattr(raw, "closed", False):
                    try:
                        raw.close()
                    except Exception:
                        pass
                    continue
                return raw
        except BaseException:
            self._slots.release()
            raise

    def connect(self) -> FormalPgConnection:
        if self._closed.is_set():
            raise IdempotencyUnavailable("formal-run PostgreSQL pool is closed")
        raw = self._acquire_raw()
        return FormalPgConnection(raw, release=self._release)

    def _release(self, raw: Any) -> None:
        try:
            if getattr(raw, "closed", False):
                return
            status = getattr(getattr(raw, "info", None), "transaction_status", 0)
            if status:
                try:
                    raw.rollback()
                except Exception:
                    try:
                        raw.close()
                    except Exception:
                        pass
                    return
            self._idle.put_nowait(raw)
        finally:
            self._slots.release()

    def close(self) -> None:
        self._closed.set()
        while True:
            try:
                raw = self._idle.get_nowait()
            except queue.Empty:
                break
            try:
                raw.close()
            except Exception:
                pass


def make_formal_run_pool(
    *, env: Any = None, max_size: int | None = None
) -> FormalPgPool:
    size = _pool_size_from_env() if max_size is None else max_size
    return FormalPgPool(connect=make_formal_run_connect(env=env), max_size=size)
