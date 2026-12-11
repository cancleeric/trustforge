#!/usr/bin/env python3
"""Read-only GCP Cloud SQL atomic-batch readiness preflight (#1171).

Usage:
    python3 scripts/check_atomic_batch_pg_readiness.py
    python3 scripts/check_atomic_batch_pg_readiness.py --expect-exclusive

Exit codes:
    0 - Cloud SQL infrastructure is ready (does NOT authorize EXCLUSIVE cutover)
    1 - fail-closed readiness finding (see JSON ``failures``)
    2 - CLI usage error
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from trustforge.atomic_batch_preflight import (  # noqa: E402
    EXPECTED_RUNTIME_USER,
    run_preflight,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Verify Cloud Run -> Cloud SQL PostgreSQL readiness for atomic batch "
            "(read-only; never enables cutover)."
        )
    )
    parser.add_argument(
        "--expected-user",
        default=EXPECTED_RUNTIME_USER,
        help=f"expected non-owner runtime role (default: {EXPECTED_RUNTIME_USER})",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--expect-exclusive",
        action="store_true",
        help="also fail unless TRUSTFORGE_ATOMIC_BATCH_EXCLUSIVE=1 is set",
    )
    mode.add_argument(
        "--expect-no-exclusive",
        action="store_true",
        help="also fail if TRUSTFORGE_ATOMIC_BATCH_EXCLUSIVE=1 is set",
    )
    return parser


def main(argv: list[str] | None = None, *, connect_factory=None, env=None) -> int:
    args = _parser().parse_args(argv)
    active_env = os.environ if env is None else env
    report: dict[str, Any] = run_preflight(
        env=active_env,
        connect_factory=connect_factory,
        expected_user=args.expected_user,
    )
    flag_ok = True
    if args.expect_exclusive and not report["feature_enabled"]:
        flag_ok = False
        report["failures"].append({
            "code": "exclusive_flag_expected",
            "check": "feature_flag",
            "message": "TRUSTFORGE_ATOMIC_BATCH_EXCLUSIVE=1 was expected but is not set",
        })
    elif args.expect_no_exclusive and report["feature_enabled"]:
        flag_ok = False
        report["failures"].append({
            "code": "exclusive_flag_unexpected",
            "check": "feature_flag",
            "message": "TRUSTFORGE_ATOMIC_BATCH_EXCLUSIVE must remain unset/0 before authorized cutover",
        })
    if not flag_ok:
        report["status"] = "error"
        report["failure_count"] = len(report["failures"])
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0 if report["infrastructure_ready"] and flag_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
