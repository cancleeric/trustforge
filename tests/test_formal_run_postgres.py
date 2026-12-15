"""Real PostgreSQL integration tests for the formal-run shared authority.

These tests run only when an explicitly local test PostgreSQL is configured:

    TRUSTFORGE_TEST_POSTGRES_HOST=127.0.0.1
    TRUSTFORGE_TEST_POSTGRES_PORT=5432
    TRUSTFORGE_TEST_POSTGRES_DB=<test db>
    TRUSTFORGE_TEST_POSTGRES_USER=<test user>
    TRUSTFORGE_TEST_POSTGRES_PASSWORD_FILE=<0600 password file>

The fixture creates a uniquely named schema, applies the same logical table
shape as the production migration, and drops the schema afterwards.  It refuses
non-loopback hosts so an incidental env setting cannot point it at production.
"""

from __future__ import annotations

import base64
import logging
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

from trustforge.formal_budget_reservation_postgres import PostgresFormalBudgetAuthority
from trustforge.formal_rate_limit_postgres import PostgresFormalRateLimitStore
from trustforge.formal_run_purge_postgres import PostgresFormalPurgeStore
from trustforge.formal_run_idempotency import (
    FormalRunReceipt,
    IdempotencyUnavailable,
    TerminalSafeResponse,
    HmacValue,
    StaleFencingToken,
    build_identity,
    parse_idempotency_key,
    request_fingerprint,
)
from trustforge.formal_run_idempotency_postgres import PostgresFormalRunIdempotencyStore
from trustforge.formal_run_postgres import FormalPgPool

NOW = datetime(2026, 7, 30, 8, tzinfo=timezone.utc)

_REQUIRED_ENV = (
    "TRUSTFORGE_TEST_POSTGRES_HOST",
    "TRUSTFORGE_TEST_POSTGRES_DB",
    "TRUSTFORGE_TEST_POSTGRES_USER",
    "TRUSTFORGE_TEST_POSTGRES_PASSWORD_FILE",
)
pytestmark = pytest.mark.skipif(
    not all(os.environ.get(key) for key in _REQUIRED_ENV),
    reason="local PostgreSQL integration env is not configured",
)

_SCHEMA_SQL = """
CREATE TABLE formal_run_idempotency (
    namespace TEXT NOT NULL,
    scope_locator TEXT NOT NULL,
    caller_key_id TEXT NOT NULL,
    caller_scope_hmac TEXT NOT NULL,
    key_key_id TEXT NOT NULL,
    key_hmac TEXT NOT NULL,
    key_epoch TEXT NOT NULL,
    fingerprint_key_id TEXT NOT NULL,
    request_fingerprint_hmac TEXT NOT NULL,
    fingerprint_version TEXT NOT NULL,
    state TEXT NOT NULL,
    owner_fencing_token BIGINT NOT NULL,
    lease_expires_at TIMESTAMPTZ,
    receipt_body TEXT,
    receipt_id TEXT,
    question_id TEXT,
    job_id TEXT,
    result_id TEXT,
    disposition TEXT,
    locale TEXT,
    operation_id TEXT,
    outbox_state TEXT,
    dispatch_state TEXT,
    provider_operation_id TEXT,
    cost_policy_version TEXT,
    cost_policy_digest TEXT,
    reservation_id TEXT,
    max_reserved_cost TEXT,
    settlement_state TEXT,
    reconciliation_state TEXT,
    terminal_error_code TEXT,
    terminal_http_status BIGINT,
    terminal_response_schema_version TEXT,
    terminal_safe_response_body TEXT,
    terminal_replay_headers TEXT,
    terminal_response_digest TEXT,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    terminal_at DOUBLE PRECISION,
    expires_at DOUBLE PRECISION,
    PRIMARY KEY (namespace, caller_key_id, caller_scope_hmac, key_key_id, key_hmac)
);
CREATE TABLE formal_run_idempotency_tombstone (
    namespace TEXT NOT NULL,
    scope_locator TEXT NOT NULL,
    caller_key_id TEXT NOT NULL,
    caller_scope_hmac TEXT NOT NULL,
    key_key_id TEXT NOT NULL,
    key_hmac TEXT NOT NULL,
    key_epoch TEXT NOT NULL,
    retain_until DOUBLE PRECISION,
    PRIMARY KEY (namespace, caller_key_id, caller_scope_hmac, key_key_id, key_hmac)
);
CREATE TABLE formal_run_content_guard (
    namespace TEXT NOT NULL,
    scope_locator TEXT NOT NULL,
    content_key_id TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    job_id TEXT NOT NULL,
    result_id TEXT NOT NULL,
    locale TEXT NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (namespace, scope_locator, content_key_id, content_digest)
);
CREATE UNIQUE INDEX uq_formal_operation_scope
    ON formal_run_idempotency(namespace, scope_locator, operation_id)
    WHERE operation_id IS NOT NULL AND disposition IN ('created','fresh-created');
CREATE UNIQUE INDEX uq_formal_job_scope
    ON formal_run_idempotency(namespace, scope_locator, job_id)
    WHERE job_id IS NOT NULL AND disposition IN ('created','fresh-created');
CREATE UNIQUE INDEX uq_formal_reservation_scope
    ON formal_run_idempotency(namespace, scope_locator, reservation_id)
    WHERE reservation_id IS NOT NULL AND disposition IN ('created','fresh-created');
CREATE UNIQUE INDEX uq_formal_provider_operation_scope
    ON formal_run_idempotency(namespace, scope_locator, provider_operation_id)
    WHERE provider_operation_id IS NOT NULL AND disposition IN ('created','fresh-created');
CREATE TABLE formal_budget_day (
    day TEXT PRIMARY KEY,
    reserved_total TEXT NOT NULL,
    spent_total TEXT NOT NULL DEFAULT '0'
);
CREATE TABLE formal_budget_reservation (
    reservation_id TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    amount TEXT NOT NULL,
    state TEXT NOT NULL,
    actual_cost TEXT
);
CREATE TABLE formal_rate_limit (
    bucket TEXT NOT NULL,
    key_hash TEXT NOT NULL,
    window_start BIGINT NOT NULL,
    request_count INTEGER NOT NULL,
    PRIMARY KEY (bucket, key_hash, window_start)
);
CREATE INDEX idx_formal_rate_limit_window ON formal_rate_limit(window_start);
"""


def _key(epoch: str = "202607", byte: int = 7) -> str:
    encoded = base64.urlsafe_b64encode(bytes([byte]) * 16).decode().rstrip("=")
    return f"tf1.{epoch}.{encoded}"


def _identity(raw_key: str | None = None, caller: str = "tenant-a"):
    parsed = parse_idempotency_key(raw_key or _key())
    return parsed, build_identity(
        namespace="formal-analysis",
        caller_scope=caller,
        parsed_key=parsed,
        caller_secret=b"c" * 32,
        caller_key_id="caller-v1",
        idempotency_secret=b"k" * 32,
        idempotency_key_id="key-v1",
        retention_locator_secret=b"l" * 32,
    )


def _fingerprint(
    *, question: str = "Assess risk", locale: str = "zh-Hant", fresh: bool = False
):
    return request_fingerprint(
        b"f" * 32,
        "fingerprint-v1",
        coin=" btc ",
        mode="risk",
        question=question,
        locale=locale,
        fresh=fresh,
    )


def _lookup(
    parsed,
    ident,
    fp=None,
    *,
    candidate_identities=(),
    candidate_fingerprints=(),
):
    from trustforge.formal_run_idempotency import FormalRunLookup

    return FormalRunLookup(
        parsed_key=parsed,
        primary_identity=ident,
        primary_fingerprint=fp or _fingerprint(),
        candidate_identities=tuple(candidate_identities),
        candidate_fingerprints=tuple(candidate_fingerprints),
    )


def _receipt(*, disposition: str = "created") -> FormalRunReceipt:
    return FormalRunReceipt(
        receipt_id="frc_1",
        question_id="q_1",
        job_id="job_1",
        result_id="result_1",
        state="accepted",
        origin="manual",
        disposition=disposition,
        locale="zh-Hant",
        created_at="2026-07-30T08:00:00Z",
    )


def _bind(store, ident, token) -> None:
    store.bind(
        identity=ident,
        fencing_token=token,
        receipt=_receipt(),
        operation_id="op_postgres_1",
        outbox_state="pending",
        dispatch_state="not_dispatched",
        reservation_id="res_postgres_1",
        max_reserved_cost="1.25",
        provider_operation_id="provider-postgres-1",
        cost_policy_version="cost-v1",
        cost_policy_digest="d" * 64,
        settlement_state="reserved",
        reconciliation_state="pending",
        now=NOW,
    )


def _bind_content(
    store,
    ident,
    token,
    suffix: str,
    *,
    content: HmacValue | None = None,
    content_candidates=(),
    content_scopes=(),
):
    return store.bind_with_content_decision(
        identity=ident,
        fencing_token=token,
        receipt=FormalRunReceipt(
            receipt_id=f"frc_content_{suffix}",
            question_id=f"q_content_{suffix}",
            job_id=f"job_content_{suffix}",
            result_id=f"result_content_{suffix}",
            state="accepted",
            origin="manual",
            disposition="created",
            locale="zh-Hant",
            created_at="2026-07-30T08:00:00Z",
        ),
        operation_id=f"op_content_{suffix}",
        content=content or HmacValue("content-v1", "e" * 64),
        content_candidates=tuple(content_candidates),
        content_scopes=tuple(content_scopes),
        fresh=False,
        now=NOW,
        reservation_id=f"res_content_{suffix}",
        max_reserved_cost="1",
        provider_operation_id=f"provider_content_{suffix}",
        cost_policy_version="cost-v1",
        cost_policy_digest="d" * 64,
    )


@pytest.fixture
def pg_authority():
    host = os.environ["TRUSTFORGE_TEST_POSTGRES_HOST"]
    if host not in {"127.0.0.1", "localhost", "::1"}:
        pytest.skip("formal-run PostgreSQL integration tests are localhost-only")
    password = Path(os.environ["TRUSTFORGE_TEST_POSTGRES_PASSWORD_FILE"]).read_text(
        encoding="utf-8"
    )
    base_params = {
        "dbname": os.environ["TRUSTFORGE_TEST_POSTGRES_DB"],
        "user": os.environ["TRUSTFORGE_TEST_POSTGRES_USER"],
        "password": password,
        "host": host,
        "port": int(os.environ.get("TRUSTFORGE_TEST_POSTGRES_PORT", "5432")),
        "connect_timeout": 5,
    }
    schema = f"formal_run_test_{uuid.uuid4().hex[:12]}"
    admin = psycopg.connect(**base_params, autocommit=True)
    try:
        admin.execute(f'CREATE SCHEMA "{schema}"')
        admin.execute(f'SET search_path TO "{schema}"')
        for statement in _SCHEMA_SQL.split(";"):
            if statement.strip():
                admin.execute(statement)

        def connect():
            params = dict(base_params)
            params["options"] = (
                f"-c search_path={schema} -c statement_timeout=15000 "
                "-c lock_timeout=5000"
            )
            return psycopg.connect(**params, autocommit=False)

        pool = FormalPgPool(connect=connect, max_size=2)
        store = PostgresFormalRunIdempotencyStore(pool=pool, environment="test")
        budget = PostgresFormalBudgetAuthority(pool=pool, environment="test")
        yield SimpleNamespace(
            store=store,
            budget=budget,
            pool=pool,
            schema=schema,
            connect=connect,
        )
    finally:
        try:
            if "pool" in locals():
                pool.close()
        finally:
            admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            admin.close()


def test_postgres_acquire_conflict_bind_and_replay(pg_authority):
    store = pg_authority.store
    parsed, ident = _identity()
    fp = _fingerprint()
    owner = store.acquire(
        lookup=_lookup(parsed, ident, fp), now=NOW, lease_seconds=30
    )
    assert owner.kind == "owner"
    assert owner.fencing_token == 1

    with pg_authority.pool.connect() as db:
        lease_type = db.execute(
            "SELECT pg_typeof(lease_expires_at)::text AS type "
            "FROM formal_run_idempotency"
        ).fetchone()["type"]
    assert lease_type == "timestamp with time zone"

    assert (
        store.acquire(
            lookup=_lookup(parsed, ident, fp), now=NOW, lease_seconds=30
        ).kind
        == "in_progress"
    )
    assert (
        store.acquire(
            lookup=_lookup(parsed, ident, _fingerprint(question="Different")),
            now=NOW,
            lease_seconds=30,
        ).kind
        == "conflict"
    )
    _bind(store, ident, 1)
    replay = store.acquire(
        lookup=_lookup(parsed, ident, fp),
        now=NOW + timedelta(days=40),
        lease_seconds=30,
    )
    assert replay.kind == "replay"
    assert replay.receipt == _receipt()


def test_postgres_expired_lease_takeover_uses_database_clock(pg_authority):
    store = pg_authority.store
    parsed, ident = _identity()
    fp = _fingerprint()
    first = store.acquire(lookup=_lookup(parsed, ident, fp), now=NOW, lease_seconds=30)
    assert first.kind == "owner" and first.fencing_token == 1

    with pg_authority.pool.connect() as db:
        db.execute(
            "UPDATE formal_run_idempotency "
            "SET lease_expires_at = clock_timestamp() - interval '1 second'"
        )
        db.commit()
    # The passed `now` is intentionally still at the original time.  The
    # Postgres adapter must compare the lease with the database clock.
    second = store.acquire(lookup=_lookup(parsed, ident, fp), now=NOW, lease_seconds=30)
    assert second.kind == "owner"
    assert second.fencing_token == 2
    with pytest.raises(StaleFencingToken):
        _bind(store, ident, 1)


def test_postgres_same_key_racing_acquire_has_one_owner(pg_authority):
    store = pg_authority.store
    parsed, ident = _identity()
    fp = _fingerprint()
    barrier = threading.Barrier(2)

    def acquire_once():
        barrier.wait(timeout=5)
        return store.acquire(
            lookup=_lookup(parsed, ident, fp), now=NOW, lease_seconds=30
        ).kind

    with ThreadPoolExecutor(max_workers=2) as pool:
        kinds = list(pool.map(lambda _index: acquire_once(), range(2)))
    assert sorted(kinds) == ["in_progress", "owner"]


def test_postgres_content_guard_is_reused(pg_authority):
    store = pg_authority.store
    first_parsed, first_ident = _identity(_key(byte=41))
    first = store.acquire(
        lookup=_lookup(first_parsed, first_ident), now=NOW, lease_seconds=30
    )
    created = _bind_content(store, first_ident, first.fencing_token or 0, "first")
    assert created is not None and created.disposition == "created"

    second_parsed, second_ident = _identity(_key(byte=42))
    second = store.acquire(
        lookup=_lookup(second_parsed, second_ident), now=NOW, lease_seconds=30
    )
    reused = _bind_content(store, second_ident, second.fencing_token or 0, "second")
    assert reused is not None and reused.disposition == "reused"
    assert (reused.job_id, reused.result_id) == (created.job_id, created.result_id)


def test_postgres_budget_reserve_release_and_settle(pg_authority):
    budget = pg_authority.budget
    first = budget.reserve(
        reservation_id="pg-budget-1",
        spent=Decimal("0"),
        cost=Decimal("0.40"),
        cap=Decimal("1"),
        now=NOW,
    )
    assert first is not None
    assert (
        budget.reserve(
            reservation_id="pg-budget-1",
            spent=Decimal("0"),
            cost=Decimal("0.40"),
            cap=Decimal("1"),
            now=NOW,
        )
        == first
    )
    assert (
        budget.reserve(
            reservation_id="pg-budget-2",
            spent=Decimal("0"),
            cost=Decimal("0.70"),
            cap=Decimal("1"),
            now=NOW,
        )
        is None
    )
    assert budget.release(first) is True
    assert budget.release(first) is False
    second = budget.reserve(
        reservation_id="pg-budget-2",
        spent=Decimal("0"),
        cost=Decimal("0.40"),
        cap=Decimal("1"),
        now=NOW,
    )
    assert second is not None
    assert budget.settle(second, Decimal("0.30")) is True
    assert budget.lookup("pg-budget-2") is None
    assert budget.settle(second, Decimal("0.30")) is True
    assert (
        budget.reserve(
            reservation_id="pg-budget-3",
            spent=Decimal("0"),
            cost=Decimal("0.71"),
            cap=Decimal("1"),
            now=NOW,
        )
        is None
    )


def test_postgres_zero_actual_cost_releases_reservation_headroom(pg_authority):
    budget = pg_authority.budget
    token = budget.reserve(
        reservation_id="pg-zero-actual",
        spent=Decimal("0"),
        cost=Decimal("0.40"),
        cap=Decimal("0.40"),
        now=NOW,
    )
    assert token is not None
    # llm_mode=off: actual settles at $0 and the reserved headroom must return.
    assert budget.settle(token, Decimal("0")) is True
    assert budget.reserve(
        reservation_id="pg-after-zero-actual",
        spent=Decimal("0"),
        cost=Decimal("0.40"),
        cap=Decimal("0.40"),
        now=NOW,
    ) is not None


def test_postgres_runtime_selects_postgres_store_and_budget(pg_authority, monkeypatch):
    import trustforge.formal_run_runtime as runtime

    monkeypatch.setenv("TRUSTFORGE_ENV", "production")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_BACKEND", "postgres")
    monkeypatch.setenv("ANALYSIS_BACKEND", "postgres")
    monkeypatch.setattr(runtime, "_formal_run_postgres_pool", lambda: pg_authority.pool)
    store = runtime.formal_run_store()
    budget = runtime._formal_budget_authority("production")
    assert isinstance(store, PostgresFormalRunIdempotencyStore)
    assert isinstance(budget, PostgresFormalBudgetAuthority)
    assert store._pool is pg_authority.pool
    assert budget._pool is pg_authority.pool


def test_postgres_content_key_rotation_reuses_existing_guard(pg_authority):
    store = pg_authority.store
    first_parsed, first_ident = _identity(_key(byte=51))
    first = store.acquire(
        lookup=_lookup(first_parsed, first_ident), now=NOW, lease_seconds=30
    )
    first_receipt = _bind_content(
        store, first_ident, first.fencing_token or 0, "rotation_first"
    )
    second_parsed, second_ident = _identity(_key(byte=52))
    second = store.acquire(
        lookup=_lookup(second_parsed, second_ident), now=NOW, lease_seconds=30
    )
    reused = _bind_content(
        store,
        second_ident,
        second.fencing_token or 0,
        "rotation_second",
        content=HmacValue("content-v2", "f" * 64),
        content_candidates=(HmacValue("content-v1", "e" * 64),),
    )
    assert reused is not None and reused.disposition == "reused"
    assert reused.job_id == first_receipt.job_id
    assert reused.result_id == first_receipt.result_id


def test_postgres_retention_scope_rotation_replays_old_receipt(pg_authority):
    store = pg_authority.store
    parsed, old_ident = _identity(_key(byte=53))
    owner = store.acquire(
        lookup=_lookup(parsed, old_ident), now=NOW, lease_seconds=30
    )
    _bind(store, old_ident, owner.fencing_token or 0)
    new_ident = build_identity(
        namespace="formal-analysis",
        caller_scope="tenant-a",
        parsed_key=parsed,
        caller_secret=b"c" * 32,
        caller_key_id="caller-v1",
        idempotency_secret=b"k" * 32,
        idempotency_key_id="key-v1",
        retention_locator_secret=b"m" * 32,
    )
    replay = store.acquire(
        lookup=_lookup(parsed, new_ident, candidate_identities=(old_ident,)),
        now=NOW,
        lease_seconds=30,
    )
    assert replay.kind == "replay"
    assert replay.authority_identity == old_ident


def test_postgres_content_guard_reuse_across_retention_scope_candidates(pg_authority):
    store = pg_authority.store
    old_parsed, old_ident = _identity(_key(byte=54))
    owner = store.acquire(
        lookup=_lookup(old_parsed, old_ident), now=NOW, lease_seconds=30
    )
    old_receipt = _bind_content(store, old_ident, owner.fencing_token or 0, "scope_old")
    new_parsed, new_ident = _identity(_key(byte=55))
    # The second identity has a rotated retention scope and a different key.
    another = build_identity(
        namespace="formal-analysis",
        caller_scope="tenant-a",
        parsed_key=new_parsed,
        caller_secret=b"c" * 32,
        caller_key_id="caller-v1",
        idempotency_secret=b"k" * 32,
        idempotency_key_id="key-v1",
        retention_locator_secret=b"m" * 32,
    )
    second_owner = store.acquire(
        lookup=_lookup(new_parsed, another), now=NOW, lease_seconds=30
    )
    reused = _bind_content(
        store,
        another,
        second_owner.fencing_token or 0,
        "scope_new",
        content_scopes=(old_ident.scope_locator,),
    )
    assert reused is not None and reused.disposition == "reused"
    assert reused.job_id == old_receipt.job_id
    assert reused.result_id == old_receipt.result_id


def test_postgres_database_error_is_redacted(pg_authority, caplog):
    import psycopg

    store = pg_authority.store

    class FailingPool:
        def connect(self):
            raise psycopg.OperationalError(
                "host=db.secret.internal password=super-secret"
            )

    original_pool = store._pool
    store._pool = FailingPool()
    parsed, ident = _identity(_key(byte=60))
    try:
        with caplog.at_level(
            logging.ERROR, logger="trustforge.formal_run_postgres"
        ):
            with pytest.raises(IdempotencyUnavailable) as excinfo:
                store.acquire(
                    lookup=_lookup(parsed, ident), now=NOW, lease_seconds=30
                )
    finally:
        store._pool = original_pool
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__ is True
    assert "db.secret.internal" not in str(excinfo.value)
    assert "super-secret" not in caplog.text
    assert "formal-run PostgreSQL operation failed" in caplog.text
    assert "operation=acquire" in caplog.text


def test_postgres_formal_rate_limit_is_shared_hashed_and_bounded(pg_authority):
    first = PostgresFormalRateLimitStore(pool=pg_authority.pool)
    second = PostgresFormalRateLimitStore(pool=pg_authority.pool)
    now = 1_800_000_000.0
    assert first.try_increment("analysis-write", "203.0.113.5", 30, 2, now=now) is True
    assert second.try_increment("analysis-write", "203.0.113.5", 30, 2, now=now) is True
    assert first.try_increment("analysis-write", "203.0.113.5", 30, 2, now=now) is False
    assert second.try_increment("analysis-write", "203.0.113.6", 30, 1, now=now) is True
    with pg_authority.pool.connect() as db:
        rows = db.execute(
            "SELECT bucket, key_hash, window_start, request_count "
            "FROM formal_rate_limit"
        ).fetchall()
    for row in rows:
        assert len(row["key_hash"]) == 64
        assert "203.0.113." not in row["key_hash"]
    assert sorted(row["request_count"] for row in rows) == [1, 2]


def test_postgres_formal_rate_limit_is_atomic_across_connections(pg_authority):
    first = PostgresFormalRateLimitStore(pool=pg_authority.pool)
    second = PostgresFormalRateLimitStore(pool=pg_authority.pool)
    now = 1_800_000_000.0
    barrier = threading.Barrier(2)

    def attempt(limiter):
        barrier.wait(timeout=5)
        return limiter.try_increment(
            "analysis-write", "203.0.113.7", 30, 1, now=now
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, (first, second)))
    assert sorted(results) == [False, True]


def test_postgres_formal_purge_enforces_tombstone_content_and_rate_retention(pg_authority):
    store = pg_authority.store
    # An expired terminal receipt that the purge must convert to a tombstone.
    parsed, ident = _identity(_key(byte=70))
    owner = store.acquire(
        lookup=_lookup(parsed, ident), now=NOW, lease_seconds=30
    )
    store.fail_terminal(
        identity=ident,
        fencing_token=owner.fencing_token or 0,
        response=TerminalSafeResponse(
            status=409,
            code="safe_failure",
            schema_version="error/v1",
            body={"ok": False, "data": None, "error": {"code": "safe_failure"}},
            replay_headers={},
        ),
        now=NOW,
        expires_at=NOW + timedelta(days=1),
    )
    # An active content guard with the 300-second lifetime.
    cparsed, cident = _identity(_key(byte=71))
    cowner = store.acquire(
        lookup=_lookup(cparsed, cident), now=NOW, lease_seconds=30
    )
    _bind_content(store, cident, cowner.fencing_token or 0, "purge_guard")
    limiter = PostgresFormalRateLimitStore(pool=pg_authority.pool)
    assert limiter.try_increment(
        "analysis-write", "203.0.113.9", 30, 10, now=NOW.timestamp()
    ) is True
    purge = PostgresFormalPurgeStore(pool=pg_authority.pool)

    first = purge.purge(now=NOW + timedelta(days=2))
    assert first["terminal_tombstoned"] >= 1
    assert first["terminal_rows_deleted"] >= 1
    assert first["content_guards_deleted"] >= 1
    assert first["tombstones_deleted"] == 0
    identity_args = (
        ident.namespace,
        ident.scope_locator,
        ident.caller_scope_hmac.key_id,
        ident.caller_scope_hmac.digest,
        ident.key_hmac.key_id,
        ident.key_hmac.digest,
    )
    with pg_authority.pool.connect() as db:
        remaining = db.execute(
            "SELECT count(*) AS n FROM formal_run_idempotency "
            "WHERE namespace=? AND scope_locator=? AND caller_key_id=? "
            "AND caller_scope_hmac=? AND key_key_id=? AND key_hmac=?",
            identity_args,
        ).fetchone()
        tombstone = db.execute(
            "SELECT count(*) AS n FROM formal_run_idempotency_tombstone "
            "WHERE namespace=? AND scope_locator=? AND caller_key_id=? "
            "AND caller_scope_hmac=? AND key_key_id=? AND key_hmac=?",
            identity_args,
        ).fetchone()
        guards = db.execute(
            "SELECT count(*) AS n FROM formal_run_content_guard"
        ).fetchone()
        rate_rows = db.execute(
            "SELECT count(*) AS n FROM formal_rate_limit"
        ).fetchone()
    assert remaining["n"] == 0
    assert tombstone["n"] == 1
    assert guards["n"] == 0
    assert rate_rows["n"] == 1

    second = purge.purge(now=NOW + timedelta(days=10))
    assert second["rate_limits_deleted"] >= 1
    assert second["tombstones_deleted"] == 0

    third = purge.purge(now=NOW + timedelta(days=40))
    assert third["tombstones_deleted"] >= 1
    with pg_authority.pool.connect() as db:
        rate_rows = db.execute(
            "SELECT count(*) AS n FROM formal_rate_limit"
        ).fetchone()
        tombstone = db.execute(
            "SELECT count(*) AS n FROM formal_run_idempotency_tombstone"
        ).fetchone()
    assert rate_rows["n"] == 0
    assert tombstone["n"] == 0
