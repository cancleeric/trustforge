#!/usr/bin/env python3
"""Run a scheduled Cloud Run Job command under a Postgres session advisory lock.

The wrapper prevents two executions of the same scheduled job from overlapping,
including retries after an ambiguous Scheduler trigger.  This is a session-level
lock (not the authority-store transaction lock), so it is held until the child
exits and is released automatically if the process crashes.
"""
from __future__ import annotations

import argparse
import subprocess
import sys

from trustforge.pg_connect import connection_params_from_env


def _lock_key(value: str) -> int:
    try:
        key = int(value, 0)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("lock key must be an integer") from exc
    if key <= 0 or key > 9_223_372_036_854_775_807:
        raise argparse.ArgumentTypeError("lock key is out of range")
    return key


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lock-key", type=_lock_key, required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        parser.error("a command is required after --")

    import psycopg

    try:
        conn = psycopg.connect(**connection_params_from_env(), autocommit=True)
    except Exception as exc:  # noqa: BLE001 - never echo a DSN
        print(
            f"scheduler_lock_unavailable type={type(exc).__name__}",
            file=sys.stderr,
        )
        return 1
    acquired = False
    try:
        row = conn.execute(
            "SELECT pg_try_advisory_lock(%s)", (args.lock_key,)
        ).fetchone()
        acquired = bool(row and row[0])
        if not acquired:
            print(
                f"scheduler_overlap_skipped lock_key={args.lock_key}",
                file=sys.stderr,
            )
            return 0
        completed = subprocess.run(command)
        return int(completed.returncode)
    except Exception as exc:  # noqa: BLE001 - redacted
        print(
            f"scheduler_lock_or_child_error type={type(exc).__name__}",
            file=sys.stderr,
        )
        return 1
    finally:
        if acquired:
            try:
                conn.execute(
                    "SELECT pg_advisory_unlock(%s)", (args.lock_key,)
                )
            except Exception:
                pass
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
