#!/usr/bin/env python3
from __future__ import annotations
import argparse
import json
import os
import signal
import time
import logging
from trustforge.analysis_flow import AnalysisFlow
from trustforge.analysis_flow_ports import register_bedrock_allowed
from trustforge.hermes import autonomy_enabled
from trustforge.snapshot_writer import write_trust_snapshots
import trustforge.web as web

register_bedrock_allowed(lambda: web._bedrock_allowed())

def main() -> int:
    p = argparse.ArgumentParser(description="Hermes continuous pre-analysis flow")
    p.add_argument("--coin", action="append", default=[])
    p.add_argument("--workers-per-stage", type=int, default=1)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--daemon", action="store_true")
    mode.add_argument("--reconcile-once", action="store_true",
                      help="執行有上限的原子投影／終態／synthesis 恢復迴圈，排空佇列與到期重試後結束（供 Cloud Run Job 一次性恢復）")
    p.add_argument("--reconcile-timeout-seconds", type=float, default=120.0,
                   help="--reconcile-once 排空總時限秒數（預設 120，逾時回傳 exit 1）")
    p.add_argument("--backfill", action="store_true",
                   help="同時啟動歷史回填 worker（daemon 模式下獨立 thread）")
    p.add_argument("--backfill-batch-size", type=int, default=30,
                   help="回填每輪處理天數")
    p.add_argument("--backfill-interval", type=float, default=5.0,
                   help="回填批次間隔秒數")
    p.add_argument("--backfill-start-date", default=None,
                   help="回填起始日 YYYY-MM-DD")
    p.add_argument("--backfill-end-date", default=None,
                   help="回填結束日 YYYY-MM-DD")
    p.add_argument("--poll-seconds", type=float, default=15.0)
    p.add_argument("--schedule-seconds", type=float, default=1800.0,
                   help="minimum interval between low-priority scheduled refreshes")
    args = p.parse_args()
    if args.reconcile_once and args.backfill:
        p.error("--reconcile-once cannot be combined with --backfill")
    if args.reconcile_timeout_seconds <= 0:
        p.error("--reconcile-timeout-seconds must be positive")
    shared_flow_path = os.getenv("TRUSTFORGE_SHARED_ANALYSIS_DB_PATH", "").strip()
    flow = AnalysisFlow(
        shared_flow_path or None,
        workers_per_stage=args.workers_per_stage,
    )
    flow.start()
    formal_worker = None
    if (
        os.getenv("TRUSTFORGE_FORMAL_RUN_SQLITE_PATH", "").strip()
        or os.getenv("TRUSTFORGE_FORMAL_RUN_DYNAMODB_TABLE", "").strip()
    ):
        from trustforge.formal_run_runtime import formal_run_worker
        formal_worker = formal_run_worker(flow)

    if args.reconcile_once:
        # Bounded one-shot drain for Cloud Run Jobs (which run without --daemon
        # and therefore never enter the reconcile_runtime loop below). Unlike a
        # single join(), this waits for short-backoff analysis_retry_queue rows
        # and timers before stop() cancels timers.
        deadline = time.monotonic() + args.reconcile_timeout_seconds
        total_repaired: dict[str, int] = {}
        formal_processed = 0

        def _merge_repaired(counts: dict) -> None:
            for key, value in counts.items():
                total_repaired[key] = total_repaired.get(key, 0) + int(value)

        try:
            while time.monotonic() < deadline:
                _merge_repaired(flow.reconcile_runtime())
                flow.adopt_pending()
                flow.reap_stale_running()
                flow.adopt_due_retries()
                if formal_worker is not None:
                    formal_worker.reconcile_staged()
                    for _ in range(100):
                        if time.monotonic() >= deadline:
                            break
                        if formal_worker.run_once() == "idle":
                            break
                        formal_processed += 1
                if not flow.join(timeout=max(0.0, deadline - time.monotonic())):
                    break
                status = flow.drain_status()
                if (
                    status["pending_jobs"] == 0
                    and status["retry_queued"] == 0
                    and status["unfinished_tasks"] == 0
                ):
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                next_retry_at = status["next_retry_at"]
                if next_retry_at is not None:
                    sleep_for = min(0.5, max(0.05, float(next_retry_at) - time.time()), remaining)
                else:
                    sleep_for = min(0.25, remaining)
                time.sleep(sleep_for)

            # Final recovery pass so late terminal/settlement/synthesis writes land,
            # still bounded by the same overall deadline.
            if time.monotonic() < deadline:
                _merge_repaired(flow.reconcile_runtime())
                flow.adopt_due_retries()
                flow.join(timeout=max(0.0, deadline - time.monotonic()))
            final_status = flow.drain_status()
            unfinished = (
                int(final_status["pending_jobs"])
                + int(final_status["retry_queued"])
                + int(final_status["unfinished_tasks"])
            )
            if unfinished:
                print(json.dumps({
                    "gate": "analysis-flow-reconcile-once",
                    "status": "incomplete",
                    "pending_jobs": int(final_status["pending_jobs"]),
                    "retry_queued": int(final_status["retry_queued"]),
                    "unfinished_tasks": int(final_status["unfinished_tasks"]),
                    "formal_processed": formal_processed,
                    "repaired": total_repaired,
                }, sort_keys=True))
                return 1
            print(json.dumps({
                "gate": "analysis-flow-reconcile-once",
                "status": "ok",
                "formal_processed": formal_processed,
                "repaired": total_repaired,
            }, sort_keys=True))
            return 0
        finally:
            flow.stop()

    # ── 歷史回填 worker（獨立 daemon thread，不阻擋 analysis flow）────────
    backfill_worker = None
    if args.backfill:
        from trustforge.backfill import BackfillWorker
        backfill_worker = BackfillWorker(
            coins=args.coin or None,
            start_date=args.backfill_start_date,
            end_date=args.backfill_end_date,
            batch_size=args.backfill_batch_size,
            interval_sec=args.backfill_interval,
        )
        backfill_worker.start_daemon()

    if args.daemon:
        stopping = False
        last_prune = 0.0
        next_scheduled_refresh = 0.0
        def stop(*_args):
            nonlocal stopping; stopping = True
        for _sig_name in ("SIGTERM", "SIGINT"):
            _sig = getattr(signal, _sig_name, None)
            if _sig is not None:
                signal.signal(_sig, stop)
        while not stopping:
            try:
                flow.reconcile_runtime()
                flow.adopt_pending()
                flow.reap_stale_running()
                flow.adopt_due_retries()
                if formal_worker is not None:
                    formal_worker.reconcile_staged()
                    # Bound each daemon iteration so a large formal backlog
                    # cannot starve recovery, pruning, or scheduled refreshes.
                    for _ in range(100):
                        if formal_worker.run_once() == "idle":
                            break
                # The switch controls only low-priority scheduled snapshots.
                # Workers stay alive to serve durable manual jobs immediately.
                enabled, source = autonomy_enabled()
                now = time.monotonic()
                if enabled and now >= next_scheduled_refresh:
                    flow.refresh_once()
                    # Issue #328: 自動寫入 trust snapshot（history + latest）
                    try:
                        snapshot_results = write_trust_snapshots()
                        ok_count = sum(1 for v in snapshot_results.values() if v.startswith("ok"))
                        if ok_count:
                            logging.debug("Daemon snapshot write: %d/%d coins ok", ok_count, len(snapshot_results))
                    except Exception:
                        logging.exception("Daemon snapshot write failed; analysis flow unaffected")
                    next_scheduled_refresh = now + max(60.0, args.schedule_seconds)
                else:
                    if not enabled:
                        # Re-enabling starts one fresh scheduled cycle without
                        # delaying manual adoption or retaining stale timing.
                        next_scheduled_refresh = 0.0
                        logging.debug("Hermes scheduled refresh paused (%s); manual queue remains active", source)
                if time.time() - last_prune >= 86400:
                    flow.prune(); last_prune = time.time()
            except Exception:
                logging.exception("Hermes daemon iteration failed; retrying next interval")
            deadline = time.monotonic() + max(0.5, args.poll_seconds)
            while not stopping and time.monotonic() < deadline: time.sleep(.25)
        flow.join(); flow.stop()
        if backfill_worker:
            backfill_worker.close()
    else:
        enabled, source = autonomy_enabled()
        if not enabled:
            print(f"[run_analysis_flow] scheduled analysis disabled ({source}); no batch refresh started")
            if backfill_worker:
                backfill_worker.close()
            flow.stop()
            return 0
        for coin in args.coin or ["BTC", "ETH", "SOL", "BNB", "XRP"]:
            flow.enqueue_matrix(flow.create_snapshot(coin))
        flow.join(); flow.stop()
        if backfill_worker:
            backfill_worker.close()
    return 0

if __name__ == "__main__": raise SystemExit(main())
