#!/usr/bin/env python3
"""Read-only GCP Cloud SQL atomic-batch dual-observe / canary consistency gate.

Usage:
    python3 scripts/verify_atomic_batch_pg_consistency.py
    python3 scripts/verify_atomic_batch_pg_consistency.py --batch-id ma-<hash>

Exit codes:
    0 - consistent (authority, budget, and projection agree)
    1 - inconsistency found (see sanitized JSON ``findings``)
    2 - configuration / connection / missing-schema error (fail-closed)
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from trustforge.atomic_batch_consistency import (  # noqa: E402
    DEFAULT_STALE_SECONDS,
    ConsistencySchemaError,
    verify_consistency,
)
from trustforge.atomic_batch_preflight import (  # noqa: E402
    EXPECTED_DATABASE,
    EXPECTED_RUNTIME_USER,
    check_database_identity,
)
from trustforge.pg_connect import connection_params_from_env  # noqa: E402

_READ_ONLY_OPTIONS = (
    "-c default_transaction_read_only=on "
    "-c statement_timeout=15000 -c lock_timeout=5000"
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Dry-run (read-only) PostgreSQL atomic-batch vs projection consistency gate. "
            "Never modifies or deletes data."
        )
    )
    parser.add_argument(
        "--batch-id",
        action="append",
        default=None,
        help="restrict batch checks to this batch_id (repeatable); budget checks stay global",
    )
    parser.add_argument(
        "--snapshot-id",
        action="append",
        default=None,
        help="restrict batch checks to batches projected under this snapshot_id (repeatable)",
    )
    parser.add_argument(
        "--stale-seconds",
        type=int,
        default=DEFAULT_STALE_SECONDS,
        help=f"age threshold for dangling reservations/unsettled batches (default: {DEFAULT_STALE_SECONDS})",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=100,
        help="maximum findings included in JSON output (default: 100)",
    )
    parser.add_argument(
        "--expected-user",
        default=EXPECTED_RUNTIME_USER,
        help=f"expected non-owner DB role (default: {EXPECTED_RUNTIME_USER})",
    )
    return parser


def _connect_readonly(expected_user: str):
    import psycopg

    params = connection_params_from_env(dbname=EXPECTED_DATABASE, user=expected_user)
    params["options"] = _READ_ONLY_OPTIONS
    return psycopg.connect(**params, autocommit=True)


def main(
    argv: list[str] | None = None,
    *,
    connect_factory=None,
) -> int:
    args = _parser().parse_args(argv)
    if args.stale_seconds < 1 or args.limit < 1:
        print(json.dumps({
            "gate": "atomic-batch-pg-consistency",
            "status": "error",
            "error_type": "validation",
            "error": "--stale-seconds and --limit must be >= 1",
        }, ensure_ascii=False, sort_keys=True), file=sys.stderr)
        return 2

    owns_conn = False
    conn = None
    try:
        conn = connect_factory() if connect_factory is not None else _connect_readonly(args.expected_user)
        owns_conn = True
        identity_issues = check_database_identity(conn, expected_user=args.expected_user)
        if identity_issues:
            report: dict[str, Any] = {
                "gate": "atomic-batch-pg-consistency",
                "status": "error",
                "error_type": "identity",
                "failures": [i.to_dict() for i in identity_issues],
            }
            print(json.dumps(report, ensure_ascii=False, sort_keys=True))
            return 2
        report = verify_consistency(
            conn,
            batch_ids=args.batch_id,
            snapshot_ids=args.snapshot_id,
            stale_seconds=args.stale_seconds,
            limit=args.limit,
        )
    except ConsistencySchemaError as exc:
        report = {
            "gate": "atomic-batch-pg-consistency",
            "status": "error",
            "error_type": "missing_schema",
            "error": str(exc),
        }
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
        return 2
    except Exception as exc:  # noqa: BLE001 - sanitized CLI boundary, no DSN/secret leak
        report = {
            "gate": "atomic-batch-pg-consistency",
            "status": "error",
            "error_type": type(exc).__name__,
            "error": "consistency check failed before completion (fail-closed)",
        }
        print(json.dumps(report, ensure_ascii=False, sort_keys=True), file=sys.stderr)
        return 2
    finally:
        if owns_conn and conn is not None:
            close = getattr(conn, "close", None)
            if callable(close):
                close()

    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
