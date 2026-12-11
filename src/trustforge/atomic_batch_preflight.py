"""GCP Cloud Run + Cloud SQL atomic-batch readiness preflight (#1171).

Replaces the retired EC2 ``TRUSTFORGE_SHARED_ANALYSIS_DB_PATH`` mount check.
Every database statement issued here is read-only catalog inspection inside an
explicit ``READ ONLY`` transaction: this module never creates tables, alters
schema, or mutates data, and passing it never authorizes EXCLUSIVE cutover.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import os
import re
from typing import Any

from .pg_connect import connection_params_from_env


EXPECTED_DATABASE = "trustforge_db"
EXPECTED_RUNTIME_USER = "trustforge_app"
OWNER_ROLE = "trustforge_owner_role"
SCHEMA = "trustforge"

REQUIRED_POSTGRES_BACKENDS = (
    "ANALYSIS_BACKEND",
    "COST_LEDGER_BACKEND",
    "CACHE_BACKEND",
)

# Local-file / SQLite settings write to the Cloud Run ephemeral container layer
# (or silently split authority away from Cloud SQL) and are forbidden in GCP.
FORBIDDEN_LOCAL_PATH_ENVS = (
    "TRUSTFORGE_SHARED_ANALYSIS_DB_PATH",
    "TRUSTFORGE_SQLITE_PATH",
    "TRUSTFORGE_FORMAL_RUN_SQLITE_PATH",
    "TRUSTFORGE_FORMAL_BUDGET_SQLITE_PATH",
)

# AWS was decommissioned on 2026-12-09 (#1488); DynamoDB authority envs must
# not be reintroduced into GCP Cloud Run revisions.
FORBIDDEN_AWS_ENVS = (
    "TRUSTFORGE_ATOMIC_BATCH_TABLE",
    "TRUSTFORGE_FORMAL_RUN_DYNAMODB_TABLE",
)

SQL_IDENTITY = (
    "SELECT current_database() AS database_name, "
    "current_user AS current_user_name, session_user AS session_user_name"
)
SQL_ROLE_ATTRIBUTES = (
    "SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolreplication, "
    "rolbypassrls, "
    "pg_catalog.pg_has_role(current_user, 'trustforge_owner_role', 'MEMBER') "
    "AS is_owner_member "
    "FROM pg_catalog.pg_roles WHERE rolname = current_user"
)
SQL_SCHEMA = (
    "SELECT n.nspname AS schema_name, "
    "pg_catalog.pg_get_userbyid(n.nspowner) AS owner_name, "
    "pg_catalog.has_schema_privilege(current_user, n.oid, 'USAGE') AS has_usage, "
    "pg_catalog.has_schema_privilege(current_user, n.oid, 'CREATE') AS can_create "
    "FROM pg_catalog.pg_namespace n WHERE n.nspname = 'trustforge'"
)
SQL_TABLES = (
    "SELECT c.relname AS table_name, "
    "pg_catalog.pg_get_userbyid(c.relowner) AS owner_name "
    "FROM pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'trustforge' AND c.relkind IN ('r', 'p')"
)
SQL_COLUMNS = (
    "SELECT c.relname AS table_name, a.attname AS column_name, "
    "pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type "
    "FROM pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid "
    "WHERE n.nspname = 'trustforge' AND c.relkind IN ('r', 'p') "
    "AND a.attnum > 0 AND NOT a.attisdropped"
)
SQL_INDEXES = (
    "SELECT t.relname AS table_name, i.relname AS index_name, "
    "ix.indisunique AS is_unique, ix.indisprimary AS is_primary, "
    "array_agg(a.attname ORDER BY ord.ordinality) AS columns "
    "FROM pg_catalog.pg_index ix "
    "JOIN pg_catalog.pg_class i ON i.oid = ix.indexrelid "
    "JOIN pg_catalog.pg_class t ON t.oid = ix.indrelid "
    "JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace "
    "JOIN LATERAL unnest(ix.indkey) WITH ORDINALITY AS ord(attnum, ordinality) ON true "
    "JOIN pg_catalog.pg_attribute a ON a.attrelid = t.oid AND a.attnum = ord.attnum "
    "WHERE n.nspname = 'trustforge' AND ix.indisvalid "
    "GROUP BY t.relname, i.relname, ix.indisunique, ix.indisprimary"
)
# pg_trigger.tgtype bitmask: ROW=0x01, BEFORE=0x02, INSERT=0x04, DELETE=0x08,
# UPDATE=0x10, TRUNCATE=0x20. Exact bitmask comparison avoids matching the
# event name inside a trigger's identifier (e.g. *_no_update on BEFORE DELETE).
SQL_TRIGGERS = (
    "SELECT c.relname AS table_name, tg.tgname AS trigger_name, "
    "tg.tgenabled AS enabled, tg.tgtype AS trigger_type, "
    "p.proname AS function_name, pn.nspname AS function_schema "
    "FROM pg_catalog.pg_trigger tg "
    "JOIN pg_catalog.pg_class c ON c.oid = tg.tgrelid "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "JOIN pg_catalog.pg_proc p ON p.oid = tg.tgfoid "
    "JOIN pg_catalog.pg_namespace pn ON pn.oid = p.pronamespace "
    "WHERE n.nspname = 'trustforge' AND NOT tg.tgisinternal"
)
SQL_TABLE_PRIVILEGES = (
    "SELECT c.relname AS table_name, "
    "pg_catalog.has_table_privilege(current_user, c.oid, 'SELECT') AS can_select, "
    "pg_catalog.has_table_privilege(current_user, c.oid, 'INSERT') AS can_insert, "
    "pg_catalog.has_table_privilege(current_user, c.oid, 'UPDATE') AS can_update, "
    "pg_catalog.has_table_privilege(current_user, c.oid, 'DELETE') AS can_delete, "
    "pg_catalog.has_table_privilege(current_user, c.oid, 'TRUNCATE') AS can_truncate, "
    "pg_catalog.has_table_privilege(current_user, c.oid, 'REFERENCES') AS can_references, "
    "pg_catalog.has_table_privilege(current_user, c.oid, 'TRIGGER') AS can_trigger "
    "FROM pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'trustforge' AND c.relkind IN ('r', 'p')"
)
SQL_PUBLIC_TABLE_PRIVILEGES = (
    "SELECT c.relname AS table_name, a.privilege_type AS privilege_type "
    "FROM pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "CROSS JOIN LATERAL pg_catalog.aclexplode(c.relacl) AS a "
    "WHERE n.nspname = 'trustforge' AND c.relkind IN ('r', 'p') "
    "AND a.grantee = 0"
)
SQL_SEQUENCE_PRIVILEGES = (
    "SELECT t.relname AS table_name, s.relname AS sequence_name, "
    "pg_catalog.has_sequence_privilege(current_user, s.oid, 'USAGE') AS has_usage, "
    "pg_catalog.has_sequence_privilege(current_user, s.oid, 'UPDATE') AS has_update, "
    "pg_catalog.has_sequence_privilege('PUBLIC', s.oid, 'USAGE') AS public_usage "
    "FROM pg_catalog.pg_class s "
    "JOIN pg_catalog.pg_namespace n ON n.oid = s.relnamespace "
    "JOIN pg_catalog.pg_depend d ON d.objid = s.oid AND d.deptype IN ('i', 'a') "
    "AND d.classid = 'pg_catalog.pg_class'::pg_catalog.regclass "
    "JOIN pg_catalog.pg_class t ON t.oid = d.refobjid "
    "JOIN pg_catalog.pg_attribute a ON a.attrelid = t.oid AND a.attnum = d.refobjsubid "
    "WHERE n.nspname = 'trustforge' AND s.relkind = 'S'"
)
SQL_TRANSACTION_STATE = (
    "SELECT pg_catalog.current_setting('transaction_read_only') AS transaction_read_only, "
    "pg_catalog.current_setting('transaction_isolation') AS transaction_isolation"
)

# (table, required columns, required unique column tuples, required non-unique
# index column tuples, runtime privileges)
# Sources: docs/db-steps/gcp-fullapp-storage/migration.sql,
#          docs/db-steps/gcp-analysis-flow/migration.sql,
#          docs/db-steps/gcp-analysis-flow-2/migration.sql,
#          multi_angle_batch_store.SQLiteAtomicMultiAngleBatchStore (authority).
_TABLE_SPECS: tuple[tuple[str, tuple[str, ...], tuple[tuple[str, ...], ...], tuple[tuple[str, ...], ...], tuple[str, ...]], ...] = (
    ("connector_cache", ("source_id", "coin", "docs_json", "fetched_at", "expires_at"),
     (("source_id", "coin"),), (("fetched_at",),), ("SELECT", "INSERT", "UPDATE")),
    ("cost_ledger", ("sequence", "run_id", "ts", "payload_json"),
     (("sequence",), ("run_id",)), (), ("SELECT", "INSERT")),
    ("analysis_snapshots", ("snapshot_id", "coin", "created_at", "source_revision", "docs_json", "document_count"),
     (("snapshot_id",),), (), ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("analysis_jobs",
     ("job_id", "snapshot_id", "coin", "mode", "question", "question_type", "state",
      "current_stage", "retry_count", "error", "created_at", "updated_at", "origin",
      "priority", "atomic_batch_id", "atomic_mode", "formal_operation_id",
      "formal_provider_operation_id", "formal_reservation_id", "formal_max_reserved_cost"),
     (("job_id",), ("snapshot_id", "coin", "mode", "question")), (("state", "priority", "created_at"),),
     ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("analysis_stage_runs",
     ("job_id", "stage", "state", "queue_entered_at", "started_at", "finished_at",
      "duration_sec", "event_count", "retry_count", "error"),
     (("job_id", "stage"),), (), ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("analysis_results", ("result_id", "job_id", "snapshot_id", "coin", "mode", "question", "payload_json", "published_at"),
     (("result_id",), ("job_id",)), (("coin", "mode", "question", "published_at"),),
     ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("formal_analysis_accounting_receipts",
     ("job_id", "provider_operation_id", "reservation_id", "max_reserved_cost",
      "actual_cost_micros", "call_count", "state", "updated_at"),
     (("job_id",),), (), ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("formal_analysis_accounting_calls", ("accounting_token", "job_id", "actual_cost_micros", "created_at"),
     (("accounting_token",),), (), ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("analysis_synthesis_claims", ("snapshot_id", "coin", "claimed_at"),
     (("snapshot_id", "coin"),), (), ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("analysis_multi_angle_runs", ("snapshot_id", "coin", "submitted_at"),
     (("snapshot_id", "coin"),), (), ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("analysis_multi_angle_requests",
     ("caller_hash", "idempotency_key_hash", "payload_fingerprint", "request_id",
      "state", "result_json", "error_code", "created_at", "updated_at", "expires_at"),
     (("caller_hash", "idempotency_key_hash"),), (), ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("analysis_atomic_projection_queue", ("batch_id", "request_json", "snapshot_json", "locale", "state", "result_json", "updated_at"),
     (("batch_id",),), (), ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("formal_analysis_projection_queue",
     ("operation_id", "job_id", "result_id", "question_id", "namespace", "scope_locator",
      "caller_key_id", "caller_scope_hmac", "key_key_id", "key_hmac", "coin", "mode",
      "question", "locale", "fencing_token", "claim_token", "claim_expires_at", "state",
      "created_at", "updated_at"),
     (("namespace", "scope_locator", "operation_id"), ("namespace", "scope_locator", "job_id")),
     (("state", "created_at", "operation_id"),), ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("formal_analysis_reconciliation_alerts",
     ("namespace", "scope_locator", "operation_id", "job_id", "reservation_id", "reason",
      "first_observed_at", "last_observed_at", "observation_count"),
     (("namespace", "scope_locator", "operation_id"),), (), ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("analysis_atomic_owners", ("job_id", "batch_id", "mode", "owner_token", "claimed_at"),
     (("job_id",), ("batch_id", "mode")), (), ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("analysis_atomic_terminal_failures", ("job_id", "terminal_state", "finalized_at"),
     (("job_id",),), (), ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("analysis_questions", ("question_id", "coin", "mode", "question", "active", "created_at", "updated_at"),
     (("question_id",), ("coin", "mode", "question")), (), ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("analysis_stage_attempts",
     ("attempt_id", "job_id", "stage", "attempt", "state", "started_at", "finished_at",
      "duration_sec", "retryable", "error"),
     (("attempt_id",),), (), ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("analysis_dead_letters", ("job_id", "stage", "coin", "mode", "question", "snapshot_id", "attempts", "error", "failed_at"),
     (("job_id",),), (), ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("analysis_retry_queue", ("job_id", "stage", "next_retry_at", "attempt", "error"),
     (("job_id", "stage"),), (), ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("analysis_conversation", ("message_id", "coin", "mode", "role", "content", "question_id", "job_id", "snapshot_id", "created_at"),
     (("message_id",),), (("coin", "mode", "created_at"),), ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("analysis_lineage_events",
     ("event_id", "event_type", "snapshot_id", "job_id", "stage", "entity_type",
      "entity_id", "parent_type", "parent_id", "metadata_json", "created_at"),
     (("event_id",),), (("job_id", "created_at"), ("snapshot_id", "created_at")),
     ("SELECT", "INSERT", "UPDATE", "DELETE")),
    ("trust_feature_values",
     ("feature_id", "schema_version", "feature_set", "entity_key", "feature_name",
      "event_time", "available_at", "value_json", "snapshot_id", "run_id",
      "source_reference", "created_at"),
     (("feature_id",),), (("entity_key", "feature_set", "feature_name", "event_time", "available_at"),),
     ("SELECT", "INSERT", "UPDATE", "DELETE")),
    # Atomic-batch authority tables (must be provisioned in Cloud SQL by DBA/CDO).
    ("atomic_budget", ("day", "remaining_usd", "reserved_total", "config_version"),
     (("day",),), (), ("SELECT", "INSERT", "UPDATE")),
    ("atomic_requests", ("caller_hash", "idempotency_key_hash", "fingerprint", "batch_id", "state"),
     (("caller_hash", "idempotency_key_hash"),), (), ("SELECT", "INSERT", "UPDATE")),
    ("atomic_batches", ("batch_id", "fingerprint", "payload_json"),
     (("batch_id",),), (), ("SELECT", "INSERT", "UPDATE")),
    ("atomic_allocations",
     ("batch_id", "mode", "job_id", "amount_usd", "state", "owner_token",
      "claim_extraction_slot", "evidence_narrative_slot", "claimed_at"),
     (("batch_id", "mode"),), (), ("SELECT", "INSERT", "UPDATE")),
    ("atomic_jobs", ("job_id", "batch_id", "mode", "state", "owner_token"),
     (("job_id",),), (), ("SELECT", "INSERT", "UPDATE")),
    ("atomic_settlements", ("batch_id", "actual_cost_usd", "released_usd", "synthesis_claimed"),
     (("batch_id",),), (), ("SELECT", "INSERT", "UPDATE")),
    ("atomic_synthesis_claims", ("batch_id", "state", "owner_token", "claimed_at", "lease_epoch"),
     (("batch_id",),), (), ("SELECT", "INSERT", "UPDATE")),
    ("atomic_call_costs",
     ("job_id", "slot", "batch_id", "mode", "owner_token", "accounting_token",
      "ledger_receipt", "actual_cost_usd", "tokens_in", "tokens_out"),
     (("job_id", "slot"), ("accounting_token",)), (), ("SELECT", "INSERT", "UPDATE")),
    ("atomic_job_outcomes",
     ("job_id", "batch_id", "mode", "state", "actual_cost_usd", "tokens_in", "tokens_out", "ledger_receipt"),
     (("job_id",),), (), ("SELECT", "INSERT", "UPDATE")),
)

# (table, trigger_name, event_keyword, function_name)
REQUIRED_APPEND_ONLY_TRIGGERS = (
    ("analysis_lineage_events", "analysis_lineage_no_update", "UPDATE", "reject_lineage_mutation"),
    ("analysis_lineage_events", "analysis_lineage_no_delete", "DELETE", "reject_lineage_mutation"),
    ("trust_feature_values", "trust_features_no_update", "UPDATE", "reject_feature_mutation"),
    ("trust_feature_values", "trust_features_no_delete", "DELETE", "reject_feature_mutation"),
)

_PRIVILEGE_COLUMNS = {
    "SELECT": "can_select",
    "INSERT": "can_insert",
    "UPDATE": "can_update",
    "DELETE": "can_delete",
    "TRUNCATE": "can_truncate",
    "REFERENCES": "can_references",
    "TRIGGER": "can_trigger",
}
_TRIGGER_EVENT_BITS = {"INSERT": 1 << 2, "DELETE": 1 << 3, "UPDATE": 1 << 4}
_EXPECTED_PAYLOAD_TYPES = frozenset({"text", "jsonb", "json"})
_READ_ONLY_START = re.compile(
    r"^\s*(SELECT\b|BEGIN\s+ISOLATION\s+LEVEL\s+REPEATABLE\s+READ\s+READ\s+ONLY\b|ROLLBACK\b)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PreflightIssue:
    code: str
    check: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "check": self.check, "message": self.message}


def _row_value(row: Any, key: str, index: int) -> Any:
    if isinstance(row, Mapping):
        return row[key]
    try:
        return row[key]
    except (KeyError, TypeError, IndexError):
        return row[index]


def _execute_readonly(conn: Any, sql: str) -> list[Any]:
    if not _READ_ONLY_START.match(sql):
        raise ValueError("preflight only permits read-only SQL")
    cursor = conn.cursor()
    try:
        cursor.execute(sql)
        if getattr(cursor, "description", None) is None:
            return []
        return list(cursor.fetchall())
    finally:
        close = getattr(cursor, "close", None)
        if callable(close):
            close()


def begin_readonly_snapshot(conn: Any) -> None:
    """Start a REPEATABLE READ READ ONLY snapshot, failing closed if impossible.

    psycopg with ``autocommit=False`` automatically sends a read-write ``BEGIN``
    before any statement, which turns a subsequent ``BEGIN ... READ ONLY`` into
    a no-op warning. Real psycopg connections must therefore be ``autocommit``
    and idle; already-open transactions are rejected rather than downgraded.
    """
    info = getattr(conn, "info", None)
    if info is not None:
        if not bool(getattr(conn, "autocommit", False)):
            raise RuntimeError("read-only snapshot requires an autocommit connection")
        if int(getattr(info, "transaction_status", 0)) != 0:  # 0 = TransactionStatus.IDLE
            raise RuntimeError("connection is already inside a transaction")
    elif getattr(conn, "_in_txn", False):
        raise RuntimeError("connection is already inside a transaction")

    _execute_readonly(conn, "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
    rows = _execute_readonly(conn, SQL_TRANSACTION_STATE)
    if len(rows) != 1:
        raise RuntimeError("cannot verify transaction read-only/isolation state")
    read_only = str(_row_value(rows[0], "transaction_read_only", 0)).strip().lower()
    isolation = re.sub(r"\s+", "", str(_row_value(rows[0], "transaction_isolation", 1))).lower()
    if read_only != "on" or isolation != "repeatableread":
        raise RuntimeError(
            f"expected READ ONLY REPEATABLE READ transaction, got read_only={read_only!r} isolation={isolation!r}"
        )


def check_backend_environment(env: Mapping[str, str]) -> list[PreflightIssue]:
    """Validate explicit postgres backends and reject ephemeral local storage."""
    issues: list[PreflightIssue] = []
    for name in REQUIRED_POSTGRES_BACKENDS:
        raw = env.get(name)
        if raw is None or not raw.strip():
            issues.append(PreflightIssue(
                "backend_not_explicit", "environment",
                f"{name} must be explicitly set to 'postgres' (unset falls back to a non-PostgreSQL default)",
            ))
        elif raw.strip().lower() != "postgres":
            issues.append(PreflightIssue(
                "backend_not_postgres", "environment",
                f"{name}={raw.strip().lower()!r} is not allowed in GCP Cloud Run; expected 'postgres'",
            ))
    for name in FORBIDDEN_LOCAL_PATH_ENVS:
        if env.get(name, "").strip():
            issues.append(PreflightIssue(
                "ephemeral_local_path_forbidden", "environment",
                f"{name} is set, but Cloud Run has no shared local disk and container storage is ephemeral; "
                "the legacy SQLite path (including TRUSTFORGE_SHARED_ANALYSIS_DB_PATH) is unsupported—"
                "use Cloud SQL PostgreSQL (ANALYSIS_BACKEND=postgres) instead",
            ))
    for name in FORBIDDEN_AWS_ENVS:
        if env.get(name, "").strip():
            issues.append(PreflightIssue(
                "aws_authority_retired", "environment",
                f"{name} is set, but AWS DynamoDB authority was retired in GCP (#1488); remove it",
            ))
    return issues


def check_connection_contract(env: Mapping[str, str]) -> list[PreflightIssue]:
    """Validate pg_connect env contract without ever exposing the password."""
    try:
        params = connection_params_from_env(
            dbname=EXPECTED_DATABASE, user=EXPECTED_RUNTIME_USER, env=env,
        )
    except RuntimeError as exc:
        return [PreflightIssue("pg_connect_invalid", "connection", str(exc))]
    options = str(params.get("options", ""))
    if (
        params.get("dbname") != EXPECTED_DATABASE
        or not params.get("host")
        or "statement_timeout" not in options
        or "lock_timeout" not in options
    ):
        return [PreflightIssue(
            "pg_connect_contract_incomplete", "connection",
            "pg_connect parameters must pin trustforge_db, host, and statement/lock timeouts",
        )]
    return []


def connect_readonly_from_env(env: Mapping[str, str] | None = None) -> Any:
    """Open an autocommit psycopg connection pinned to session read-only mode."""
    import psycopg

    params = connection_params_from_env(
        dbname=EXPECTED_DATABASE, user=EXPECTED_RUNTIME_USER, env=env,
    )
    params["options"] = (
        params.get("options", "") + " -c default_transaction_read_only=on"
    ).strip()
    return psycopg.connect(**params, autocommit=True)


def check_database_identity(
    conn: Any, *, expected_user: str = EXPECTED_RUNTIME_USER,
) -> list[PreflightIssue]:
    issues: list[PreflightIssue] = []
    identity_rows = _execute_readonly(conn, SQL_IDENTITY)
    if len(identity_rows) != 1:
        return [PreflightIssue("identity_unavailable", "identity", "cannot read database identity")]
    row = identity_rows[0]
    database = str(_row_value(row, "database_name", 0))
    current_user = str(_row_value(row, "current_user_name", 1))
    session_user = str(_row_value(row, "session_user_name", 2))
    if database != EXPECTED_DATABASE:
        issues.append(PreflightIssue(
            "wrong_database", "identity",
            f"connected database is {database!r}; expected {EXPECTED_DATABASE!r}",
        ))
    if current_user != expected_user or session_user != expected_user:
        issues.append(PreflightIssue(
            "unexpected_runtime_role", "identity",
            f"runtime must connect directly as {expected_user!r} (current_user/session_user mismatch)",
        ))
    role_rows = _execute_readonly(conn, SQL_ROLE_ATTRIBUTES)
    if len(role_rows) != 1:
        issues.append(PreflightIssue("role_unavailable", "identity", "runtime role is missing from pg_roles"))
    else:
        role = role_rows[0]
        flags = {
            "superuser": bool(_row_value(role, "rolsuper", 1)),
            "createrole": bool(_row_value(role, "rolcreaterole", 2)),
            "createdb": bool(_row_value(role, "rolcreatedb", 3)),
            "replication": bool(_row_value(role, "rolreplication", 4)),
            "bypassrls": bool(_row_value(role, "rolbypassrls", 5)),
            "owner_member": bool(_row_value(role, "is_owner_member", 6)),
        }
        elevated = [name for name, enabled in flags.items() if enabled]
        if elevated:
            issues.append(PreflightIssue(
                "elevated_runtime_role", "identity",
                "runtime role must be non-superuser and non-owner; forbidden attributes: "
                + ", ".join(elevated),
            ))
    schema_rows = _execute_readonly(conn, SQL_SCHEMA)
    if not schema_rows:
        issues.append(PreflightIssue("schema_missing", "identity", f"schema {SCHEMA!r} does not exist"))
    else:
        schema = schema_rows[0]
        owner = str(_row_value(schema, "owner_name", 1))
        if owner in {current_user, expected_user}:
            issues.append(PreflightIssue(
                "runtime_owns_schema", "identity",
                f"runtime role must not own schema {SCHEMA!r} (owner={owner})",
            ))
        if not bool(_row_value(schema, "has_usage", 2)):
            issues.append(PreflightIssue("schema_usage_missing", "identity", f"runtime lacks USAGE on schema {SCHEMA}"))
        if bool(_row_value(schema, "can_create", 3)):
            issues.append(PreflightIssue("schema_create_forbidden", "identity", f"runtime must not have CREATE on schema {SCHEMA}"))
    for table in _execute_readonly(conn, SQL_TABLES):
        owner = str(_row_value(table, "owner_name", 1))
        if owner in {current_user, expected_user}:
            issues.append(PreflightIssue(
                "runtime_owns_table", "identity",
                f"runtime role must not own table {SCHEMA}.{_row_value(table, 'table_name', 0)}",
            ))
    return issues


def _normalize_columns(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        return tuple(part.strip().strip('"') for part in value.split(",") if part.strip())
    return tuple(str(item).strip().strip('"') for item in value)


def check_schema_readiness(conn: Any) -> list[PreflightIssue]:
    """Verify tables, columns, unique constraints/indexes, triggers and DML grants."""
    issues: list[PreflightIssue] = []
    tables = {
        str(_row_value(row, "table_name", 0)): str(_row_value(row, "owner_name", 1))
        for row in _execute_readonly(conn, SQL_TABLES)
    }
    columns: dict[str, set[str]] = {}
    column_types: dict[tuple[str, str], str] = {}
    for row in _execute_readonly(conn, SQL_COLUMNS):
        table_name = str(_row_value(row, "table_name", 0))
        col_name = str(_row_value(row, "column_name", 1))
        columns.setdefault(table_name, set()).add(col_name)
        column_types[(table_name, col_name)] = str(_row_value(row, "data_type", 2))
    unique_keys: dict[str, set[tuple[str, ...]]] = {}
    indexes: dict[str, set[tuple[str, ...]]] = {}
    for row in _execute_readonly(conn, SQL_INDEXES):
        table = str(_row_value(row, "table_name", 0))
        cols = _normalize_columns(_row_value(row, "columns", 4))
        indexes.setdefault(table, set()).add(cols)
        if bool(_row_value(row, "is_unique", 2)):
            unique_keys.setdefault(table, set()).add(cols)
    privileges = {
        str(_row_value(row, "table_name", 0)): {
            priv: bool(_row_value(row, col, idx + 1))
            for idx, (priv, col) in enumerate(_PRIVILEGE_COLUMNS.items())
        }
        for row in _execute_readonly(conn, SQL_TABLE_PRIVILEGES)
    }
    triggers = {
        (str(_row_value(row, "table_name", 0)), str(_row_value(row, "trigger_name", 1))): row
        for row in _execute_readonly(conn, SQL_TRIGGERS)
    }

    for table, required_cols, required_unique, required_indexes, required_privs in _TABLE_SPECS:
        if table not in tables:
            hint = (
                " (atomic authority schema not yet provisioned in Cloud SQL; requires DBA/CDO migration)"
                if table.startswith("atomic_") else ""
            )
            issues.append(PreflightIssue("missing_table", "schema", f"missing table {SCHEMA}.{table}{hint}"))
            continue
        missing_cols = sorted(set(required_cols) - columns.get(table, set()))
        if missing_cols:
            issues.append(PreflightIssue(
                "missing_column", "schema",
                f"{SCHEMA}.{table} missing columns: {', '.join(missing_cols)}",
            ))
        for key in required_unique:
            if key not in unique_keys.get(table, set()):
                issues.append(PreflightIssue(
                    "missing_unique_constraint", "schema",
                    f"{SCHEMA}.{table} missing unique constraint/index on ({', '.join(key)})",
                ))
        for idx_cols in required_indexes:
            if idx_cols not in indexes.get(table, set()):
                issues.append(PreflightIssue(
                    "missing_index", "schema",
                    f"{SCHEMA}.{table} missing index on ({', '.join(idx_cols)})",
                ))
        granted = privileges.get(table, {})
        missing_privs = [priv for priv in required_privs if not granted.get(priv, False)]
        if missing_privs:
            issues.append(PreflightIssue(
                "insufficient_table_privilege", "privileges",
                f"runtime role lacks {', '.join(missing_privs)} on {SCHEMA}.{table}",
            ))
        excess_privs = [
            priv for priv in _PRIVILEGE_COLUMNS
            if priv not in required_privs and granted.get(priv, False)
        ]
        if excess_privs:
            issues.append(PreflightIssue(
                "excessive_table_privilege", "privileges",
                f"runtime role has over-broad {', '.join(excess_privs)} on {SCHEMA}.{table} "
                f"(contract allows only {', '.join(required_privs)})",
            ))

    payload_type = column_types.get(("atomic_batches", "payload_json"))
    if "atomic_batches" in tables and payload_type is not None and payload_type not in _EXPECTED_PAYLOAD_TYPES:
        issues.append(PreflightIssue(
            "invalid_column_type", "schema",
            f"{SCHEMA}.atomic_batches.payload_json must be text or jsonb, got {payload_type!r}",
        ))

    public_grants: dict[str, set[str]] = {}
    for row in _execute_readonly(conn, SQL_PUBLIC_TABLE_PRIVILEGES):
        public_grants.setdefault(str(_row_value(row, "table_name", 0)), set()).add(
            str(_row_value(row, "privilege_type", 1))
        )
    for table, privs in sorted(public_grants.items()):
        issues.append(PreflightIssue(
            "public_table_privilege", "privileges",
            f"PUBLIC holds {', '.join(sorted(privs))} on {SCHEMA}.{table}; revoke all PUBLIC grants",
        ))

    for row in _execute_readonly(conn, SQL_SEQUENCE_PRIVILEGES):
        table = str(_row_value(row, "table_name", 0))
        seq = str(_row_value(row, "sequence_name", 1))
        if not bool(_row_value(row, "has_usage", 2)):
            issues.append(PreflightIssue(
                "missing_sequence_usage", "privileges",
                f"runtime role lacks USAGE on identity sequence {SCHEMA}.{seq} (table {table})",
            ))
        if bool(_row_value(row, "has_update", 3)) or bool(_row_value(row, "public_usage", 4)):
            issues.append(PreflightIssue(
                "excessive_sequence_privilege", "privileges",
                f"identity sequence {SCHEMA}.{seq} must not grant UPDATE/setval to runtime or USAGE to PUBLIC",
            ))

    for table, trigger_name, event, function_name in REQUIRED_APPEND_ONLY_TRIGGERS:
        trigger = triggers.get((table, trigger_name))
        if trigger is None:
            issues.append(PreflightIssue(
                "missing_append_only_trigger", "triggers",
                f"missing append-only trigger {trigger_name} on {SCHEMA}.{table}",
            ))
            continue
        enabled = str(_row_value(trigger, "enabled", 2))
        tgtype = int(_row_value(trigger, "trigger_type", 3))
        bound_function = str(_row_value(trigger, "function_name", 4))
        bound_schema = str(_row_value(trigger, "function_schema", 5))
        event_bit = _TRIGGER_EVENT_BITS[event]
        # Must be enabled, FOR EACH ROW (0x01) BEFORE (0x02), exactly one DML
        # event matching the contract (0x04/0x08/0x10, no TRUNCATE 0x20), and
        # bound to trustforge.reject_*_mutation (never a public same-name no-op).
        if (
            enabled not in {"O", "A"}
            or (tgtype & 0x03) != 0x03
            or (tgtype & 0x3C) != event_bit
            or bound_function != function_name
            or bound_schema != SCHEMA
        ):
            issues.append(PreflightIssue(
                "invalid_append_only_trigger", "triggers",
                f"trigger {trigger_name} on {SCHEMA}.{table} must be enabled BEFORE {event} "
                f"FOR EACH ROW executing {SCHEMA}.{function_name}",
            ))
    return issues


def run_preflight(
    *,
    env: Mapping[str, str] | None = None,
    conn: Any | None = None,
    connect_factory: Callable[[], Any] | None = None,
    expected_user: str = EXPECTED_RUNTIME_USER,
) -> dict[str, Any]:
    """Run all readiness checks and return a sanitized JSON-serializable report.

    ``infrastructure_ready`` only means the runtime may start against Cloud SQL;
    it never authorizes enabling ``TRUSTFORGE_ATOMIC_BATCH_EXCLUSIVE``.
    """
    active_env = os.environ if env is None else env
    issues = check_backend_environment(active_env)
    feature_enabled = active_env.get("TRUSTFORGE_ATOMIC_BATCH_EXCLUSIVE", "").strip() == "1"
    owns_connection = False
    if conn is None and not any(i.check in {"environment", "connection"} for i in issues):
        if connect_factory is None:
            issues.extend(check_connection_contract(active_env))
            connect_factory = lambda: connect_readonly_from_env(active_env)  # noqa: E731
        if not issues:
            try:
                conn = connect_factory()
                owns_connection = True
            except Exception as exc:  # noqa: BLE001 - sanitized fail-closed boundary
                issues.append(PreflightIssue(
                    "connection_failed", "connection",
                    f"Cloud SQL connection failed ({type(exc).__name__})",
                ))
    if conn is not None and not any(i.check in {"environment", "connection"} for i in issues):
        in_txn = False
        try:
            begin_readonly_snapshot(conn)
            in_txn = True
            issues.extend(check_database_identity(conn, expected_user=expected_user))
            issues.extend(check_schema_readiness(conn))
        except Exception as exc:  # noqa: BLE001 - fail-closed without leaking DSN/secrets
            issues.append(PreflightIssue(
                "preflight_query_failed", "schema",
                f"read-only catalog inspection failed ({type(exc).__name__}: {exc})"
                if isinstance(exc, RuntimeError) and str(exc).startswith(
                    ("read-only snapshot", "connection is already", "expected READ ONLY", "cannot verify")
                )
                else f"read-only catalog inspection failed ({type(exc).__name__})",
            ))
        finally:
            if in_txn:
                try:
                    _execute_readonly(conn, "ROLLBACK")
                except Exception:  # noqa: BLE001
                    pass
    if owns_connection and conn is not None:
        close = getattr(conn, "close", None)
        if callable(close):
            close()

    deduped = list({(i.code, i.check, i.message): i for i in issues}.values())
    ready = not deduped
    return {
        "gate": "atomic-batch-pg-readiness",
        "status": "ok" if ready else "error",
        "infrastructure_ready": ready,
        "feature_enabled": feature_enabled,
        "exclusive_flag": "TRUSTFORGE_ATOMIC_BATCH_EXCLUSIVE",
        "cutover_authorized": False,
        "authorization_note": (
            "Preflight pass only proves Cloud SQL infrastructure readiness; it does NOT "
            "authorize EXCLUSIVE cutover. Manual canary, consistency gate, and explicit "
            "CEO/CPO/CISO approval are still required."
        ),
        "checks": {
            "backends": list(REQUIRED_POSTGRES_BACKENDS),
            "database": EXPECTED_DATABASE,
            "expected_runtime_user": expected_user,
            "tables_verified": len(_TABLE_SPECS),
            "append_only_triggers_verified": len(REQUIRED_APPEND_ONLY_TRIGGERS),
            "atomic_batches_payload_json_accepted_types": sorted(_EXPECTED_PAYLOAD_TYPES),
            "isolation": "REPEATABLE READ READ ONLY",
            "read_only": True,
        },
        "failure_count": len(deduped),
        "failures": [i.to_dict() for i in deduped],
    }


__all__ = [
    "EXPECTED_DATABASE",
    "EXPECTED_RUNTIME_USER",
    "PreflightIssue",
    "REQUIRED_POSTGRES_BACKENDS",
    "begin_readonly_snapshot",
    "check_backend_environment",
    "check_connection_contract",
    "check_database_identity",
    "check_schema_readiness",
    "connect_readonly_from_env",
    "run_preflight",
]
