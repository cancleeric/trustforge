#!/usr/bin/env python3
"""One-shot T+1/T+7/T+14 delayed outcome closer for GCP Cloud Run Jobs (#1115).

Default is fail-closed: both TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED and
TRUSTFORGE_DELAYED_OUTCOMES_ENABLED must be truthy.  Disabled runs print a
sanitized JSON summary and exit 0 without opening DB connections or network
calls.  Missing production market-data authority or DB configuration exits 2
with a typed status; per-item failures after bounded retries exit 1.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import logging
import os
import random
import sys
import time
from typing import Any, Callable, Mapping, Sequence

from trustforge.delayed_outcome_runner import (
    DEFAULT_BATCH_DEADLINE_SECONDS,
    DEFAULT_LIMIT,
    DELAYED_OUTCOMES_FLAG,
    EXIT_ITEM_FAILURE,
    EXIT_OK,
    EXIT_PRECONDITION_FAILED,
    LIMIT_ENV,
    MAX_LIMIT,
    TENANT_ENV,
    VARIANT_ENV,
    DelayedOutcomeRunner,
    DelayedOutcomeRunnerError,
    OutcomeStateStorePort,
    PostgresDelayedOutcomeStore,
    RetryPolicy,
    RunnerConfig,
    flag_enabled,
    resolve_market_data_authority,
    validate_production_authority,
)
from trustforge.learning_event_contract import LearningEventError
from trustforge.three_track_wiring import FLAG_NAME as THREE_TRACK_FLAG_NAME

logger = logging.getLogger("trustforge.delayed_outcomes.cli")

_PRECONDITION_STATUSES = frozenset(
    {"authority_unconfigured", "store_unconfigured", "invalid_configuration"}
)


class _JsonArgumentParser(argparse.ArgumentParser):
    dry_run_hint = False

    def error(self, message: str) -> None:
        del message  # never echo caller-supplied argument text into logs/stdout
        _emit_summary(
            _precondition_summary(
                "invalid_configuration",
                dry_run=self.dry_run_hint,
                reason="invalid_arguments",
            )
        )
        raise SystemExit(EXIT_PRECONDITION_FAILED)


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = _JsonArgumentParser(
        description="One-shot T+1/T+7/T+14 delayed outcome closer (Cloud Run Job)"
    )
    parser.dry_run_hint = (
        "--dry-run" in tuple(argv) if argv is not None else "--dry-run" in sys.argv[1:]
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="list due T+1/T+7/T+14 predictions and planned closures without writing",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help=f"maximum predictions to scan (1..{MAX_LIMIT}; default env {LIMIT_ENV} or {DEFAULT_LIMIT})",
    )
    parser.add_argument(
        "--horizon",
        action="append",
        choices=("T+1", "T+7", "T+14"),
        default=None,
        help="restrict to one or more horizons (default: all three)",
    )
    parser.add_argument(
        "--variant",
        choices=("as_first_known", "latest_official"),
        default=None,
        help=f"market-data variant (default env {VARIANT_ENV} or as_first_known)",
    )
    parser.add_argument(
        "--tenant-id",
        default=None,
        help=f"trusted tenant id (default env {TENANT_ENV} or trustforge)",
    )
    parser.add_argument(
        "--as-of",
        default=None,
        help="RFC 3339 UTC evaluation timestamp (default: current UTC time)",
    )
    return parser.parse_args(argv)


def _emit_summary(summary: Mapping[str, Any]) -> None:
    print(json.dumps(dict(summary), sort_keys=True, separators=(",", ":"), ensure_ascii=False))


def _precondition_summary(
    status: str,
    *,
    dry_run: bool,
    reason: str,
) -> dict[str, Any]:
    return {
        "status": status,
        "dry_run": dry_run,
        "reason": reason,
        "created": 0,
        "superseded": 0,
        "closed": 0,
        "would_create": 0,
        "would_supersede": 0,
        "would_close": 0,
        "failed": 0,
        "errors": [],
    }


def _resolve_limit(raw: str | None, env: Mapping[str, str]) -> int:
    if raw is not None:
        value = raw
    else:
        value = int(env.get(LIMIT_ENV, str(DEFAULT_LIMIT)))
    if not 1 <= value <= MAX_LIMIT:
        raise ValueError("limit out of bounds")
    return value


def _resolve_as_of(raw: str | None, clock: Callable[[], datetime]) -> datetime:
    if raw is None:
        now = clock()
        if now.tzinfo is None:
            raise ValueError("clock must be timezone-aware")
        return now.astimezone(timezone.utc)
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("--as-of must include timezone")
    return parsed.astimezone(timezone.utc)


def _default_connect_factory(env: Mapping[str, str] | None = None) -> Callable[[], Any]:
    from trustforge.pg_connect import make_connect

    return make_connect(env=env)


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    authority: Any = None,
    store: OutcomeStateStorePort | None = None,
    connect_factory: Callable[[], Callable[[], Any]] | None = None,
    clock: Callable[[], datetime] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    rng: random.Random | None = None,
) -> int:
    args = _parse_args(argv)
    env = os.environ if environ is None else environ
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")

    three_track_on = flag_enabled(env.get(THREE_TRACK_FLAG_NAME))
    delayed_on = flag_enabled(env.get(DELAYED_OUTCOMES_FLAG))
    if not (three_track_on and delayed_on):
        reason = (
            "three_track_learning_disabled" if not three_track_on else "delayed_outcomes_disabled"
        )
        summary = _precondition_summary("disabled", dry_run=args.dry_run, reason=reason)
        logger.info("delayed_outcomes status=disabled reason=%s dry_run=%s", reason, args.dry_run)
        _emit_summary(summary)
        return EXIT_OK

    try:
        limit = _resolve_limit(args.limit, env)
        as_of = _resolve_as_of(args.as_of, clock or (lambda: datetime.now(timezone.utc)))
        config = RunnerConfig(
            tenant_id=(args.tenant_id or env.get(TENANT_ENV) or "trustforge").strip(),
            market_data_variant=(args.variant or env.get(VARIANT_ENV) or "as_first_known").strip(),
            default_limit=limit,
        )
        retry_policy = RetryPolicy(
            max_attempts=int(env.get("TRUSTFORGE_DELAYED_OUTCOMES_MAX_ATTEMPTS", "3")),
            total_budget_seconds=float(env.get("TRUSTFORGE_DELAYED_OUTCOMES_RETRY_BUDGET_SEC", "45")),
        )
        deadline_seconds = float(
            env.get("TRUSTFORGE_DELAYED_OUTCOMES_DEADLINE_SEC", str(DEFAULT_BATCH_DEADLINE_SECONDS))
        )
    except (ValueError, TypeError):
        summary = _precondition_summary(
            "invalid_configuration", dry_run=args.dry_run, reason="invalid_cli_or_env_configuration"
        )
        logger.warning("delayed_outcomes status=invalid_configuration")
        _emit_summary(summary)
        return EXIT_PRECONDITION_FAILED

    if authority is None:
        authority = resolve_market_data_authority(env)
    if authority is None:
        summary = _precondition_summary(
            "authority_unconfigured",
            dry_run=args.dry_run,
            reason="production_market_data_authority_required",
        )
        logger.warning("delayed_outcomes status=authority_unconfigured")
        _emit_summary(summary)
        return EXIT_PRECONDITION_FAILED
    try:
        validate_production_authority(authority)
    except DelayedOutcomeRunnerError:
        summary = _precondition_summary(
            "authority_unconfigured",
            dry_run=args.dry_run,
            reason="non_production_market_data_authority_rejected",
        )
        logger.warning("delayed_outcomes status=authority_unconfigured reason=fixture_rejected")
        _emit_summary(summary)
        return EXIT_PRECONDITION_FAILED

    if store is None:
        try:
            factory = (
                connect_factory
                if connect_factory is not None
                else lambda: _default_connect_factory(env)
            )
            connect = factory()
            store = PostgresDelayedOutcomeStore(connect)
        except Exception:
            summary = _precondition_summary(
                "store_unconfigured",
                dry_run=args.dry_run,
                reason="postgresql_configuration_required",
            )
            logger.warning("delayed_outcomes status=store_unconfigured")
            _emit_summary(summary)
            return EXIT_PRECONDITION_FAILED

    runner = DelayedOutcomeRunner(
        store=store,
        authority=authority,
        config=config,
        retry_policy=retry_policy,
        sleep=sleep,
        monotonic=monotonic,
        rng=rng,
    )
    try:
        summary = runner.run(
            as_of=as_of,
            limit=limit,
            dry_run=args.dry_run,
            horizons=tuple(args.horizon) if args.horizon else None,
            deadline_seconds=deadline_seconds,
        )
    except DelayedOutcomeRunnerError as exc:
        status = exc.code if exc.code in _PRECONDITION_STATUSES else "batch_failed"
        exit_code = EXIT_PRECONDITION_FAILED if status in _PRECONDITION_STATUSES else EXIT_ITEM_FAILURE
        summary = _precondition_summary(status, dry_run=args.dry_run, reason=exc.code)
        summary["failed"] = 1
        logger.error("delayed_outcomes status=%s error_code=%s", status, exc.code)
        _emit_summary(summary)
        return exit_code
    except LearningEventError:
        summary = _precondition_summary(
            "batch_failed", dry_run=args.dry_run, reason="contract_validation_failed"
        )
        summary["failed"] = 1
        logger.error("delayed_outcomes status=batch_failed error_code=contract_validation_failed")
        _emit_summary(summary)
        return EXIT_ITEM_FAILURE
    except Exception as exc:
        summary = _precondition_summary(
            "batch_failed", dry_run=args.dry_run, reason="unexpected_runner_error"
        )
        summary["failed"] = 1
        logger.error(
            "delayed_outcomes status=batch_failed error_code=unexpected_runner_error exception_type=%s",
            type(exc).__name__,
        )
        _emit_summary(summary)
        return EXIT_ITEM_FAILURE

    _emit_summary(summary)
    if summary.get("status") == "store_unconfigured" or summary.get("batch_error") == "store_unconfigured":
        return EXIT_PRECONDITION_FAILED
    return EXIT_OK if summary.get("status") == "completed" else EXIT_ITEM_FAILURE


if __name__ == "__main__":
    sys.exit(main())
