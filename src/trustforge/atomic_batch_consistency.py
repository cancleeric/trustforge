"""Read-only PostgreSQL dual-observe / canary consistency gate (#1171 Gap 2).

Verifies atomic multi-angle authority rows (``atomic_*``) against the Cloud SQL
``analysis_flow`` projection (``analysis_*`` / ``formal_analysis_*``) without
ever mutating data. Reports only pseudonymous ``batch_id`` / ``job_id`` / ``mode``
and difference codes—never caller/key hashes, owner tokens, questions, or
payload/receipt bodies.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
import json
import re
import time
from typing import Any

from .multi_angle_batch_store import ANGLE_MODES, _job_id


DEFAULT_STALE_SECONDS = 600
TERMINAL_AUTHORITY_STATES = frozenset({"completed", "failed", "timeout"})
SLOTS = ("claim_extraction", "evidence_narrative")
_SELECT_ONLY = re.compile(r"^\s*SELECT\b", re.IGNORECASE)
_MISSING_TABLE = re.compile(
    r"(undefinedtable|no such table|does not exist|undefined table)", re.IGNORECASE
)

# Columns are deliberately minimized at the SQL boundary: payload_json on
# analysis_results, request/snapshot/result JSON on the projection queue,
# questions, caller/key hashes on findings, and ledger_receipt are never selected.
_SQL_BATCHES = "SELECT batch_id, fingerprint, payload_json FROM trustforge.atomic_batches"
_SQL_REQUESTS = (
    "SELECT caller_hash, idempotency_key_hash, fingerprint, batch_id, state "
    "FROM trustforge.atomic_requests"
)
_SQL_JOBS = "SELECT job_id, batch_id, mode, state, owner_token FROM trustforge.atomic_jobs"
_SQL_ALLOCS = (
    "SELECT batch_id, mode, job_id, amount_usd, state, owner_token, "
    "claim_extraction_slot, evidence_narrative_slot, claimed_at "
    "FROM trustforge.atomic_allocations"
)
_SQL_CALLS = (
    "SELECT job_id, slot, batch_id, mode, owner_token, accounting_token, "
    "actual_cost_usd, tokens_in, tokens_out FROM trustforge.atomic_call_costs"
)
_SQL_OUTCOMES = (
    "SELECT job_id, batch_id, mode, state, actual_cost_usd, tokens_in, tokens_out "
    "FROM trustforge.atomic_job_outcomes"
)
_SQL_SETTLEMENTS = (
    "SELECT batch_id, actual_cost_usd, released_usd, synthesis_claimed "
    "FROM trustforge.atomic_settlements"
)
_SQL_SYNTHESES = (
    "SELECT batch_id, state, owner_token, claimed_at, lease_epoch "
    "FROM trustforge.atomic_synthesis_claims"
)
_SQL_BUDGETS = "SELECT day, remaining_usd, reserved_total, config_version FROM trustforge.atomic_budget"
_SQL_UNSETTLED = (
    "SELECT b.batch_id, b.payload_json FROM trustforge.atomic_batches b "
    "LEFT JOIN trustforge.atomic_settlements s ON s.batch_id = b.batch_id "
    "WHERE s.batch_id IS NULL"
)
_SQL_PROJECTION_JOBS = (
    "SELECT job_id, snapshot_id, coin, mode, state, atomic_batch_id, atomic_mode, "
    "formal_provider_operation_id, formal_reservation_id, updated_at "
    "FROM trustforge.analysis_jobs WHERE atomic_batch_id IS NOT NULL"
)
_SQL_PROJECTION_QUEUE = (
    "SELECT batch_id, locale, state, updated_at FROM trustforge.analysis_atomic_projection_queue"
)
_SQL_PROJECTION_OWNERS = (
    "SELECT job_id, batch_id, mode, owner_token, claimed_at FROM trustforge.analysis_atomic_owners"
)
_SQL_TERMINAL_FAILURES = (
    "SELECT job_id, terminal_state, finalized_at FROM trustforge.analysis_atomic_terminal_failures"
)
_SQL_MULTI_RUNS = "SELECT snapshot_id, coin, submitted_at FROM trustforge.analysis_multi_angle_runs"
_SQL_MULTI_REQUESTS = (
    "SELECT caller_hash, idempotency_key_hash, request_id, state, error_code, updated_at, expires_at "
    "FROM trustforge.analysis_multi_angle_requests"
)
_SQL_FORMAL_QUEUE = (
    "SELECT operation_id, job_id, state, claim_expires_at, created_at, updated_at "
    "FROM trustforge.formal_analysis_projection_queue"
)
_SQL_FORMAL_RECEIPTS = (
    "SELECT job_id, provider_operation_id, reservation_id, actual_cost_micros, call_count, state, updated_at "
    "FROM trustforge.formal_analysis_accounting_receipts"
)
_SQL_FORMAL_CALLS = (
    "SELECT accounting_token, job_id, actual_cost_micros, created_at "
    "FROM trustforge.formal_analysis_accounting_calls"
)
_SQL_RESULTS = "SELECT result_id, job_id, snapshot_id, coin, mode, published_at FROM trustforge.analysis_results"
_SQL_DEAD_LETTERS = "SELECT job_id, failed_at FROM trustforge.analysis_dead_letters"


class ConsistencySchemaError(RuntimeError):
    """Required authority/projection table is absent; gate must fail closed."""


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
            payload["batch_id"] = self.batch_id
        if self.job_id is not None:
            payload["job_id"] = self.job_id
        if self.mode is not None:
            payload["mode"] = self.mode
        return payload


def _val(row: Any, key: str, index: int) -> Any:
    if isinstance(row, Mapping):
        return row[key]
    try:
        return row[key]
    except (KeyError, TypeError, IndexError):
        return row[index]


def _decimal(value: Any) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("invalid decimal") from exc
    if not parsed.is_finite():
        raise ValueError("non-finite decimal")
    return parsed


def _select(conn: Any, sql: str, params: Sequence[Any] = ()) -> list[Any]:
    if not _SELECT_ONLY.match(sql):
        raise ValueError("consistency gate only permits SELECT statements")
    cursor = conn.cursor()
    try:
        cursor.execute(sql, tuple(params))
        return list(cursor.fetchall())
    except Exception as exc:  # noqa: BLE001 - normalize missing schema across drivers
        if _MISSING_TABLE.search(str(exc)):
            match = re.search(r"trustforge\.([a-z0-9_]+)", str(exc))
            table = match.group(1) if match else "unknown"
            raise ConsistencySchemaError(f"missing required table trustforge.{table}") from exc
        raise
    finally:
        close = getattr(cursor, "close", None)
        if callable(close):
            close()


def _with_filter(
    sql: str, column: str, values: Sequence[str] | None, *, has_where: bool = False,
) -> tuple[str, tuple[Any, ...]]:
    if values is None:
        return sql, ()
    keyword = "AND" if has_where else "WHERE"
    if not values:
        return f"{sql} {keyword} 1=0", ()
    placeholders = ", ".join(["%s"] * len(values))
    return f"{sql} {keyword} {column} IN ({placeholders})", tuple(values)


def _group(rows: Sequence[Any], key: str, index: int) -> dict[str, list[Any]]:
    grouped: dict[str, list[Any]] = defaultdict(list)
    for row in rows:
        grouped[str(_val(row, key, index))].append(row)
    return grouped


def _parse_batch_payload(raw: Any) -> dict[str, Any]:
    payload = json.loads(str(raw))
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
) -> dict[str, Any]:
    """Run all read-only consistency checks inside a ``READ ONLY`` transaction."""
    if stale_seconds < 1:
        raise ValueError("stale_seconds must be at least 1")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    current_time = time.time() if now is None else float(now)
    cutoff = current_time - stale_seconds
    findings: list[ConsistencyFinding] = []

    def add(code: str, detail: str, *, batch_id: str | None = None,
            job_id: str | None = None, mode: str | None = None) -> None:
        findings.append(ConsistencyFinding(code, batch_id, job_id, mode, detail))

    in_txn = False
    try:
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN READ ONLY")
        finally:
            cursor.close()
        in_txn = True

        effective_batch_ids = tuple(batch_ids) if batch_ids else None
        preloaded_proj_jobs: list[Any] | None = None
        if not effective_batch_ids and snapshot_ids:
            snap_placeholders = ", ".join(["%s"] * len(snapshot_ids))
            preloaded_proj_jobs = _select(
                conn,
                f"{_SQL_PROJECTION_JOBS} AND snapshot_id IN ({snap_placeholders})",
                tuple(snapshot_ids),
            )
            effective_batch_ids = tuple(sorted({
                str(_val(r, "atomic_batch_id", 5)) for r in preloaded_proj_jobs
            }))
        batches_sql, batches_params = _with_filter(_SQL_BATCHES, "batch_id", effective_batch_ids)
        batches = _select(conn, batches_sql, batches_params)
        req_sql, req_params = _with_filter(_SQL_REQUESTS, "batch_id", effective_batch_ids)
        requests = _select(conn, req_sql, req_params)
        jobs_sql, jobs_params = _with_filter(_SQL_JOBS, "batch_id", effective_batch_ids)
        auth_jobs = _select(conn, jobs_sql, jobs_params)
        alloc_sql, alloc_params = _with_filter(_SQL_ALLOCS, "batch_id", effective_batch_ids)
        allocs = _select(conn, alloc_sql, alloc_params)
        call_sql, call_params = _with_filter(_SQL_CALLS, "batch_id", effective_batch_ids)
        calls = _select(conn, call_sql, call_params)
        out_sql, out_params = _with_filter(_SQL_OUTCOMES, "batch_id", effective_batch_ids)
        outcomes = _select(conn, out_sql, out_params)
        settle_sql, settle_params = _with_filter(_SQL_SETTLEMENTS, "batch_id", effective_batch_ids)
        settlements = _select(conn, settle_sql, settle_params)
        syn_sql, syn_params = _with_filter(_SQL_SYNTHESES, "batch_id", effective_batch_ids)
        syntheses = _select(conn, syn_sql, syn_params)
        budgets = _select(conn, _SQL_BUDGETS)
        unsettled_rows = _select(conn, _SQL_UNSETTLED)

        if preloaded_proj_jobs is not None:
            proj_jobs = preloaded_proj_jobs
        else:
            proj_jobs_sql, proj_jobs_params = _with_filter(
                _SQL_PROJECTION_JOBS, "atomic_batch_id", effective_batch_ids, has_where=True,
            )
            proj_jobs = _select(conn, proj_jobs_sql, proj_jobs_params)
        proj_queue = _select(conn, _SQL_PROJECTION_QUEUE)
        proj_owners_sql, proj_owners_params = _with_filter(
            _SQL_PROJECTION_OWNERS, "batch_id", effective_batch_ids
        )
        proj_owners = _select(conn, proj_owners_sql, proj_owners_params)
        terminal_failures = _select(conn, _SQL_TERMINAL_FAILURES)
        multi_runs = _select(conn, _SQL_MULTI_RUNS)
        multi_requests = _select(conn, _SQL_MULTI_REQUESTS)
        formal_queue = _select(conn, _SQL_FORMAL_QUEUE)
        formal_receipts = _select(conn, _SQL_FORMAL_RECEIPTS)
        formal_calls = _select(conn, _SQL_FORMAL_CALLS)
        results = _select(conn, _SQL_RESULTS)
        dead_letters = _select(conn, _SQL_DEAD_LETTERS)
    finally:
        if in_txn:
            cursor = conn.cursor()
            try:
                cursor.execute("ROLLBACK")
            finally:
                cursor.close()

    reqs_by_batch = _group(requests, "batch_id", 3)
    jobs_by_batch = _group(auth_jobs, "batch_id", 1)
    allocs_by_batch = _group(allocs, "batch_id", 0)
    calls_by_batch = _group(calls, "batch_id", 2)
    outcomes_by_batch = _group(outcomes, "batch_id", 1)
    settlements_by_batch = {str(_val(r, "batch_id", 0)): r for r in settlements}
    synth_by_batch = {str(_val(r, "batch_id", 0)): r for r in syntheses}
    proj_by_batch = _group(proj_jobs, "atomic_batch_id", 5)
    owners_by_batch = _group(proj_owners, "batch_id", 1)
    queue_by_batch = _group(proj_queue, "batch_id", 0)
    results_by_job = _group(results, "job_id", 1)
    dead_by_job = {str(_val(r, "job_id", 0)) for r in dead_letters}
    failed_by_job = {str(_val(r, "job_id", 0)) for r in terminal_failures}
    runs_by_snapshot = {
        (str(_val(r, "snapshot_id", 0)), str(_val(r, "coin", 1))) for r in multi_runs
    }
    result_modes_by_snapshot: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row in results:
        result_modes_by_snapshot[(str(_val(row, "snapshot_id", 2)), str(_val(row, "coin", 3)))].add(
            str(_val(row, "mode", 4))
        )

    authority_ids = {str(_val(r, "batch_id", 0)) for r in batches}
    unsettled_by_day: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
    unsettled_count = 0
    for row in unsettled_rows:
        try:
            meta = _parse_batch_payload(_val(row, "payload_json", 1))
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            continue
        unsettled_by_day[meta["day"]] += meta["batch_cost_usd"]
        unsettled_count += 1

    # 1. Daily authoritative budget: reserved_total must equal live unsettled reservations.
    if not budgets:
        add("missing_budget_bootstrap", "atomic_budget has no daily counter row")
    else:
        today = datetime.fromtimestamp(current_time, UTC).date().isoformat()
        budget_days = {str(_val(r, "day", 0)) for r in budgets}
        if today not in budget_days:
            add("missing_daily_budget", f"no atomic_budget counter bootstrapped for UTC day {today}")
    for row in budgets:
        day = str(_val(row, "day", 0))
        remaining = _decimal(_val(row, "remaining_usd", 1))
        reserved_total = _decimal(_val(row, "reserved_total", 2))
        expected = unsettled_by_day.get(day, Decimal(0))
        if reserved_total != expected:
            code = "nonzero_reserved_total" if expected == 0 else "reserved_total_mismatch"
            add(
                code,
                f"day={day} reserved_total={reserved_total} expected={expected}",
            )
        if remaining < 0:
            add("negative_remaining_budget", f"day={day} remaining_usd={remaining}")

    # 2. Authority admission, 5-job manifest, allocations, receipts, settlement.
    in_flight = 0
    for batch in batches:
        batch_id = str(_val(batch, "batch_id", 0))
        fingerprint = str(_val(batch, "fingerprint", 1))
        try:
            meta = _parse_batch_payload(_val(batch, "payload_json", 2))
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            add("malformed_batch_payload", "cannot parse atomic_batches payload", batch_id=batch_id)
            continue
        reserved = meta["batch_cost_usd"]
        snapshot_id = meta["snapshot_id"]
        coin = meta["coin"]

        reqs = reqs_by_batch.get(batch_id, [])
        if len(reqs) > 1:
            add("duplicate_admission", f"{len(reqs)} atomic_requests bound to one batch", batch_id=batch_id)
        elif not reqs:
            add("orphan_batch_without_request", "admitted batch has no atomic_requests row", batch_id=batch_id)
        for req in reqs:
            if str(_val(req, "fingerprint", 2)) != fingerprint:
                add("admission_fingerprint_mismatch", "request fingerprint differs from batch", batch_id=batch_id)
            if str(_val(req, "state", 4)) != "active":
                add("unexpected_request_state", f"request state={_val(req, 'state', 4)}", batch_id=batch_id)

        jobs = jobs_by_batch.get(batch_id, [])
        job_modes = [str(_val(j, "mode", 2)) for j in jobs]
        if len(jobs) < 5 or set(job_modes) != set(ANGLE_MODES):
            missing = sorted(set(ANGLE_MODES) - set(job_modes))
            add("missing_job", f"expected 5 jobs, found {len(jobs)}; missing modes={missing}", batch_id=batch_id)
        if len(jobs) > 5 or len(set(job_modes)) != len(job_modes):
            add("duplicate_job", f"duplicate or extra authority jobs count={len(jobs)}", batch_id=batch_id)
        auth_job_by_mode = {str(_val(j, "mode", 2)): j for j in jobs if str(_val(j, "mode", 2)) in ANGLE_MODES}
        for mode, job in auth_job_by_mode.items():
            job_id = str(_val(job, "job_id", 0))
            if job_id != _job_id(batch_id, mode):
                add("invalid_job_identity", "job_id does not match deterministic batch:mode hash", batch_id=batch_id, job_id=job_id, mode=mode)
            if str(_val(job, "state", 3)) not in {"pending", "claimed", *TERMINAL_AUTHORITY_STATES}:
                add("invalid_authority_job_state", f"state={_val(job, 'state', 3)}", batch_id=batch_id, job_id=job_id, mode=mode)

        batch_allocs = allocs_by_batch.get(batch_id, [])
        alloc_modes = [str(_val(a, "mode", 1)) for a in batch_allocs]
        if len(batch_allocs) != 5 or set(alloc_modes) != set(ANGLE_MODES):
            add("allocation_cardinality_mismatch", f"expected 5 allocations, found {len(batch_allocs)}", batch_id=batch_id)
        if len(set(alloc_modes)) != len(alloc_modes):
            add("duplicate_allocation", "multiple allocations for the same mode", batch_id=batch_id)
        try:
            alloc_total = sum((_decimal(_val(a, "amount_usd", 3)) for a in batch_allocs), Decimal(0))
            if alloc_total != reserved:
                add("allocation_amount_mismatch", f"sum={alloc_total} batch_cost={reserved}", batch_id=batch_id)
        except ValueError:
            add("allocation_amount_mismatch", "invalid allocation amount_usd", batch_id=batch_id)
        alloc_by_mode = {str(_val(a, "mode", 1)): a for a in batch_allocs}
        for mode, alloc in alloc_by_mode.items():
            job_id = str(_val(alloc, "job_id", 2))
            if job_id != _job_id(batch_id, mode):
                add("allocation_identity_mismatch", "allocation job_id mismatch", batch_id=batch_id, job_id=job_id, mode=mode)
            for slot_idx, slot in ((6, "claim_extraction"), (7, "evidence_narrative")):
                if str(_val(alloc, f"{slot}_slot", slot_idx)) not in {"available", "consumed"}:
                    add("invalid_call_slot_state", f"{slot} slot state invalid", batch_id=batch_id, job_id=job_id, mode=mode)

        batch_calls = calls_by_batch.get(batch_id, [])
        call_slots = [(str(_val(c, "job_id", 0)), str(_val(c, "slot", 1))) for c in batch_calls]
        if len(set(call_slots)) != len(call_slots) or len(batch_calls) > 10:
            add("duplicate_call_receipt", "duplicate (job_id, slot) receipt or >10 receipts", batch_id=batch_id)
        receipts_by_job: dict[str, dict[str, Any]] = defaultdict(dict)
        for call in batch_calls:
            c_job = str(_val(call, "job_id", 0))
            c_slot = str(_val(call, "slot", 1))
            c_mode = str(_val(call, "mode", 3))
            if c_slot not in SLOTS or c_job != _job_id(batch_id, c_mode):
                add("call_receipt_identity_mismatch", f"invalid slot={c_slot}", batch_id=batch_id, job_id=c_job, mode=c_mode)
            receipts_by_job[c_job][c_slot] = call
            alloc = alloc_by_mode.get(c_mode)
            if alloc is not None and str(_val(alloc, f"{c_slot}_slot", 6 if c_slot == "claim_extraction" else 7)) != "consumed":
                add("receipt_without_consumed_slot", f"{c_slot} receipt exists while slot is available", batch_id=batch_id, job_id=c_job, mode=c_mode)
        for mode, alloc in alloc_by_mode.items():
            job_id = str(_val(alloc, "job_id", 2))
            for slot, idx in (("claim_extraction", 6), ("evidence_narrative", 7)):
                if str(_val(alloc, f"{slot}_slot", idx)) == "consumed" and slot not in receipts_by_job.get(job_id, {}):
                    add("consumed_slot_missing_receipt", f"{slot} consumed without durable receipt (uncertain spend)", batch_id=batch_id, job_id=job_id, mode=mode)

        batch_outcomes = outcomes_by_batch.get(batch_id, [])
        outcome_by_mode = {str(_val(o, "mode", 2)): o for o in batch_outcomes}
        for mode, job in auth_job_by_mode.items():
            state = str(_val(job, "state", 3))
            job_id = str(_val(job, "job_id", 0))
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
                            (_decimal(_val(r, "actual_cost_usd", 6)) for r in job_receipts.values()),
                            Decimal(0),
                        )
                        if _decimal(_val(outcome, "actual_cost_usd", 4)) != receipt_sum:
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
                actual = _decimal(_val(settlement, "actual_cost_usd", 1))
                released = _decimal(_val(settlement, "released_usd", 2))
                outcome_sum = sum((_decimal(_val(o, "actual_cost_usd", 4)) for o in batch_outcomes), Decimal(0))
                if actual != outcome_sum or actual + released != reserved:
                    add("settlement_amount_mismatch", f"actual={actual} released={released} reserved={reserved}", batch_id=batch_id)
                if actual > reserved:
                    add("settlement_exceeds_reservation", f"actual={actual} > reserved={reserved}", batch_id=batch_id)
            except ValueError:
                add("settlement_amount_mismatch", "invalid settlement/outcome amount", batch_id=batch_id)
            all_completed = len(batch_outcomes) == 5 and all(
                str(_val(o, "state", 3)) == "completed" for o in batch_outcomes
            )
            synth_flag = bool(_val(settlement, "synthesis_claimed", 3))
            if synth_flag != all_completed:
                add("synthesis_cardinality_mismatch", f"synthesis_claimed={synth_flag} all_completed={all_completed}", batch_id=batch_id)
            synth = synth_by_batch.get(batch_id)
            if synth_flag and synth is None:
                add("synthesis_cardinality_mismatch", "synthesis_claimed=1 but atomic_synthesis_claims row missing", batch_id=batch_id)
            elif synth_flag and synth is not None:
                s_state = str(_val(synth, "state", 1))
                s_claimed_at = _val(synth, "claimed_at", 3)
                if s_state == "claimed" and (s_claimed_at is None or float(s_claimed_at) <= cutoff):
                    add("stale_synthesis_claim", "synthesis lease expired without completion", batch_id=batch_id)
                elif s_state not in {"available", "claimed", "completed"}:
                    add("invalid_synthesis_state", f"state={s_state}", batch_id=batch_id)

        # 3. Projection vs authority state for this batch.
        pjobs = proj_by_batch.get(batch_id, [])
        pj_modes = [str(_val(p, "atomic_mode", 6)) for p in pjobs]
        if len(pjobs) < 5 or set(pj_modes) != set(ANGLE_MODES):
            add("projection_missing_job", f"expected 5 projection jobs, found {len(pjobs)}", batch_id=batch_id)
        if len(pjobs) > 5 or len(set(pj_modes)) != len(pj_modes):
            add("projection_duplicate_job", f"duplicate/extra projection jobs count={len(pjobs)}", batch_id=batch_id)
        pj_by_job = {str(_val(p, "job_id", 0)): p for p in pjobs}
        for mode, job in auth_job_by_mode.items():
            job_id = str(_val(job, "job_id", 0))
            auth_state = str(_val(job, "state", 3))
            pj = pj_by_job.get(job_id)
            if pj is None:
                add("projection_missing_job", "authority job absent from analysis_jobs", batch_id=batch_id, job_id=job_id, mode=mode)
                continue
            if (
                str(_val(pj, "mode", 3)) != mode
                or str(_val(pj, "atomic_mode", 6)) != mode
                or str(_val(pj, "snapshot_id", 1)) != snapshot_id
                or str(_val(pj, "coin", 2)) != coin
            ):
                add("projection_job_mismatch", "projection mode/snapshot/coin differs from authority", batch_id=batch_id, job_id=job_id, mode=mode)
            pj_state = str(_val(pj, "state", 4))
            if auth_state == "completed" and pj_state != "completed":
                add("projection_state_divergence", f"authority=completed projection={pj_state}", batch_id=batch_id, job_id=job_id, mode=mode)
            elif auth_state in {"failed", "timeout"} and pj_state != "failed":
                add("projection_state_divergence", f"authority={auth_state} projection={pj_state}", batch_id=batch_id, job_id=job_id, mode=mode)
            elif auth_state in {"pending", "claimed"} and pj_state in {"completed", "failed"}:
                add("projection_state_divergence", f"authority={auth_state} projection={pj_state}", batch_id=batch_id, job_id=job_id, mode=mode)
            if pj_state == "completed" and job_id not in results_by_job:
                add("projection_missing_result", "completed job has no analysis_results row", batch_id=batch_id, job_id=job_id, mode=mode)
            if pj_state == "failed" and job_id not in dead_by_job and job_id not in failed_by_job:
                add("projection_missing_terminal_failure", "failed job lacks dead-letter/terminal record", batch_id=batch_id, job_id=job_id, mode=mode)
        if pjobs and (snapshot_id, coin) not in runs_by_snapshot:
            add("projection_missing_run", "analysis_multi_angle_runs row missing", batch_id=batch_id)

        synth = synth_by_batch.get(batch_id)
        synth_completed = synth is not None and str(_val(synth, "state", 1)) == "completed"
        owners = owners_by_batch.get(batch_id, [])
        if synth_completed and owners:
            add("projection_owner_residue", f"{len(owners)} analysis_atomic_owners rows remain after completed synthesis", batch_id=batch_id)
        for owner in owners:
            o_mode = str(_val(owner, "mode", 2))
            o_job = str(_val(owner, "job_id", 0))
            alloc = alloc_by_mode.get(o_mode)
            if alloc is None or str(_val(alloc, "owner_token", 5)) != str(_val(owner, "owner_token", 3)):
                add("projection_owner_mismatch", "analysis_atomic_owners token differs from authority", batch_id=batch_id, job_id=o_job, mode=o_mode)
        if synth_completed and (snapshot_id, coin) in runs_by_snapshot:
            modes_present = result_modes_by_snapshot.get((snapshot_id, coin), set())
            if not set(ANGLE_MODES) <= modes_present or "multi_angle" not in modes_present:
                add("projection_missing_synthesis", "completed synthesis lacks 5 angle results or multi_angle result", batch_id=batch_id)

    # 4. Orphan projection batches / queue residue.
    for orphan_id in sorted(set(proj_by_batch) - authority_ids):
        if effective_batch_ids and orphan_id not in effective_batch_ids:
            continue
        add("orphan_projection_batch", "projection jobs reference a batch absent from authority", batch_id=orphan_id)
    for batch_id, rows in queue_by_batch.items():
        if effective_batch_ids and batch_id not in effective_batch_ids:
            continue
        for row in rows:
            q_state = str(_val(row, "state", 2))
            updated_at = float(_val(row, "updated_at", 3) or 0)
            has_projection = len(proj_by_batch.get(batch_id, [])) == 5
            if q_state == "admitted" and has_projection:
                add("projection_queue_residue", "admitted batch already materialized but queue row remains", batch_id=batch_id)
            elif q_state == "pending_authority" and batch_id in authority_ids:
                add("projection_queue_residue", "authority batch exists but queue row still pending_authority", batch_id=batch_id)
            elif q_state == "pending_authority" and updated_at <= cutoff:
                add("dangling_pre_reserved", "projection queue stuck in pending_authority past stale cutoff", batch_id=batch_id)

    # 5. Dangling formal pre-reserved / accounting receipts / legacy processing requests.
    formal_jobs_seen: dict[str, str] = {}
    for row in formal_queue:
        op_id = str(_val(row, "operation_id", 0))
        job_id = str(_val(row, "job_id", 1))
        state = str(_val(row, "state", 2))
        expires_at = _val(row, "claim_expires_at", 3)
        created_at = float(_val(row, "created_at", 4) or 0)
        updated_at = float(_val(row, "updated_at", 5) or 0)
        if job_id in formal_jobs_seen and formal_jobs_seen[job_id] != op_id:
            add("duplicate_formal_job_admission", "formal job_id bound to multiple operations", job_id=job_id)
        formal_jobs_seen[job_id] = op_id
        if state == "pending_authority" and created_at <= cutoff:
            add("dangling_pre_reserved", f"formal operation stuck in pending_authority (operation_ref={op_id[:11]}…)")
        elif state in {"claiming", "collecting"} and (
            (expires_at is not None and float(expires_at) <= current_time)
            or updated_at <= cutoff
        ):
            add("dangling_pre_reserved", f"formal operation lease expired in {state} (operation_ref={op_id[:11]}…)", job_id=job_id)
        elif state == "execution_uncertain":
            add("uncertain_formal_execution", "formal operation in execution_uncertain state", job_id=job_id)

    formal_calls_count = Counter(str(_val(c, "job_id", 1)) for c in formal_calls)
    for receipt in formal_receipts:
        job_id = str(_val(receipt, "job_id", 0))
        state = str(_val(receipt, "state", 6))
        updated_at = float(_val(receipt, "updated_at", 7) or 0)
        call_count = int(_val(receipt, "call_count", 5) or 0)
        if state == "collecting" and updated_at <= cutoff:
            add("dangling_pre_reserved", "formal accounting receipt stuck in collecting", job_id=job_id)
        if call_count != formal_calls_count.get(job_id, 0):
            add("formal_accounting_cardinality_mismatch", f"call_count={call_count} actual_calls={formal_calls_count.get(job_id, 0)}", job_id=job_id)

    for req in multi_requests:
        if str(_val(req, "state", 3)) == "processing" and float(_val(req, "expires_at", 6) or 0) <= current_time:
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
        "mutations_performed": 0,
        "sanitization": (
            "Only pseudonymous batch_id/job_id/mode and difference codes are emitted; "
            "caller/key hashes, owner tokens, questions, payloads and ledger receipts are excluded."
        ),
        "summary": {
            "batches_checked": len(batches),
            "in_flight_batches": in_flight,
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
