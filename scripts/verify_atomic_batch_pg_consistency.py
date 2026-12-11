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
from decimal import Decimal, InvalidOperation
import json
import os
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
    EXPECTED_RUNTIME_USER,
    check_database_identity,
    connect_readonly_from_env,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Dry-run (read-only) PostgreSQL atomic-batch vs projection consistency gate. "
            "Never modifies or deletes data."
        )
    )
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument(
        "--batch-id",
        action="append",
        default=None,
        help="restrict batch checks to this batch_id (repeatable); budget checks stay global",
    )
    scope.add_argument(
        "--snapshot-id",
        action="append",
        default=None,
        help="restrict batch checks to authority batches with this payload snapshot_id (repeatable)",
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
        "--daily-budget-usd",
        default=None,
        help="expected daily bootstrap cap for conservation check (defaults to TRUSTFORGE_MULTI_ANGLE_DAILY_BUDGET_USD)",
    )
    return parser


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
    raw_cap = args.daily_budget_usd or os.environ.get("TRUSTFORGE_MULTI_ANGLE_DAILY_BUDGET_USD", "").strip()
    daily_budget_usd: Decimal | None = None
    if raw_cap:
        try:
            daily_budget_usd = Decimal(raw_cap)
            if not daily_budget_usd.is_finite() or daily_budget_usd <= 0:
                raise InvalidOperation
        except InvalidOperation:
            print(json.dumps({
                "gate": "atomic-batch-pg-consistency",
                "status": "error",
                "error_type": "validation",
                "error": "--daily-budget-usd must be a positive finite decimal",
            }, ensure_ascii=False, sort_keys=True), file=sys.stderr)
            return 2

    owns_conn = False
    conn = None
    try:
        conn = connect_factory() if connect_factory is not None else connect_readonly_from_env()
        owns_conn = True
        identity_issues = check_database_identity(conn, expected_user=EXPECTED_RUNTIME_USER)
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
            daily_budget_usd=daily_budget_usd,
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
