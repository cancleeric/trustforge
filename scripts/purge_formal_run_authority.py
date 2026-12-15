#!/usr/bin/env python3
"""One-shot retention/GC job for the formal-run PostgreSQL authority.

Run with a dedicated purge DB login (member of trustforge_purge_role), never
the API's trustforge_app login.  The database connection is required; this job
never uses AWS and never runs DDL.
"""
from __future__ import annotations

import json
import os
import sys

from trustforge.formal_run_postgres import FormalPgPool
from trustforge.pg_connect import connection_params_from_env


def _purge_connect_params() -> dict:
    password_file = os.getenv("TRUSTFORGE_PURGE_DATABASE_PASSWORD_FILE", "").strip()
    host = os.getenv("TRUSTFORGE_PURGE_DATABASE_HOST", "").strip()
    port = os.getenv("TRUSTFORGE_PURGE_DATABASE_PORT", "5432").strip()
    if not password_file or not host:
        raise RuntimeError("purge PostgreSQL configuration is required")
    env = {
        "TRUSTFORGE_DATABASE_PASSWORD_FILE": password_file,
        "TRUSTFORGE_DATABASE_HOST": host,
        "TRUSTFORGE_DATABASE_PORT": port,
    }
    params = connection_params_from_env(
        dbname=os.getenv("TRUSTFORGE_PURGE_DATABASE_DBNAME", "trustforge_db"),
        user=os.getenv("TRUSTFORGE_PURGE_DATABASE_USER", "trustforge_purge"),
        env=env,
    )
    options = str(params.get("options", "")).strip()
    params["options"] = (options + " -c search_path=trustforge").strip()
    return params


def main() -> int:
    from trustforge.formal_run_purge_postgres import PostgresFormalPurgeStore

    import psycopg

    params = _purge_connect_params()

    def connect():
        return psycopg.connect(**params, autocommit=False)

    pool = FormalPgPool(connect=connect, max_size=1)
    try:
        counts = PostgresFormalPurgeStore(pool=pool).purge()
    finally:
        pool.close()
    print(json.dumps({"status": "ok", "counts": counts}, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - redacted failure, never echo a DSN
        print(json.dumps({"status": "failed", "error": type(exc).__name__}), file=sys.stderr)
        raise SystemExit(1)
