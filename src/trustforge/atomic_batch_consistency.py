"""Read-only PostgreSQL dual-observe / canary consistency gate (#1171 Gap 2).

Verifies atomic multi-angle authority rows (``atomic_*``) against the Cloud SQL
``analysis_flow`` projection (``analysis_*`` / ``formal_analysis_*``) inside one
``REPEATABLE READ READ ONLY`` snapshot, without ever mutating data. Reports only
allowlisted pseudonymous ``batch_id`` / ``job_id`` / ``mode`` / ``state`` and
difference codes—never caller/key hashes, owner tokens, questions, or
payload/receipt bodies.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
import time
from typing import Any

from .atomic_batch_preflight import begin_readonly_snapshot
from .multi_angle_batch_store import ANGLE_MODES, _job_id


DEFAULT_STALE_SECONDS = 600
TERMINAL_AUTHORITY_STATES = frozenset({"completed", "failed", "timeout"})
KNOWN_JOB_STATES = frozenset({"pending", "claimed", "queued", "running", *TERMINAL_AUTHORITY_STATES})
KNOWN_SYNTH_STATES = frozenset({"available", "claimed", "completed"})
KNOWN_FORMAL_STATES = frozenset({
    "pending_authority", "pending", "claiming", "collecting", "completed", "execution_uncertain",
})
SLOTS = ("claim_extraction", "evidence_narrative")
_SELECT_ONLY = re.compile(r"^\s*SELECT\b", re.IGNORECASE)
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_MISSING_TABLE = re.compile(r"(no such table|undefinedtable)", re.IGNORECASE)
_MISSING_COLUMN = re.compile(r"(no such column|undefinedcolumn)", re.IGNORECASE)

# Payload/question/ledger_receipt/caller-key-hash columns are never selected.
# ``atomic_batches.payload_json`` and ``owner_token`` are read solely for
# in-memory identity/conservation comparison and never written to the report.
_SQL_BATCHES = "SELECT batch_id, fingerprint, payload_json FROM trustforge.atomic_batches"
_SQL_REQUESTS = "SELECT batch_id, fingerprint, state FROM trustforge.atomic_requests"
_SQL_JOBS = "SELECT job_id, batch_id, mode, state FROM trustforge.atomic_jobs"
_SQL_ALLOCS = (
    "SELECT batch_id, mode, job_id, amount_usd, state, owner_token, "
    "claim_extraction_slot, evidence_narrative_slot "
    "FROM trustforge.atomic_allocations"
)
_SQL_CALLS = (
    "SELECT job_id, slot, batch_id, mode, actual_cost_usd, tokens_in, tokens_out "
    "FROM trustforge.atomic_call_costs"
)
_SQL_OUTCOMES = (
    "SELECT job_id, batch_id, mode, state, actual_cost_usd, tokens_in, tokens_out "
    "FROM trustforge.atomic_job_outcomes"
)
_SQL_SETTLEMENTS = (
    "SELECT batch_id, actual_cost_usd, released_usd, synthesis_claimed "
    "FROM trustforge.atomic_settlements"
)
_SQL_SYNTHESES = "SELECT batch_id, state, claimed_at, lease_epoch FROM trustforge.atomic_synthesis_claims"
_SQL_BUDGETS = "SELECT day, remaining_usd, reserved_total, config_version FROM trustforge.atomic_budget"
_SQL_UNSETTLED = (
    "SELECT b.batch_id, b.payload_json FROM trustforge.atomic_batches b "
    "LEFT JOIN trustforge.atomic_settlements s ON s.batch_id = b.batch_id "
    "WHERE s.batch_id IS NULL"
)
_SQL_SETTLED_COSTS = (
    "SELECT s.batch_id, s.actual_cost_usd, b.payload_json "
    "FROM trustforge.atomic_settlements s "
    "JOIN trustforge.atomic_batches b ON b.batch_id = s.batch_id"
)
_SQL_PROJECTION_JOBS = (
    "SELECT job_id, snapshot_id, coin, mode, state, atomic_batch_id, atomic_mode, updated_at "
    "FROM trustforge.analysis_jobs WHERE atomic_batch_id IS NOT NULL"
)
_SQL_PROJECTION_QUEUE = "SELECT batch_id, state, updated_at FROM trustforge.analysis_atomic_projection_queue"
_SQL_PROJECTION_OWNERS = "SELECT job_id, batch_id, mode, owner_token FROM trustforge.analysis_atomic_owners"
_SQL_TERMINAL_FAILURES = "SELECT job_id, terminal_state, finalized_at FROM trustforge.analysis_atomic_terminal_failures"
_SQL_MULTI_RUNS = "SELECT snapshot_id, coin, submitted_at FROM trustforge.analysis_multi_angle_runs"
_SQL_MULTI_REQUESTS = "SELECT request_id, state, updated_at, expires_at FROM trustforge.analysis_multi_angle_requests"
_SQL_FORMAL_QUEUE = (
    "SELECT operation_id, job_id, state, claim_expires_at, created_at, updated_at "
    "FROM trustforge.formal_analysis_projection_queue"
)
_SQL_FORMAL_RECEIPTS = (
    "SELECT job_id, actual_cost_micros, call_count, state, updated_at "
    "FROM trustforge.formal_analysis_accounting_receipts"
)
_SQL_FORMAL_CALLS = "SELECT job_id, actual_cost_micros, created_at FROM trustforge.formal_analysis_accounting_calls"
_SQL_RESULTS = "SELECT result_id, job_id, snapshot_id, coin, mode, published_at FROM trustforge.analysis_results"
_SQL_DEAD_LETTERS = "SELECT job_id, failed_at FROM trustforge.analysis_dead_letters"

# Unscoped runs still restrict child scans to atomic-batch projections so
# historical 5-coin scheduled matrices cannot grow the scan into a timeout.
_ATOMIC_PROJ_JOB_IDS = "(SELECT job_id FROM trustforge.analysis_jobs WHERE atomic_batch_id IS NOT NULL)"
_ATOMIC_PROJ_SNAPSHOT_IDS = "(SELECT snapshot_id FROM trustforge.analysis_jobs WHERE atomic_batch_id IS NOT NULL)"
_SQL_UNSCOPED_RESULTS = (
    f"{_SQL_RESULTS} WHERE job_id IN {_ATOMIC_PROJ_JOB_IDS} "
    f"OR (mode = 'multi_angle' AND snapshot_id IN {_ATOMIC_PROJ_SNAPSHOT_IDS})"
)
_SQL_UNSCOPED_DEAD_LETTERS = f"{_SQL_DEAD_LETTERS} WHERE job_id IN {_ATOMIC_PROJ_JOB_IDS}"
_SQL_UNSCOPED_TERMINAL_FAILURES = f"{_SQL_TERMINAL_FAILURES} WHERE job_id IN {_ATOMIC_PROJ_JOB_IDS}"
_SQL_UNSCOPED_MULTI_RUNS = f"{_SQL_MULTI_RUNS} WHERE snapshot_id IN {_ATOMIC_PROJ_SNAPSHOT_IDS}"
_SQL_PROCESSING_MULTI_REQUESTS = f"{_SQL_MULTI_REQUESTS} WHERE state = 'processing'"
_SQL_RECENT_FORMAL_QUEUE = f"{_SQL_FORMAL_QUEUE} WHERE state <> 'completed' OR updated_at >= %s"
_SQL_RECENT_FORMAL_RECEIPTS = f"{_SQL_FORMAL_RECEIPTS} WHERE state <> 'final' OR updated_at >= %s"
_SQL_RECENT_FORMAL_CALLS = (
    f"{_SQL_FORMAL_CALLS} WHERE job_id IN ("
    "SELECT job_id FROM trustforge.formal_analysis_accounting_receipts "
    "WHERE state <> 'final' OR updated_at >= %s)"
)


class ConsistencySchemaError(RuntimeError):
    """Required authority/projection table or column is absent (fail closed)."""


@dataclass(frozen=True)
class ConsistencyFinding:
    code: str
    batch_id: str | None = None
    job_id: str | None = None
    mode: str | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "detail": self.detail}
        if self.batch_id is not None:
            payload["batch_id"] = _safe_ref(self.batch_id)
        if self.job_id is not None:
            payload["job_id"] = _safe_ref(self.job_id)
        if self.mode is not None:
            payload["mode"] = _safe_mode(self.mode)
        return payload


def _safe_ref(value: Any) -> str:
    text = str(value)
    if _ID_RE.fullmatch(text):
        return text
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _safe_mode(value: Any) -> str:
    text = str(value)
    return text if text in ANGLE_MODES or text == "multi_angle" else "<unexpected>"


def _safe_state(value: Any, allowed: frozenset[str]) -> str:
    text = str(value)
    return text if text in allowed else "<unexpected>"


def _safe_slot(value: Any) -> str:
    text = str(value)
    return text if text in SLOTS else "<unexpected>"


def _op_ref(operation_id: Any) -> str:
    return "sha256:" + hashlib.sha256(str(operation_id).encode("utf-8")).hexdigest()[:12]


def _val(row: Any, key: str, index: int | None = None) -> Any:
    if isinstance(row, Mapping):
        return row[key]
    try:
        return row[key]
    except (KeyError, TypeError, IndexError):
        if index is None:
            raise
        return row[index]


def _decimal(value: Any) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("invalid decimal") from exc
    if not parsed.is_finite():
        raise ValueError("non-finite decimal")
    return parsed


def _select(conn: Any, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
    if not _SELECT_ONLY.match(sql):
        raise ValueError("consistency gate only permits SELECT statements")
    cursor = conn.cursor()
    try:
        cursor.execute(sql, tuple(params))
        raw_rows = list(cursor.fetchall())
        description = getattr(cursor, "description", None) or ()
        cols = [d.name if hasattr(d, "name") else d[0] for d in description]
        if cols:
            return [
                dict(row) if isinstance(row, Mapping) else dict(zip(cols, row, strict=True))
                for row in raw_rows
            ]
        return [dict(row) for row in raw_rows]
    except Exception as exc:  # noqa: BLE001 - classify schema drift via SQLSTATE first
        sqlstate = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
        diag = getattr(exc, "diag", None)
        if sqlstate == "42P01":
            table = getattr(diag, "table_name", None) or "unknown"
            raise ConsistencySchemaError(f"missing required table trustforge.{table}") from exc
        if sqlstate == "42703":
            column = getattr(diag, "column_name", None) or "unknown"
            raise ConsistencySchemaError(f"missing required column {column}") from exc
        message = str(exc)
        if _MISSING_TABLE.search(message):
            match = re.search(r"trustforge\.([a-z0-9_]+)", message)
            table = match.group(1) if match else "unknown"
            raise ConsistencySchemaError(f"missing required table trustforge.{table}") from exc
        if _MISSING_COLUMN.search(message):
            raise ConsistencySchemaError("missing required column (undefined column)") from exc
        raise
    finally:
        close = getattr(cursor, "close", None)
        if callable(close):
            close()


def _in_clause(column: str, values: Sequence[str], *, has_where: bool = False) -> tuple[str, tuple[Any, ...]]:
    keyword = "AND" if has_where else "WHERE"
    if not values:
        return f" {keyword} 1=0", ()
    placeholders = ", ".join(["%s"] * len(values))
    return f" {keyword} {column} IN ({placeholders})", tuple(values)


def _filtered(sql: str, column: str, values: Sequence[str] | None, *, has_where: bool = False) -> tuple[str, tuple[Any, ...]]:
    if values is None:
        return sql, ()
    clause, params = _in_clause(column, values, has_where=has_where)
    return sql + clause, params


def _group(rows: Sequence[Mapping[str, Any]], key: str) -> dict[str, list[Mapping[str, Any]]]:
    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[str(row[key])].append(row)
    return grouped


def _parse_batch_payload(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        payload = dict(raw)
    else:
        payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("batch payload must be an object")
    cost = _decimal(payload["batch_cost_usd"])
    created_at = int(payload["created_at"])
    day = str(payload["day"])
    snapshot_id = str(payload["snapshot_id"])
    coin = str(payload["coin"])
    return {
        "batch_cost_usd": cost,
        "created_at": created_at,
        "day": day,
        "snapshot_id": snapshot_id,
        "coin": coin,
    }


def verify_consistency(
    conn: Any,
    *,
    batch_ids: Sequence[str] | None = None,
    snapshot_ids: Sequence[str] | None = None,
    stale_seconds: int = DEFAULT_STALE_SECONDS,
    now: float | None = None,
    limit: int = 100,
    daily_budget_usd: Decimal | None = None,
) -> dict[str, Any]:
    """Run all consistency checks inside one ``REPEATABLE READ READ ONLY`` snapshot.

    ``batch_ids`` and ``snapshot_ids`` are mutually exclusive. Scoped runs skip
    unrelated global formal/legacy scans while keeping daily budget checks exact.
    """
    if stale_seconds < 1:
        raise ValueError("stale_seconds must be at least 1")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    if batch_ids and snapshot_ids:
        raise ValueError("batch_ids and snapshot_ids are mutually exclusive")
    if daily_budget_usd is not None:
        daily_budget_usd = _decimal(daily_budget_usd)
    current_time = time.time() if now is None else float(now)
    cutoff = current_time - stale_seconds
    findings: list[ConsistencyFinding] = []

    def add(code: str, detail: str, *, batch_id: str | None = None,
            job_id: str | None = None, mode: str | None = None) -> None:
        findings.append(ConsistencyFinding(code, batch_id, job_id, mode, detail))

    in_txn = False
    try:
        begin_readonly_snapshot(conn)
        in_txn = True

        effective_batch_ids: tuple[str, ...] | None = tuple(sorted(set(batch_ids))) if batch_ids else None
        if snapshot_ids:
            batches = _select(
                conn,
                *_filtered(
                    _SQL_BATCHES, "payload_json::jsonb ->> 'snapshot_id'", tuple(snapshot_ids)
                ),
            )
            found_snapshots = set()
            for row in batches:
                try:
                    found_snapshots.add(_parse_batch_payload(row["payload_json"])["snapshot_id"])
                except (ValueError, KeyError, TypeError, json.JSONDecodeError):
                    continue
            for missing_snap in sorted(set(snapshot_ids) - found_snapshots):
                add("snapshot_not_found", f"snapshot_id={_safe_ref(missing_snap)} has no authority batch")
            effective_batch_ids = tuple(sorted({str(r["batch_id"]) for r in batches}))
        elif effective_batch_ids is not None:
            batches_sql, batches_params = _filtered(_SQL_BATCHES, "batch_id", effective_batch_ids)
            batches = _select(conn, batches_sql, batches_params)
            found_ids = {str(r["batch_id"]) for r in batches}
            for missing_id in sorted(set(effective_batch_ids) - found_ids):
                add("batch_not_found", f"batch_id={_safe_ref(missing_id)} not found in atomic_batches")
        else:
            batches = _select(conn, _SQL_BATCHES)

        scoped = effective_batch_ids is not None
        batch_meta: dict[str, dict[str, Any]] = {}
        for row in batches:
            try:
                batch_meta[str(row["batch_id"])] = _parse_batch_payload(row["payload_json"])
            except (ValueError, KeyError, TypeError, json.JSONDecodeError):
                continue
        target_job_ids = sorted({
            _job_id(bid, mode) for bid in (effective_batch_ids or ()) for mode in ANGLE_MODES
        })
        target_snapshots = sorted({m["snapshot_id"] for m in batch_meta.values()})

        requests = _select(conn, *_filtered(_SQL_REQUESTS, "batch_id", effective_batch_ids))
        auth_jobs = _select(conn, *_filtered(_SQL_JOBS, "batch_id", effective_batch_ids))
        allocs = _select(conn, *_filtered(_SQL_ALLOCS, "batch_id", effective_batch_ids))
        calls = _select(conn, *_filtered(_SQL_CALLS, "batch_id", effective_batch_ids))
        outcomes = _select(conn, *_filtered(_SQL_OUTCOMES, "batch_id", effective_batch_ids))
        settlements = _select(conn, *_filtered(_SQL_SETTLEMENTS, "batch_id", effective_batch_ids))
        syntheses = _select(conn, *_filtered(_SQL_SYNTHESES, "batch_id", effective_batch_ids))
        budgets = _select(conn, _SQL_BUDGETS)
        unsettled_rows = _select(conn, _SQL_UNSETTLED)
        settled_cost_rows = _select(conn, _SQL_SETTLED_COSTS)

        if snapshot_ids:
            proj_jobs = _select(
                conn,
                *_filtered(
                    _SQL_PROJECTION_JOBS, "snapshot_id", tuple(snapshot_ids), has_where=True
                ),
            )
        else:
            proj_jobs = _select(conn, *_filtered(_SQL_PROJECTION_JOBS, "atomic_batch_id", effective_batch_ids, has_where=True))
        proj_queue = _select(conn, *_filtered(_SQL_PROJECTION_QUEUE, "batch_id", effective_batch_ids))
        proj_owners = _select(conn, *_filtered(_SQL_PROJECTION_OWNERS, "batch_id", effective_batch_ids))
        if scoped:
            terminal_failures = _select(conn, *_filtered(_SQL_TERMINAL_FAILURES, "job_id", target_job_ids))
            results = _select(conn, *_filtered(_SQL_RESULTS, "snapshot_id", target_snapshots))
            dead_letters = _select(conn, *_filtered(_SQL_DEAD_LETTERS, "job_id", target_job_ids))
            multi_runs = _select(conn, *_filtered(_SQL_MULTI_RUNS, "snapshot_id", target_snapshots))
            multi_requests: list[dict[str, Any]] = []
            formal_queue: list[dict[str, Any]] = []
            formal_receipts: list[dict[str, Any]] = []
            formal_calls: list[dict[str, Any]] = []
        else:
            recent_window_start = max(0.0, current_time - max(stale_seconds, 86_400))
            terminal_failures = _select(conn, _SQL_UNSCOPED_TERMINAL_FAILURES)
            results = _select(conn, _SQL_UNSCOPED_RESULTS)
            dead_letters = _select(conn, _SQL_UNSCOPED_DEAD_LETTERS)
            multi_runs = _select(conn, _SQL_UNSCOPED_MULTI_RUNS)
            multi_requests = _select(conn, _SQL_PROCESSING_MULTI_REQUESTS)
            formal_queue = _select(conn, _SQL_RECENT_FORMAL_QUEUE, (recent_window_start,))
            formal_receipts = _select(conn, _SQL_RECENT_FORMAL_RECEIPTS, (recent_window_start,))
            formal_calls = _select(conn, _SQL_RECENT_FORMAL_CALLS, (recent_window_start,))
    finally:
        if in_txn:
            cursor = conn.cursor()
            try:
                cursor.execute("ROLLBACK")
            finally:
                cursor.close()

    reqs_by_batch = _group(requests, "batch_id")
    jobs_by_batch = _group(auth_jobs, "batch_id")
    allocs_by_batch = _group(allocs, "batch_id")
    calls_by_batch = _group(calls, "batch_id")
    outcomes_by_batch = _group(outcomes, "batch_id")
    settlements_by_batch = {str(r["batch_id"]): r for r in settlements}
    synth_by_batch = {str(r["batch_id"]): r for r in syntheses}
    proj_by_batch = _group(proj_jobs, "atomic_batch_id")
    owners_by_batch = _group(proj_owners, "batch_id")
    queue_by_batch = _group(proj_queue, "batch_id")
    results_by_job = _group(results, "job_id")
    dead_by_job = {str(r["job_id"]) for r in dead_letters}
    failed_by_job = {str(r["job_id"]) for r in terminal_failures}
    runs_by_snapshot = {(str(r["snapshot_id"]), str(r["coin"])) for r in multi_runs}
    result_modes_by_snapshot: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row in results:
        result_modes_by_snapshot[(str(row["snapshot_id"]), str(row["coin"]))].add(str(row["mode"]))

    authority_ids = {str(r["batch_id"]) for r in batches}
    unsettled_by_day: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
    unsettled_count = 0
    for row in unsettled_rows:
        try:
            meta = _parse_batch_payload(row["payload_json"])
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            continue
        unsettled_by_day[meta["day"]] += meta["batch_cost_usd"]
        unsettled_count += 1
    settled_actual_by_day: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
    for row in settled_cost_rows:
        try:
            meta = _parse_batch_payload(row["payload_json"])
            settled_actual_by_day[meta["day"]] += _decimal(row["actual_cost_usd"])
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            continue

    # 1. Daily authoritative budget: reserved_total == live unsettled reservations,
    #    every day with live reservations has a budget row, and conservation holds.
    budget_days = {str(r["day"]) for r in budgets}
    for day, expected in sorted(unsettled_by_day.items()):
        if expected > 0 and day not in budget_days:
            add("missing_daily_budget", f"UTC day {_safe_ref(day)} has unsettled reservations but no atomic_budget row")
    for row in budgets:
        day = str(row["day"])
        remaining = _decimal(row["remaining_usd"])
        reserved_total = _decimal(row["reserved_total"])
        expected = unsettled_by_day.get(day, Decimal(0))
        if reserved_total != expected:
            code = "nonzero_reserved_total" if expected == 0 else "reserved_total_mismatch"
            add(code, f"day={_safe_ref(day)} reserved_total={reserved_total} expected={expected}")
        if remaining < 0:
            add("negative_remaining_budget", f"day={_safe_ref(day)} remaining_usd={remaining}")
        settled_actual = settled_actual_by_day.get(day, Decimal(0))
        if daily_budget_usd is not None and remaining + reserved_total + settled_actual > daily_budget_usd:
            add(
                "budget_conservation_violation",
                f"day={_safe_ref(day)} remaining+reserved+settled={remaining + reserved_total + settled_actual} exceeds bootstrap {daily_budget_usd}",
            )

    # 2. Authority admission, 5-job manifest, allocations, receipts, settlement.
    in_flight = 0
    pending_terminal_sync = 0
    for batch in batches:
        batch_id = str(batch["batch_id"])
        fingerprint = str(batch["fingerprint"])
        if batch_id not in batch_meta:
            add("malformed_batch_payload", "cannot parse atomic_batches payload", batch_id=batch_id)
            continue
        meta = batch_meta[batch_id]
        reserved = meta["batch_cost_usd"]
        snapshot_id = meta["snapshot_id"]
        coin = meta["coin"]

        reqs = reqs_by_batch.get(batch_id, [])
        if len(reqs) > 1:
            add("duplicate_admission", f"{len(reqs)} atomic_requests bound to one batch", batch_id=batch_id)
        elif not reqs:
            add("orphan_batch_without_request", "admitted batch has no atomic_requests row", batch_id=batch_id)
        for req in reqs:
            if str(req["fingerprint"]) != fingerprint:
                add("admission_fingerprint_mismatch", "request fingerprint differs from batch", batch_id=batch_id)
            if str(req["state"]) != "active":
                add(
                    "unexpected_request_state",
                    f"request state={_safe_state(req['state'], frozenset({'active', 'settled', 'cancelled'}))}",
                    batch_id=batch_id,
                )

        jobs = jobs_by_batch.get(batch_id, [])
        job_modes = [str(j["mode"]) for j in jobs]
        if len(jobs) < 5 or set(job_modes) != set(ANGLE_MODES):
            missing = sorted(set(ANGLE_MODES) - set(job_modes))
            add("missing_job", f"expected 5 jobs, found {len(jobs)}; missing modes={missing}", batch_id=batch_id)
        if len(jobs) > 5 or len(set(job_modes)) != len(job_modes):
            add("duplicate_job", f"duplicate or extra authority jobs count={len(jobs)}", batch_id=batch_id)
        auth_job_by_mode = {str(j["mode"]): j for j in jobs if str(j["mode"]) in ANGLE_MODES}
        for mode, job in auth_job_by_mode.items():
            job_id = str(job["job_id"])
            if job_id != _job_id(batch_id, mode):
                add("invalid_job_identity", "job_id does not match deterministic batch:mode hash", batch_id=batch_id, job_id=job_id, mode=mode)
            if str(job["state"]) not in {"pending", "claimed", *TERMINAL_AUTHORITY_STATES}:
                add("invalid_authority_job_state", f"state={_safe_state(job['state'], KNOWN_JOB_STATES)}", batch_id=batch_id, job_id=job_id, mode=mode)

        batch_allocs = allocs_by_batch.get(batch_id, [])
        alloc_modes = [str(a["mode"]) for a in batch_allocs]
        if len(batch_allocs) != 5 or set(alloc_modes) != set(ANGLE_MODES):
            add("allocation_cardinality_mismatch", f"expected 5 allocations, found {len(batch_allocs)}", batch_id=batch_id)
        if len(set(alloc_modes)) != len(alloc_modes):
            add("duplicate_allocation", "multiple allocations for the same mode", batch_id=batch_id)
        try:
            alloc_total = sum((_decimal(a["amount_usd"]) for a in batch_allocs), Decimal(0))
            if alloc_total != reserved:
                add("allocation_amount_mismatch", f"sum={alloc_total} batch_cost={reserved}", batch_id=batch_id)
        except ValueError:
            add("allocation_amount_mismatch", "invalid allocation amount_usd", batch_id=batch_id)
        alloc_by_mode = {str(a["mode"]): a for a in batch_allocs}
        for mode, alloc in alloc_by_mode.items():
            job_id = str(alloc["job_id"])
            if job_id != _job_id(batch_id, mode):
                add("allocation_identity_mismatch", "allocation job_id mismatch", batch_id=batch_id, job_id=job_id, mode=mode)
            for slot in SLOTS:
                if str(alloc[f"{slot}_slot"]) not in {"available", "consumed"}:
                    add("invalid_call_slot_state", f"{slot} slot state invalid", batch_id=batch_id, job_id=job_id, mode=mode)

        batch_calls = calls_by_batch.get(batch_id, [])
        call_slots = [(str(c["job_id"]), str(c["slot"])) for c in batch_calls]
        if len(set(call_slots)) != len(call_slots) or len(batch_calls) > 10:
            add("duplicate_call_receipt", "duplicate (job_id, slot) receipt or >10 receipts", batch_id=batch_id)
        receipts_by_job: dict[str, dict[str, Any]] = defaultdict(dict)
        for call in batch_calls:
            c_job = str(call["job_id"])
            c_slot = str(call["slot"])
            c_mode = str(call["mode"])
            if c_mode not in ANGLE_MODES or c_slot not in SLOTS or c_job != _job_id(batch_id, c_mode):
                add(
                    "call_receipt_identity_mismatch",
                    f"invalid slot={_safe_slot(c_slot)} mode={_safe_mode(c_mode)}",
                    batch_id=batch_id, job_id=c_job, mode=c_mode,
                )
                continue
            receipts_by_job[c_job][c_slot] = call
            alloc = alloc_by_mode.get(c_mode)
            if alloc is not None and str(alloc[f"{c_slot}_slot"]) != "consumed":
                add("receipt_without_consumed_slot", f"{c_slot} receipt exists while slot is available", batch_id=batch_id, job_id=c_job, mode=c_mode)
        for mode, alloc in alloc_by_mode.items():
            job_id = str(alloc["job_id"])
            for slot in SLOTS:
                if str(alloc[f"{slot}_slot"]) == "consumed" and slot not in receipts_by_job.get(job_id, {}):
                    add("consumed_slot_missing_receipt", f"{slot} consumed without durable receipt (uncertain spend)", batch_id=batch_id, job_id=job_id, mode=mode)

        batch_outcomes = outcomes_by_batch.get(batch_id, [])
        outcome_by_mode = {str(o["mode"]): o for o in batch_outcomes}
        for mode, job in auth_job_by_mode.items():
            state = str(job["state"])
            job_id = str(job["job_id"])
            if state in TERMINAL_AUTHORITY_STATES:
                job_receipts = receipts_by_job.get(job_id, {})
                for slot in SLOTS:
                    if slot not in job_receipts:
                        add("terminal_job_missing_receipt", f"terminal job missing {slot} receipt", batch_id=batch_id, job_id=job_id, mode=mode)
                outcome = outcome_by_mode.get(mode)
                if outcome is None:
                    add("terminal_job_missing_outcome", "terminal authority job has no atomic_job_outcomes row", batch_id=batch_id, job_id=job_id, mode=mode)
                else:
                    try:
                        receipt_sum = sum(
                            (_decimal(r["actual_cost_usd"]) for r in job_receipts.values()),
                            Decimal(0),
                        )
                        if _decimal(outcome["actual_cost_usd"]) != receipt_sum:
                            add("job_outcome_cost_mismatch", "outcome cost differs from call receipts", batch_id=batch_id, job_id=job_id, mode=mode)
                    except ValueError:
                        add("job_outcome_cost_mismatch", "invalid outcome/receipt cost", batch_id=batch_id, job_id=job_id, mode=mode)

        settlement = settlements_by_batch.get(batch_id)
        if settlement is None:
            if len(batch_outcomes) == 5 and set(outcome_by_mode) == set(ANGLE_MODES):
                add("unsettled_terminal_batch", "all 5 terminal outcomes recorded but settlement is missing", batch_id=batch_id)
            elif meta["created_at"] <= cutoff:
                add("stale_unsettled_batch", f"unsettled batch older than {stale_seconds}s", batch_id=batch_id)
            else:
                in_flight += 1
        else:
            if len(batch_outcomes) != 5 or set(outcome_by_mode) != set(ANGLE_MODES):
                add("settlement_cardinality_mismatch", f"settled batch has {len(batch_outcomes)} outcomes", batch_id=batch_id)
            try:
                actual = _decimal(settlement["actual_cost_usd"])
                released = _decimal(settlement["released_usd"])
                outcome_sum = sum((_decimal(o["actual_cost_usd"]) for o in batch_outcomes), Decimal(0))
                if actual != outcome_sum or actual + released != reserved:
                    add("settlement_amount_mismatch", f"actual={actual} released={released} reserved={reserved}", batch_id=batch_id)
                if actual > reserved:
                    add("settlement_exceeds_reservation", f"actual={actual} > reserved={reserved}", batch_id=batch_id)
            except ValueError:
                add("settlement_amount_mismatch", "invalid settlement/outcome amount", batch_id=batch_id)
            all_completed = len(batch_outcomes) == 5 and all(
                str(o["state"]) == "completed" for o in batch_outcomes
            )
            synth_flag = bool(settlement["synthesis_claimed"])
            if synth_flag != all_completed:
                add("synthesis_cardinality_mismatch", f"synthesis_claimed={synth_flag} all_completed={all_completed}", batch_id=batch_id)

        # 3. Projection vs authority state for this batch.
        pjobs = proj_by_batch.get(batch_id, [])
        pj_modes = [str(p["atomic_mode"]) for p in pjobs]
        if len(pjobs) < 5 or set(pj_modes) != set(ANGLE_MODES):
            add("projection_missing_job", f"expected 5 projection jobs, found {len(pjobs)}", batch_id=batch_id)
        if len(pjobs) > 5 or len(set(pj_modes)) != len(pj_modes):
            add("projection_duplicate_job", f"duplicate/extra projection jobs count={len(pjobs)}", batch_id=batch_id)
        pj_by_job = {str(p["job_id"]): p for p in pjobs}
        modes_present = result_modes_by_snapshot.get((snapshot_id, coin), set())
        has_synthesis_result = "multi_angle" in modes_present
        synth = synth_by_batch.get(batch_id)
        s_state = str(synth["state"]) if synth is not None else None
        s_claimed_at = (
            float(synth["claimed_at"])
            if synth is not None and synth["claimed_at"] is not None
            else None
        )
        synth_completed = s_state == "completed"
        synth_lease_active = (
            s_state == "claimed" and s_claimed_at is not None and s_claimed_at > cutoff
        )
        last_projection_activity = max(
            [float(p["updated_at"] or 0) for p in pjobs] or [float(meta["created_at"])]
        )
        last_activity = max(
            last_projection_activity,
            s_claimed_at if s_claimed_at is not None else 0.0,
        )
        synth_stuck_past_grace = (
            settlement is not None
            and bool(settlement["synthesis_claimed"])
            and not has_synthesis_result
            and not synth_completed
            and not synth_lease_active
            and s_state in {"available", "claimed"}
            and last_activity <= cutoff
        )

        if settlement is not None:
            synth_flag = bool(settlement["synthesis_claimed"])
            if synth_flag and synth is None:
                add("synthesis_cardinality_mismatch", "synthesis_claimed=1 but atomic_synthesis_claims row missing", batch_id=batch_id)
            elif synth_flag and synth is not None:
                if s_state not in KNOWN_SYNTH_STATES:
                    add("invalid_synthesis_state", f"state={_safe_state(s_state, KNOWN_SYNTH_STATES)}", batch_id=batch_id)
                elif synth_stuck_past_grace:
                    add(
                        "stale_synthesis_claim",
                        f"settled batch stuck in {_safe_state(s_state, KNOWN_SYNTH_STATES)} synthesis without multi_angle result past stale cutoff",
                        batch_id=batch_id,
                    )

        for mode, job in auth_job_by_mode.items():
            job_id = str(job["job_id"])
            auth_state = str(job["state"])
            pj = pj_by_job.get(job_id)
            if pj is None:
                add("projection_missing_job", "authority job absent from analysis_jobs", batch_id=batch_id, job_id=job_id, mode=mode)
                continue
            if (
                str(pj["mode"]) != mode
                or str(pj["atomic_mode"]) != mode
                or str(pj["snapshot_id"]) != snapshot_id
                or str(pj["coin"]) != coin
            ):
                add("projection_job_mismatch", "projection mode/snapshot/coin differs from authority", batch_id=batch_id, job_id=job_id, mode=mode)
            pj_state = str(pj["state"])
            pj_updated = float(pj["updated_at"] or 0)
            # Authority terminal ahead of projection is always an immediate error.
            if auth_state == "completed" and pj_state != "completed":
                add("projection_state_divergence", f"authority=completed projection={_safe_state(pj_state, KNOWN_JOB_STATES)}", batch_id=batch_id, job_id=job_id, mode=mode)
            elif auth_state in {"failed", "timeout"} and pj_state != "failed":
                add("projection_state_divergence", f"authority={auth_state} projection={_safe_state(pj_state, KNOWN_JOB_STATES)}", batch_id=batch_id, job_id=job_id, mode=mode)
            elif auth_state in {"pending", "claimed"} and pj_state in {"completed", "failed"}:
                # Projection COMMIT precedes authority.record_job_terminal; allow
                # #885 recovery within stale_seconds before alerting.
                if pj_updated <= cutoff:
                    add("projection_state_divergence", f"projection={pj_state} ahead of authority={auth_state} past stale cutoff", batch_id=batch_id, job_id=job_id, mode=mode)
                else:
                    pending_terminal_sync += 1
            if pj_state == "completed" and job_id not in results_by_job:
                add("projection_missing_result", "completed job has no analysis_results row", batch_id=batch_id, job_id=job_id, mode=mode)
            if pj_state == "failed" and job_id not in dead_by_job and job_id not in failed_by_job:
                add("projection_missing_terminal_failure", "failed job lacks dead-letter/terminal record", batch_id=batch_id, job_id=job_id, mode=mode)
        if pjobs and (snapshot_id, coin) not in runs_by_snapshot:
            add("projection_missing_run", "analysis_multi_angle_runs row missing", batch_id=batch_id)

        owners = owners_by_batch.get(batch_id, [])
        # analysis_flow only deletes analysis_atomic_owners after completed
        # synthesis; failed batches (synthesis_claimed=0) and active synthesis
        # leases legitimately retain owners for #885 recovery.
        if (
            owners
            and last_projection_activity <= cutoff
            and (synth_completed or has_synthesis_result or synth_stuck_past_grace)
        ):
            add(
                "projection_owner_residue",
                f"{len(owners)} analysis_atomic_owners rows remain after terminal synthesis state past stale cutoff",
                batch_id=batch_id,
            )
        for owner in owners:
            o_mode = str(owner["mode"])
            o_job = str(owner["job_id"])
            alloc = alloc_by_mode.get(o_mode)
            if alloc is None or str(alloc["owner_token"]) != str(owner["owner_token"]):
                add("projection_owner_mismatch", "analysis_atomic_owners token differs from authority", batch_id=batch_id, job_id=o_job, mode=o_mode)
        if synth_completed and (snapshot_id, coin) in runs_by_snapshot:
            if not set(ANGLE_MODES) <= modes_present or not has_synthesis_result:
                add("projection_missing_synthesis", "completed synthesis lacks 5 angle results or multi_angle result", batch_id=batch_id)

    # 4. Orphan projection batches / queue residue (with recovery grace window).
    for orphan_id in sorted(set(proj_by_batch) - authority_ids):
        add("orphan_projection_batch", "projection jobs reference a batch absent from authority", batch_id=orphan_id)
    for batch_id, rows in queue_by_batch.items():
        for row in rows:
            q_state = str(row["state"])
            updated_at = float(row["updated_at"] or 0)
            if updated_at > cutoff:
                continue  # create_batch / materialize cleanup still within grace
            has_projection = len(proj_by_batch.get(batch_id, [])) == 5
            if q_state == "admitted" and has_projection:
                add("projection_queue_residue", "admitted batch already materialized but queue row remains past stale cutoff", batch_id=batch_id)
            elif q_state == "pending_authority" and batch_id in authority_ids:
                add("projection_queue_residue", "authority batch exists but queue row still pending_authority past stale cutoff", batch_id=batch_id)
            elif q_state == "pending_authority":
                add("dangling_pre_reserved", "projection queue stuck in pending_authority past stale cutoff", batch_id=batch_id)

    # 5. Global formal pre-reserved / accounting / legacy checks (unscoped runs only).
    if not scoped:
        formal_jobs_seen: dict[str, str] = {}
        for row in formal_queue:
            op_id = str(row["operation_id"])
            job_id = str(row["job_id"])
            state = str(row["state"])
            expires_at = row["claim_expires_at"]
            created_at = float(row["created_at"] or 0)
            updated_at = float(row["updated_at"] or 0)
            if job_id in formal_jobs_seen and formal_jobs_seen[job_id] != op_id:
                add("duplicate_formal_job_admission", "formal job_id bound to multiple operations", job_id=job_id)
            formal_jobs_seen[job_id] = op_id
            if state == "pending_authority" and created_at <= cutoff:
                add("dangling_pre_reserved", f"formal operation stuck in pending_authority (operation_ref={_op_ref(op_id)})")
            elif state in {"claiming", "collecting"} and (
                (expires_at is not None and float(expires_at) <= current_time)
                or updated_at <= cutoff
            ):
                add(
                    "dangling_pre_reserved",
                    f"formal operation lease expired in {_safe_state(state, KNOWN_FORMAL_STATES)} (operation_ref={_op_ref(op_id)})",
                    job_id=job_id,
                )
            elif state == "execution_uncertain":
                add("uncertain_formal_execution", "formal operation in execution_uncertain state", job_id=job_id)

        formal_calls_count = Counter(str(c["job_id"]) for c in formal_calls)
        for receipt in formal_receipts:
            job_id = str(receipt["job_id"])
            state = str(receipt["state"])
            updated_at = float(receipt["updated_at"] or 0)
            call_count = int(receipt["call_count"] or 0)
            if state == "collecting" and updated_at <= cutoff:
                add("dangling_pre_reserved", "formal accounting receipt stuck in collecting", job_id=job_id)
            if call_count != formal_calls_count.get(job_id, 0):
                add("formal_accounting_cardinality_mismatch", f"call_count={call_count} actual_calls={formal_calls_count.get(job_id, 0)}", job_id=job_id)

        for req in multi_requests:
            if str(req["state"]) == "processing" and float(req["expires_at"] or 0) <= current_time:
                add("dangling_processing_request", "legacy multi-angle request stuck in processing past expiry")

    findings.sort(key=lambda f: (f.code, f.batch_id or "", f.job_id or "", f.mode or ""))
    truncated = len(findings) > limit
    visible = findings[:limit]
    by_code = Counter(f.code for f in findings)
    return {
        "gate": "atomic-batch-pg-consistency",
        "status": "ok" if not findings else "inconsistent",
        "mode": "dry-run",
        "read_only": True,
        "isolation": "REPEATABLE READ READ ONLY",
        "mutations_performed": 0,
        "sanitization": (
            "Only allowlisted pseudonymous batch_id/job_id/mode/state and difference codes are emitted; "
            "caller/key hashes, owner tokens, questions, payloads and ledger receipts are excluded."
        ),
        "summary": {
            "batches_checked": len(batches),
            "in_flight_batches": in_flight,
            "pending_terminal_sync": pending_terminal_sync,
            "unsettled_batches": unsettled_count,
            "finding_count": len(findings),
            "findings_by_code": dict(sorted(by_code.items())),
            "truncated": truncated,
        },
        "findings": [f.to_dict() for f in visible],
    }


__all__ = [
    "ConsistencyFinding",
    "ConsistencySchemaError",
    "DEFAULT_STALE_SECONDS",
    "verify_consistency",
]
