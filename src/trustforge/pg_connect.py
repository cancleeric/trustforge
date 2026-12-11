"""Shared PostgreSQL connection builder（密碼才進 secret 契約）。

Only the password is a secret (mounted file); host/port are non-secret
deployment configuration via env. dbname/user are fixed by the deployment's
runtime identity contract. Used by the full-app postgres storage backends
(cache / ledger / snapshot) and mirrors manual_postgres.py's connection rules.
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Callable


def _read_password(password_file: str) -> str:
    password = Path(password_file).read_text(encoding="utf-8").strip()
    if not password or len(password) > 8192 or "\n" in password or "\r" in password:
        raise ValueError("invalid database password file")
    return password


def connection_params_from_env(
    *,
    dbname: str = "trustforge_db",
    user: str = "trustforge_app",
    env: Mapping[str, str] | None = None,
) -> dict:
    """Build psycopg connect kwargs from the deployment env contract.

    ``env`` defaults to ``os.environ`` (backward compatible); callers passing an
    explicit mapping never fall back to ambient process variables. Raises
    RuntimeError if the required configuration is absent or invalid.
    """
    source = os.environ if env is None else env
    password_file = source.get("TRUSTFORGE_DATABASE_PASSWORD_FILE", "")
    host = source.get("TRUSTFORGE_DATABASE_HOST", "")
    port = source.get("TRUSTFORGE_DATABASE_PORT", "5432")
    if not password_file or not host:
        raise RuntimeError("PostgreSQL configuration is required")
    try:
        password = _read_password(password_file)
        if not host.strip() or any(c in host for c in "\r\n\x00"):
            raise ValueError()
        if not port.isdigit() or not 1 <= int(port) <= 65535:
            raise ValueError()
    except Exception:
        raise RuntimeError("PostgreSQL configuration is unavailable or invalid") from None
    return {
        "dbname": dbname, "user": user, "password": password,
        "host": host, "port": int(port),
        "connect_timeout": 5,
        "options": "-c statement_timeout=15000 -c lock_timeout=5000",
    }


def connect_from_env(*, dbname: str = "trustforge_db", user: str = "trustforge_app"):
    """Open a new psycopg connection using the env contract (lazy psycopg import)."""
    import psycopg
    return psycopg.connect(**connection_params_from_env(dbname=dbname, user=user))


def make_connect(
    *,
    dbname: str = "trustforge_db",
    user: str = "trustforge_app",
    env: Mapping[str, str] | None = None,
) -> Callable:
    """Return a zero-arg connect callable (validates config eagerly, connects lazily)."""
    params = connection_params_from_env(dbname=dbname, user=user, env=env)

    def _connect():
        import psycopg
        return psycopg.connect(**params)

    return _connect
