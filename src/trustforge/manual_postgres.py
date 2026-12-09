"""DML-only manual-run repository. Provisioning is deliberately out-of-process.

No runtime schema creation, file-store fallback, AWS or legacy-store imports.
"""
from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
from uuid import UUID

MAX_STORED_RUNS = 1000
MAX_RUNS_PER_MINUTE = 30
MAX_RECORD_BYTES = 256 * 1024


class StorageLimitError(RuntimeError):
    pass


class PostgresRunRepository:
    def __init__(self, connect):
        self._connect = connect

    @classmethod
    def from_env(cls):
        # Only the password is a secret (mounted file). Connection parameters
        # (host/port) are non-secret deployment configuration supplied via env;
        # dbname/user are fixed by the runtime identity contract (_identity).
        password_file = os.environ.get("TRUSTFORGE_DATABASE_PASSWORD_FILE", "")
        host = os.environ.get("TRUSTFORGE_DATABASE_HOST", "")
        port = os.environ.get("TRUSTFORGE_DATABASE_PORT", "5432")
        if not password_file or not host:
            raise RuntimeError("PostgreSQL configuration is required")
        try:
            password = Path(password_file).read_text(encoding="utf-8").strip()
            if not password or len(password) > 8192 or "\n" in password or "\r" in password:
                raise ValueError()
            if not host.strip() or any(c in host for c in "\r\n\x00"):
                raise ValueError()
            if not port.isdigit() or not 1 <= int(port) <= 65535:
                raise ValueError()
            import psycopg
            # Connections are per request and always closed/committed by context.
            def connect():
                return psycopg.connect(
                    dbname="trustforge_db", user="trustforge_app", password=password,
                    host=host, port=int(port),
                    connect_timeout=5, options="-c statement_timeout=5000 -c lock_timeout=3000")
            return cls(connect)
        except Exception:
            raise RuntimeError("PostgreSQL configuration is unavailable or invalid") from None

    @staticmethod
    def _identity(connection):
        row = connection.execute(
            "SELECT current_database(), current_user, r.rolsuper, r.rolcreatedb, r.rolcreaterole, r.rolbypassrls, "
            "has_database_privilege(current_user, current_database(), 'CREATE'), "
            "has_schema_privilege(current_user, 'trustforge', 'CREATE'), "
            "pg_has_role(current_user, d.datdba, 'MEMBER'), "
            "pg_has_role(current_user, n.nspowner, 'MEMBER'), "
            "pg_has_role(current_user, c.relowner, 'MEMBER'), "
            "EXISTS (SELECT 1 FROM pg_catalog.pg_namespace all_n "
            "WHERE all_n.nspname NOT LIKE 'pg_temp_%' "
            "AND has_schema_privilege(current_user, all_n.oid, 'CREATE')), "
            "has_database_privilege(current_user, current_database(), 'TEMP') "
            "FROM pg_catalog.pg_roles r CROSS JOIN pg_catalog.pg_database d "
            "CROSS JOIN pg_catalog.pg_namespace n CROSS JOIN pg_catalog.pg_class c "
            "WHERE r.rolname = current_user AND d.datname = current_database() "
            "AND n.nspname = 'trustforge' AND c.relnamespace = n.oid AND c.relname = 'manual_runs'"
        ).fetchone()
        if not row or len(row) != 13 or row[0:2] != ("trustforge_db", "trustforge_app") or any(row[2:]):
            raise RuntimeError("PostgreSQL runtime identity is not permitted")

    def check_ready(self):
        with self._connect() as connection:
            self._identity(connection)
            readiness = connection.execute(
                "SELECT pg_typeof((SELECT run_id FROM trustforge.manual_runs LIMIT 0)) = 'uuid'::regtype, "
                "pg_typeof((SELECT record FROM trustforge.manual_runs LIMIT 0)) = 'jsonb'::regtype, "
                "has_column_privilege(current_user, 'trustforge.manual_runs', 'run_id', 'INSERT') "
                "AND has_column_privilege(current_user, 'trustforge.manual_runs', 'record', 'INSERT')"
            ).fetchone()
            if readiness != (True, True, True):
                raise RuntimeError("PostgreSQL manual-run schema or write access is not ready")
        return True

    def save_run(self, record):
        from psycopg.types.json import Jsonb
        # Validate the identifier before sending it to the fixed parameterized query.
        run_id = str(UUID(record["run_id"]))
        stored = deepcopy(record)
        stored["persisted"] = True
        if len(json.dumps(stored, ensure_ascii=False, allow_nan=False).encode("utf-8")) > MAX_RECORD_BYTES:
            raise StorageLimitError("record size limit reached")
        with self._connect() as connection:
            self._identity(connection)
            # Transaction-scoped, database-local lock serializes admission across
            # all Cloud Run instances; no process-local quota or new schema.
            connection.execute("SELECT pg_advisory_xact_lock(1475001)")
            counts = connection.execute(
                "SELECT count(*), count(*) FILTER (WHERE (record->>'created_at')::timestamptz "
                "> CURRENT_TIMESTAMP - INTERVAL '1 minute') "
                "FROM (SELECT record FROM trustforge.manual_runs LIMIT %s) bounded_runs",
                (MAX_STORED_RUNS,),
            ).fetchone()
            if counts[0] >= MAX_STORED_RUNS or counts[1] >= MAX_RUNS_PER_MINUTE:
                raise StorageLimitError("manual storage admission limit reached")
            connection.execute(
                "INSERT INTO trustforge.manual_runs (run_id, record) VALUES (%s, %s)",
                (run_id, Jsonb(stored)),
            )
        # Exiting the connection context commits. No success receipt before commit.
        return stored

    def get_run(self, run_id):
        run_id = str(UUID(run_id))
        with self._connect() as connection:
            self._identity(connection)
            row = connection.execute(
                "SELECT record FROM trustforge.manual_runs WHERE run_id = %s", (run_id,),
            ).fetchone()
        return row[0] if row else None
