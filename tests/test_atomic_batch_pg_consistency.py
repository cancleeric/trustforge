"""Offline unit tests for #1171 Gap 2 PostgreSQL atomic-batch consistency gate."""
from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
import json
import sqlite3

import pytest

from scripts import verify_atomic_batch_pg_consistency as cli
from trustforge import atomic_batch_preflight as preflight
from trustforge.atomic_batch_consistency import (
    ConsistencySchemaError,
    verify_consistency,
)
from trustforge.multi_angle_batch_store import ANGLE_MODES, _job_id

NOW = int(datetime(2026, 12, 11, 12, 0, tzinfo=UTC).timestamp())
DAY = "2026-12-11"
BATCH_ID = "ma-" + "a" * 24
SNAPSHOT_ID = "snap-btc-" + "b" * 16
CALLER_HASH = "c" * 64
KEY_HASH = "d" * 64
FINGERPRINT = "e" * 64

_SCHEMA_DDL = """
CREATE TABLE trustforge.atomic_batches(batch_id TEXT PRIMARY KEY, fingerprint TEXT, payload_json TEXT);
CREATE TABLE trustforge.atomic_requests(caller_hash TEXT, idempotency_key_hash TEXT, fingerprint TEXT, batch_id TEXT, state TEXT, PRIMARY KEY(caller_hash, idempotency_key_hash));
CREATE TABLE trustforge.atomic_jobs(job_id TEXT PRIMARY KEY, batch_id TEXT, mode TEXT, state TEXT, owner_token TEXT);
CREATE TABLE trustforge.atomic_allocations(batch_id TEXT, mode TEXT, job_id TEXT, amount_usd TEXT, state TEXT, owner_token TEXT, claim_extraction_slot TEXT, evidence_narrative_slot TEXT, claimed_at INTEGER, PRIMARY KEY(batch_id, mode));
CREATE TABLE trustforge.atomic_call_costs(job_id TEXT, slot TEXT, batch_id TEXT, mode TEXT, owner_token TEXT, accounting_token TEXT UNIQUE, ledger_receipt TEXT, actual_cost_usd TEXT, tokens_in INTEGER, tokens_out INTEGER, PRIMARY KEY(job_id, slot));
CREATE TABLE trustforge.atomic_job_outcomes(job_id TEXT PRIMARY KEY, batch_id TEXT, mode TEXT, state TEXT, actual_cost_usd TEXT, tokens_in INTEGER, tokens_out INTEGER, ledger_receipt TEXT);
CREATE TABLE trustforge.atomic_settlements(batch_id TEXT PRIMARY KEY, actual_cost_usd TEXT, released_usd TEXT, synthesis_claimed INTEGER);
CREATE TABLE trustforge.atomic_synthesis_claims(batch_id TEXT PRIMARY KEY, state TEXT, owner_token TEXT, claimed_at INTEGER, lease_epoch INTEGER);
CREATE TABLE trustforge.atomic_budget(day TEXT PRIMARY KEY, remaining_usd TEXT, reserved_total TEXT, config_version TEXT);
CREATE TABLE trustforge.analysis_snapshots(snapshot_id TEXT PRIMARY KEY, coin TEXT);
CREATE TABLE trustforge.analysis_jobs(job_id TEXT PRIMARY KEY, snapshot_id TEXT, coin TEXT, mode TEXT, question TEXT, state TEXT, atomic_batch_id TEXT, atomic_mode TEXT, formal_provider_operation_id TEXT, formal_reservation_id TEXT, updated_at REAL);
CREATE TABLE trustforge.analysis_atomic_projection_queue(batch_id TEXT PRIMARY KEY, request_json TEXT, snapshot_json TEXT, locale TEXT, state TEXT, result_json TEXT, updated_at REAL);
CREATE TABLE trustforge.analysis_atomic_owners(job_id TEXT PRIMARY KEY, batch_id TEXT, mode TEXT, owner_token TEXT, claimed_at REAL);
CREATE TABLE trustforge.analysis_atomic_terminal_failures(job_id TEXT PRIMARY KEY, terminal_state TEXT, finalized_at REAL);
CREATE TABLE trustforge.analysis_multi_angle_runs(snapshot_id TEXT, coin TEXT, submitted_at REAL, PRIMARY KEY(snapshot_id, coin));
CREATE TABLE trustforge.analysis_multi_angle_requests(caller_hash TEXT, idempotency_key_hash TEXT, payload_fingerprint TEXT, request_id TEXT, state TEXT, result_json TEXT, error_code TEXT, created_at REAL, updated_at REAL, expires_at REAL, PRIMARY KEY(caller_hash, idempotency_key_hash));
CREATE TABLE trustforge.formal_analysis_projection_queue(operation_id TEXT, job_id TEXT, namespace TEXT, scope_locator TEXT, state TEXT, claim_token TEXT, claim_expires_at REAL, created_at REAL, updated_at REAL, PRIMARY KEY(namespace, scope_locator, operation_id));
CREATE TABLE trustforge.formal_analysis_accounting_receipts(job_id TEXT PRIMARY KEY, provider_operation_id TEXT, reservation_id TEXT, actual_cost_micros INTEGER, call_count INTEGER, state TEXT, updated_at REAL);
CREATE TABLE trustforge.formal_analysis_accounting_calls(accounting_token TEXT PRIMARY KEY, job_id TEXT, actual_cost_micros INTEGER, created_at REAL);
CREATE TABLE trustforge.analysis_results(result_id TEXT PRIMARY KEY, job_id TEXT UNIQUE, snapshot_id TEXT, coin TEXT, mode TEXT, question TEXT, payload_json TEXT, published_at REAL);
CREATE TABLE trustforge.analysis_dead_letters(job_id TEXT PRIMARY KEY, failed_at REAL);
"""


class _SqlitePgCursor:
    def __init__(self, conn: "_SqlitePgConnection") -> None:
        self._conn = conn
        self.description = None
        self._rows: list = []

    def execute(self, sql: str, params=()) -> None:
        self._conn.executed.append(sql.strip())
        head = sql.lstrip().split(None, 1)[0].upper()
        if head not in {"SELECT", "BEGIN", "ROLLBACK"}:
            raise AssertionError(f"consistency gate attempted mutation: {sql}")
        if head in {"BEGIN", "ROLLBACK"}:
            self.description = None
            self._rows = []
            return
        if sql == preflight.SQL_IDENTITY:
            self.description = [("c",)]
            self._rows = [("trustforge_db", self._conn.role_name, self._conn.role_name)]
            return
        if sql == preflight.SQL_ROLE_ATTRIBUTES:
            self.description = [("c",)]
            self._rows = [("trustforge_app", False, False, False, False, False, False)]
            return
        if sql == preflight.SQL_SCHEMA:
            self.description = [("c",)]
            self._rows = [("trustforge", "trustforge_owner_role", True, False)]
            return
        if sql == preflight.SQL_TABLES:
            self.description = [("c",)]
            self._rows = []
            return
        if sql == preflight.SQL_TRANSACTION_STATE:
            self.description = [("c",)]
            self._rows = [("on", "repeatable read")]
            return
        translated = sql.replace("%s", "?").replace(
            "payload_json::jsonb ->> 'snapshot_id'",
            "json_extract(payload_json, '$.snapshot_id')",
        )
        cur = self._conn._db.execute(translated, tuple(params))
        self.description = cur.description
        self._rows = cur.fetchall()

    def fetchall(self) -> list:
        return self._rows

    def close(self) -> None:
        pass


class _SqlitePgConnection:
    """Test double executing standard-SQL consistency queries on in-memory SQLite."""

    def __init__(self) -> None:
        self._db = sqlite3.connect(":memory:")
        self._db.execute("ATTACH DATABASE ':memory:' AS trustforge")
        self._db.executescript(_SCHEMA_DDL)
        self.executed: list[str] = []
        self.role_name = "trustforge_app"
        self.closed = False

    def cursor(self) -> _SqlitePgCursor:
        return _SqlitePgCursor(self)

    def close(self) -> None:
        self.closed = True


def _seed_healthy_batch(conn: _SqlitePgConnection) -> None:
    db = conn._db
    payload = {
        "coin": "BTC",
        "snapshot_id": SNAPSHOT_ID,
        "day": DAY,
        "config_version": "v1",
        "batch_cost_usd": "0.50",
        "created_at": NOW - 3600,
    }
    db.execute("INSERT INTO trustforge.atomic_budget VALUES(?,?,?,?)", (DAY, "9.50", "0", "v1"))
    db.execute("INSERT INTO trustforge.atomic_requests VALUES(?,?,?,?,?)", (CALLER_HASH, KEY_HASH, FINGERPRINT, BATCH_ID, "active"))
    db.execute("INSERT INTO trustforge.atomic_batches VALUES(?,?,?)", (BATCH_ID, FINGERPRINT, json.dumps(payload)))
    db.execute("INSERT INTO trustforge.atomic_settlements VALUES(?,?,?,?)", (BATCH_ID, "0.40", "0.10", 1))
    db.execute("INSERT INTO trustforge.atomic_synthesis_claims VALUES(?,?,?,?,?)", (BATCH_ID, "completed", "synthesis-secret-token", NOW - 3500, 1))
    db.execute("INSERT INTO trustforge.analysis_snapshots VALUES(?,?)", (SNAPSHOT_ID, "BTC"))
    db.execute("INSERT INTO trustforge.analysis_multi_angle_runs VALUES(?,?,?)", (SNAPSHOT_ID, "BTC", NOW - 3600))
    for index, mode in enumerate(ANGLE_MODES):
        job_id = _job_id(BATCH_ID, mode)
        owner = f"owner-secret-{mode}"
        db.execute("INSERT INTO trustforge.atomic_jobs VALUES(?,?,?,?,?)", (job_id, BATCH_ID, mode, "completed", owner))
        db.execute(
            "INSERT INTO trustforge.atomic_allocations VALUES(?,?,?,?,?,?,?,?,?)",
            (BATCH_ID, mode, job_id, "0.10", "completed", owner, "consumed", "consumed", NOW - 3600),
        )
        for slot in ("claim_extraction", "evidence_narrative"):
            db.execute(
                "INSERT INTO trustforge.atomic_call_costs VALUES(?,?,?,?,?,?,?,?,?,?)",
                (job_id, slot, BATCH_ID, mode, owner, f"acct-{mode}-{slot}", f"receipt-secret-{mode}-{slot}", "0.04", 10, 5),
            )
        db.execute(
            "INSERT INTO trustforge.atomic_job_outcomes VALUES(?,?,?,?,?,?,?,?)",
            (job_id, BATCH_ID, mode, "completed", "0.08", 20, 10, "ledger-secret"),
        )
        db.execute(
            "INSERT INTO trustforge.analysis_jobs(job_id,snapshot_id,coin,mode,question,state,atomic_batch_id,atomic_mode,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (job_id, SNAPSHOT_ID, "BTC", mode, f"敏感問題 {mode}", "completed", BATCH_ID, mode, NOW - 3510 + index),
        )
        db.execute(
            "INSERT INTO trustforge.analysis_results VALUES(?,?,?,?,?,?,?,?)",
            (f"result-{job_id}", job_id, SNAPSHOT_ID, "BTC", mode, f"敏感問題 {mode}", '{"secret_payload": true}', NOW - 3510 + index),
        )
    db.execute(
        "INSERT INTO trustforge.analysis_results VALUES(?,?,?,?,?,?,?,?)",
        (f"result-ma-{SNAPSHOT_ID}", f"ma-{SNAPSHOT_ID}", SNAPSHOT_ID, "BTC", "multi_angle", "五角度綜合評估", '{"secret_synthesis": true}', NOW - 3500),
    )
    db.commit()


@pytest.fixture()
def pg() -> _SqlitePgConnection:
    conn = _SqlitePgConnection()
    _seed_healthy_batch(conn)
    yield conn
    conn._db.close()


def _codes(report: dict) -> set[str]:
    return {f["code"] for f in report["findings"]}


def test_healthy_five_job_batch_is_consistent_and_read_only(pg):
    report = verify_consistency(pg, now=NOW)
    assert report["status"] == "ok"
    assert report["findings"] == []
    assert report["mutations_performed"] == 0
    assert report["summary"]["batches_checked"] == 1
    assert "ROLLBACK" in pg.executed
    assert all(sql.split()[0].upper() in {"SELECT", "BEGIN", "ROLLBACK"} for sql in pg.executed)


def test_missing_authority_job_fails(pg):
    job_id = _job_id(BATCH_ID, "news")
    pg._db.execute("DELETE FROM trustforge.atomic_jobs WHERE job_id=?", (job_id,))
    pg._db.execute("DELETE FROM trustforge.atomic_allocations WHERE job_id=?", (job_id,))
    report = verify_consistency(pg, now=NOW)
    assert report["status"] == "inconsistent"
    assert "missing_job" in _codes(report)
    assert "allocation_cardinality_mismatch" in _codes(report)


def test_duplicate_authority_job_fails(pg):
    pg._db.execute(
        "INSERT INTO trustforge.atomic_jobs VALUES(?,?,?,?,?)",
        ("f" * 32, BATCH_ID, "risk", "completed", "owner-secret-risk"),
    )
    report = verify_consistency(pg, now=NOW)
    assert "duplicate_job" in _codes(report)


def test_duplicate_admission_fails(pg):
    pg._db.execute(
        "INSERT INTO trustforge.atomic_requests VALUES(?,?,?,?,?)",
        ("9" * 64, "8" * 64, FINGERPRINT, BATCH_ID, "active"),
    )
    report = verify_consistency(pg, now=NOW)
    assert "duplicate_admission" in _codes(report)


def test_nonzero_reserved_total_fails(pg):
    pg._db.execute("UPDATE trustforge.atomic_budget SET reserved_total='0.50' WHERE day=?", (DAY,))
    report = verify_consistency(pg, now=NOW)
    assert "nonzero_reserved_total" in _codes(report)


def test_consumed_slot_without_receipt_is_uncertain(pg):
    pg._db.execute(
        "DELETE FROM trustforge.atomic_call_costs WHERE job_id=? AND slot='claim_extraction'",
        (_job_id(BATCH_ID, "catalyst"),),
    )
    report = verify_consistency(pg, now=NOW)
    assert "consumed_slot_missing_receipt" in _codes(report)
    assert "terminal_job_missing_receipt" in _codes(report)


def test_dangling_formal_pre_reserved_fails(pg):
    pg._db.execute(
        "INSERT INTO trustforge.formal_analysis_projection_queue VALUES(?,?,?,?,?,?,?,?,?)",
        ("op_" + "1" * 32, "formal-job-1", "ns", "a" * 64, "pending_authority", None, None, NOW - 7200, NOW - 7200),
    )
    report = verify_consistency(pg, now=NOW)
    assert "dangling_pre_reserved" in _codes(report)


def test_projection_state_divergence_fails(pg):
    pg._db.execute(
        "UPDATE trustforge.analysis_jobs SET state='queued' WHERE job_id=?",
        (_job_id(BATCH_ID, "sentiment"),),
    )
    report = verify_consistency(pg, now=NOW)
    assert "projection_state_divergence" in _codes(report)


def test_projection_missing_job_and_missing_synthesis_fail(pg):
    pg._db.execute("DELETE FROM trustforge.analysis_jobs WHERE job_id=?", (_job_id(BATCH_ID, "risk"),))
    pg._db.execute("DELETE FROM trustforge.analysis_results WHERE mode='multi_angle'")
    report = verify_consistency(pg, now=NOW)
    assert "projection_missing_job" in _codes(report)
    assert "projection_missing_synthesis" in _codes(report)


def test_projection_owner_mismatch_and_queue_residue_fail(pg):
    pg._db.execute(
        "INSERT INTO trustforge.analysis_atomic_owners VALUES(?,?,?,?,?)",
        (_job_id(BATCH_ID, "risk"), BATCH_ID, "risk", "wrong-owner", NOW - 100),
    )
    pg._db.execute(
        "INSERT INTO trustforge.analysis_atomic_projection_queue(batch_id,locale,state,updated_at) VALUES(?,?,?,?)",
        (BATCH_ID, "zh-Hant", "admitted", NOW - 3600),
    )
    report = verify_consistency(pg, now=NOW)
    assert "projection_owner_residue" in _codes(report)
    assert "projection_queue_residue" in _codes(report)


def test_batch_and_snapshot_filters(pg):
    missing_batch = verify_consistency(pg, batch_ids=["ma-missing"], now=NOW)
    assert missing_batch["status"] == "inconsistent"
    assert "batch_not_found" in _codes(missing_batch)
    assert verify_consistency(pg, snapshot_ids=[SNAPSHOT_ID], now=NOW)["status"] == "ok"
    missing_snap = verify_consistency(pg, snapshot_ids=["snap-other"], now=NOW)
    assert missing_snap["status"] == "inconsistent"
    assert "snapshot_not_found" in _codes(missing_snap)
    assert missing_snap["summary"]["batches_checked"] == 0


def test_missing_table_fails_closed(pg):
    pg._db.execute("DROP TABLE trustforge.atomic_settlements")
    with pytest.raises(ConsistencySchemaError, match="atomic_settlements"):
        verify_consistency(pg, now=NOW)


def test_report_never_leaks_payloads_tokens_or_questions(pg):
    pg._db.execute("UPDATE trustforge.analysis_jobs SET state='queued'")
    pg._db.execute(
        "INSERT INTO trustforge.analysis_atomic_projection_queue(batch_id,request_json,snapshot_json,locale,state,result_json,updated_at) VALUES(?,?,?,?,?,?,?)",
        (BATCH_ID, '{"caller_hash": "' + CALLER_HASH + '"}', '{"docs": "机密文件"}', "zh-Hant", "admitted", None, NOW),
    )
    report = verify_consistency(pg, now=NOW)
    serialized = json.dumps(report, ensure_ascii=False)
    for forbidden in (
        CALLER_HASH, KEY_HASH, "owner-secret", "synthesis-secret", "receipt-secret",
        "ledger-secret", "敏感問題", "机密文件", "secret_payload", "secret_synthesis",
    ):
        assert forbidden not in serialized


def test_cli_exit_codes_and_identity_guard(pg, capsys):
    assert cli.main([], connect_factory=lambda: pg) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"

    pg._db.execute("UPDATE trustforge.atomic_budget SET reserved_total='1.00' WHERE day=?", (DAY,))
    assert cli.main(["--batch-id", BATCH_ID], connect_factory=lambda: pg) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "inconsistent"

    pg._db.execute("DROP TABLE trustforge.atomic_jobs")
    assert cli.main([], connect_factory=lambda: pg) == 2
    assert json.loads(capsys.readouterr().out)["error_type"] == "missing_schema"

    pg2 = _SqlitePgConnection()
    pg2.role_name = "postgres"
    assert cli.main([], connect_factory=lambda: pg2) == 2
    assert json.loads(capsys.readouterr().out)["error_type"] == "identity"


def test_cli_validation_rejects_bad_thresholds(capsys):
    assert cli.main(["--stale-seconds", "0"]) == 2
    assert cli.main(["--limit", "0"]) == 2
    capsys.readouterr()


def test_decimal_batch_cost_sums_exactly(pg):
    # 0.1 + 0.2 style float drift must never produce false positives.
    assert Decimal("0.10") * 5 == Decimal("0.50")
    assert verify_consistency(pg, now=NOW)["status"] == "ok"


def test_snapshot_filter_with_zero_projection_jobs_reports_missing_job(pg):
    pg._db.execute("DELETE FROM trustforge.analysis_jobs WHERE atomic_batch_id=?", (BATCH_ID,))
    report = verify_consistency(pg, snapshot_ids=[SNAPSHOT_ID], now=NOW)
    assert report["status"] == "inconsistent"
    assert "projection_missing_job" in _codes(report)


def test_scoped_check_skips_global_scans_and_filters_child_tables(pg):
    pg._db.execute(
        "INSERT INTO trustforge.formal_analysis_projection_queue VALUES(?,?,?,?,?,?,?,?,?)",
        ("op_" + "2" * 32, "unrelated-formal-job", "ns", "a" * 64, "pending_authority", None, None, NOW - 9000, NOW - 9000),
    )
    pg._db.execute(
        "INSERT INTO trustforge.analysis_multi_angle_requests VALUES(?,?,?,?,?,?,?,?,?,?)",
        ("1" * 64, "2" * 64, "3" * 64, "req-old", "processing", None, None, NOW - 9000, NOW - 9000, NOW - 10),
    )
    assert verify_consistency(pg, now=NOW)["status"] == "inconsistent"
    pg.executed.clear()
    scoped = verify_consistency(pg, batch_ids=[BATCH_ID], now=NOW)
    assert scoped["status"] == "ok"
    for select_sql in pg.executed:
        if "FROM trustforge.analysis_results" in select_sql:
            assert "WHERE snapshot_id IN" in select_sql
        if "FROM trustforge.analysis_dead_letters" in select_sql:
            assert "WHERE job_id IN" in select_sql
    assert not any("formal_analysis_" in s or "analysis_multi_angle_requests" in s for s in pg.executed)


def test_projection_ahead_of_authority_respects_stale_grace(pg):
    pg._db.execute("UPDATE trustforge.atomic_jobs SET state='claimed' WHERE mode='risk'")
    pg._db.execute("UPDATE trustforge.analysis_jobs SET updated_at=? WHERE mode='risk'", (NOW - 5,))
    fresh = verify_consistency(pg, now=NOW)
    assert "projection_state_divergence" not in _codes(fresh)
    assert fresh["summary"]["pending_terminal_sync"] == 1

    pg._db.execute("UPDATE trustforge.analysis_jobs SET updated_at=? WHERE mode='risk'", (NOW - 3600,))
    stale = verify_consistency(pg, now=NOW)
    assert "projection_state_divergence" in _codes(stale)


def test_authority_terminal_ahead_of_projection_alerts_immediately(pg):
    pg._db.execute("UPDATE trustforge.analysis_jobs SET state='queued', updated_at=? WHERE mode='news'", (NOW - 1,))
    report = verify_consistency(pg, now=NOW)
    assert "projection_state_divergence" in _codes(report)


def test_fresh_queue_residue_within_grace_is_not_flagged(pg):
    pg._db.execute(
        "INSERT INTO trustforge.analysis_atomic_projection_queue(batch_id,locale,state,updated_at) VALUES(?,?,?,?)",
        (BATCH_ID, "zh-Hant", "admitted", NOW - 5),
    )
    assert "projection_queue_residue" not in _codes(verify_consistency(pg, now=NOW))


def test_multi_angle_result_prevents_stale_synthesis_claim_false_positive(pg):
    pg._db.execute(
        "UPDATE trustforge.atomic_synthesis_claims SET state='claimed', claimed_at=? WHERE batch_id=?",
        (NOW - 7200, BATCH_ID),
    )
    assert "stale_synthesis_claim" not in _codes(verify_consistency(pg, now=NOW))
    pg._db.execute("DELETE FROM trustforge.analysis_results WHERE mode='multi_angle'")
    assert "stale_synthesis_claim" in _codes(verify_consistency(pg, now=NOW))


def test_failed_settled_batch_with_stale_owners_flags_residue(pg):
    # Failed/timeout batches legitimately retain analysis_atomic_owners forever
    # (_recover_atomic_terminals JOINs owners to drive settlement).
    pg._db.execute("UPDATE trustforge.atomic_jobs SET state='failed'")
    pg._db.execute("UPDATE trustforge.atomic_job_outcomes SET state='failed'")
    pg._db.execute("UPDATE trustforge.analysis_jobs SET state='failed'")
    pg._db.execute("UPDATE trustforge.atomic_settlements SET synthesis_claimed=0")
    pg._db.execute("DELETE FROM trustforge.atomic_synthesis_claims")
    pg._db.execute("DELETE FROM trustforge.analysis_results WHERE mode='multi_angle'")
    for mode in ANGLE_MODES:
        job_id = _job_id(BATCH_ID, mode)
        pg._db.execute("INSERT INTO trustforge.analysis_dead_letters VALUES(?,?)", (job_id, NOW - 3500))
        pg._db.execute(
            "INSERT INTO trustforge.analysis_atomic_owners VALUES(?,?,?,?,?)",
            (job_id, BATCH_ID, mode, f"owner-secret-{mode}", NOW - 3600),
        )
    failed = verify_consistency(pg, now=NOW)
    assert "projection_owner_residue" not in _codes(failed)
    assert failed["status"] == "ok"

    # Completed synthesis MUST clean up owners; leaving them past cutoff is residue.
    pg._db.execute("UPDATE trustforge.atomic_jobs SET state='completed'")
    pg._db.execute("UPDATE trustforge.atomic_job_outcomes SET state='completed'")
    pg._db.execute("UPDATE trustforge.analysis_jobs SET state='completed'")
    pg._db.execute("UPDATE trustforge.atomic_settlements SET synthesis_claimed=1")
    pg._db.execute("DELETE FROM trustforge.analysis_dead_letters")
    pg._db.execute(
        "INSERT INTO trustforge.atomic_synthesis_claims VALUES(?,?,?,?,?)",
        (BATCH_ID, "completed", "synthesis-secret-token", NOW - 3500, 1),
    )
    pg._db.execute(
        "INSERT INTO trustforge.analysis_results VALUES(?,?,?,?,?,?,?,?)",
        (f"result-ma-{SNAPSHOT_ID}", f"ma-{SNAPSHOT_ID}", SNAPSHOT_ID, "BTC", "multi_angle", "五角度綜合評估", "{}", NOW - 3500),
    )
    completed = verify_consistency(pg, now=NOW)
    assert "projection_owner_residue" in _codes(completed)


def test_empty_db_and_absent_daily_budget_with_zero_expected_pass(pg):
    empty = _SqlitePgConnection()
    assert verify_consistency(empty, now=NOW)["status"] == "ok"
    empty._db.close()

    pg._db.execute("DELETE FROM trustforge.atomic_budget WHERE day=?", (DAY,))
    assert "missing_daily_budget" not in _codes(verify_consistency(pg, now=NOW))
    pg._db.execute(
        "INSERT INTO trustforge.atomic_batches VALUES(?,?,?)",
        ("ma-" + "7" * 24, FINGERPRINT, json.dumps({
            "coin": "BTC", "snapshot_id": "snap-x", "day": DAY,
            "config_version": "v1", "batch_cost_usd": "0.50", "created_at": NOW - 10,
        })),
    )
    assert "missing_daily_budget" in _codes(verify_consistency(pg, now=NOW))


def test_jsonb_dict_payload_and_budget_conservation(pg):
    row = pg._db.execute("SELECT payload_json FROM trustforge.atomic_batches WHERE batch_id=?", (BATCH_ID,)).fetchone()
    payload_dict = json.loads(row[0])

    class _JsonbCursor(_SqlitePgCursor):
        def fetchall(self):
            rows = super().fetchall()
            if getattr(self, "_is_batches", False):
                return [
                    dict(r, payload_json=payload_dict) if isinstance(r, dict)
                    else (r[0], r[1], payload_dict)
                    for r in rows
                ]
            return rows

    original_execute = _JsonbCursor.execute

    def _tracking_execute(self, sql, params=()):
        self._is_batches = sql.startswith("SELECT batch_id, fingerprint, payload_json FROM trustforge.atomic_batches")
        original_execute(self, sql, params)

    _JsonbCursor.execute = _tracking_execute
    original_cursor = pg.cursor
    pg.cursor = lambda: _JsonbCursor(pg)
    try:
        assert verify_consistency(pg, now=NOW, daily_budget_usd=Decimal("10.00"))["status"] == "ok"
        violation = verify_consistency(pg, now=NOW, daily_budget_usd=Decimal("9.89"))
        assert "budget_conservation_violation" in _codes(violation)
    finally:
        pg.cursor = original_cursor


def test_forged_multi_angle_mode_receipt_rejected(pg):
    forged_job = _job_id(BATCH_ID, "multi_angle")
    pg._db.execute(
        "UPDATE trustforge.atomic_call_costs SET job_id=?, mode='multi_angle' WHERE job_id=? AND slot='claim_extraction'",
        (forged_job, _job_id(BATCH_ID, "risk")),
    )
    report = verify_consistency(pg, now=NOW)
    assert "call_receipt_identity_mismatch" in _codes(report)


def test_sqlstate_error_classification_distinguishes_column_from_table(pg):
    class _Diag:
        table_name = "atomic_jobs"
        column_name = "atomic_batch_id"

    class _PgError(Exception):
        def __init__(self, sqlstate):
            super().__init__("db error")
            self.sqlstate = sqlstate
            self.diag = _Diag()

    class _ErrCursor:
        def __init__(self, sqlstate):
            self.sqlstate = sqlstate
            self._inner = _SqlitePgCursor(pg)
            self.description = None

        def execute(self, sql, params=()):
            if sql.startswith("SELECT batch_id, fingerprint, payload_json FROM trustforge.atomic_batches"):
                raise _PgError(self.sqlstate)
            self._inner.execute(sql, params)
            self.description = self._inner.description

        def fetchall(self):
            return self._inner.fetchall()

        def close(self):
            self._inner.close()

    pg.cursor = lambda: _ErrCursor("42703")
    with pytest.raises(ConsistencySchemaError, match="missing required column atomic_batch_id"):
        verify_consistency(pg, now=NOW)

    pg.cursor = lambda: _ErrCursor("42P01")
    with pytest.raises(ConsistencySchemaError, match="missing required table trustforge.atomic_jobs"):
        verify_consistency(pg, now=NOW)


def test_mutually_exclusive_filters_and_cli_validation(pg, capsys):
    with pytest.raises(ValueError, match="mutually exclusive"):
        verify_consistency(pg, batch_ids=[BATCH_ID], snapshot_ids=[SNAPSHOT_ID], now=NOW)
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["--batch-id", BATCH_ID, "--snapshot-id", SNAPSHOT_ID], connect_factory=lambda: pg)
    assert exc_info.value.code == 2
    capsys.readouterr()
    assert cli.main(["--daily-budget-usd", "not-a-number"], connect_factory=lambda: pg) == 2
    capsys.readouterr()


def test_run_analysis_flow_reconcile_once_invokes_recovery(monkeypatch, capsys):
    from scripts import run_analysis_flow

    calls = []

    class _Flow:
        def __init__(self, *args, **kwargs):
            calls.append("init")

        def start(self):
            calls.append("start")

        def reconcile_runtime(self):
            calls.append("reconcile_runtime")
            return {"atomic_projections": 1}

        def adopt_pending(self):
            calls.append("adopt_pending")

        def reap_stale_running(self):
            calls.append("reap_stale_running")

        def adopt_due_retries(self):
            calls.append("adopt_due_retries")

        def drain_status(self):
            return {
                "pending_jobs": 0, "retry_queued": 0, "unfinished_tasks": 0,
                "live_timers": 0, "next_retry_at": None,
            }

        def join(self, timeout=None):
            calls.append("join")
            return True

        def stop(self):
            calls.append("stop")

        def enqueue_matrix(self, *_args):
            raise AssertionError("reconcile-once must not enqueue scheduled matrices")

    monkeypatch.setattr(run_analysis_flow, "AnalysisFlow", _Flow)
    monkeypatch.delenv("TRUSTFORGE_SHARED_ANALYSIS_DB_PATH", raising=False)
    monkeypatch.delenv("TRUSTFORGE_FORMAL_RUN_SQLITE_PATH", raising=False)
    monkeypatch.delenv("TRUSTFORGE_FORMAL_RUN_DYNAMODB_TABLE", raising=False)
    monkeypatch.setattr("sys.argv", ["run_analysis_flow.py", "--reconcile-once"])
    assert run_analysis_flow.main() == 0
    assert calls == [
        "init", "start", "reconcile_runtime", "adopt_pending",
        "reap_stale_running", "adopt_due_retries", "join",
        "reconcile_runtime", "adopt_due_retries", "join", "stop",
    ]
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["repaired"]["atomic_projections"] == 2


def test_active_synthesis_lease_with_owners_is_not_flagged(pg):
    pg._db.execute(
        "UPDATE trustforge.atomic_synthesis_claims SET state='claimed', claimed_at=? WHERE batch_id=?",
        (NOW - 30, BATCH_ID),
    )
    pg._db.execute("DELETE FROM trustforge.analysis_results WHERE mode='multi_angle'")
    report = verify_consistency(pg, now=NOW)
    assert "projection_owner_residue" not in _codes(report)
    assert "stale_synthesis_claim" not in _codes(report)
    assert report["status"] == "ok"


def test_settled_available_synthesis_without_result_past_cutoff_fails(pg):
    pg._db.execute(
        "UPDATE trustforge.atomic_synthesis_claims SET state='available', owner_token=NULL, claimed_at=NULL WHERE batch_id=?",
        (BATCH_ID,),
    )
    pg._db.execute("DELETE FROM trustforge.analysis_results WHERE mode='multi_angle'")
    for mode in ANGLE_MODES:
        pg._db.execute(
            "INSERT INTO trustforge.analysis_atomic_owners VALUES(?,?,?,?,?)",
            (_job_id(BATCH_ID, mode), BATCH_ID, mode, f"owner-secret-{mode}", NOW - 3600),
        )
    stale = verify_consistency(pg, now=NOW)
    assert "stale_synthesis_claim" in _codes(stale)
    assert "projection_owner_residue" in _codes(stale)
    assert stale["status"] == "inconsistent"

    pg._db.execute("UPDATE trustforge.analysis_jobs SET updated_at=? WHERE atomic_batch_id=?", (NOW - 5, BATCH_ID))
    fresh = verify_consistency(pg, now=NOW)
    assert "stale_synthesis_claim" not in _codes(fresh)


def test_unscoped_child_queries_restrict_to_atomic_projection(pg):
    assert verify_consistency(pg, now=NOW)["status"] == "ok"
    child_sql = [
        s for s in pg.executed
        if any(t in s for t in (
            "FROM trustforge.analysis_results",
            "FROM trustforge.analysis_dead_letters",
            "FROM trustforge.analysis_atomic_terminal_failures",
            "FROM trustforge.analysis_multi_angle_runs",
        ))
    ]
    assert len(child_sql) == 4
    assert all("atomic_batch_id IS NOT NULL" in s for s in child_sql)
    assert any("state <> 'completed'" in s for s in pg.executed)
    assert any("state <> 'final'" in s for s in pg.executed)
    assert any("analysis_multi_angle_requests WHERE state = 'processing'" in s for s in pg.executed)


def test_reconcile_once_drains_short_delayed_retry_without_residue(tmp_path, monkeypatch, capsys):
    from scripts import run_analysis_flow
    from trustforge.analysis_flow import AnalysisFlow
    from trustforge.ingestion.base import Document

    db_path = tmp_path / "retry-flow.sqlite3"
    docs = [Document(id="d1", source="test", kind="news", text="BTC trust", meta={})]
    monkeypatch.setattr("trustforge.analysis_flow.collect", lambda *a, **kw: docs)
    setup = AnalysisFlow(db_path)
    snapshot = setup.create_snapshot("BTC")
    job_id = setup.enqueue_job(snapshot, "risk", "BTC retry drain")
    setup.close()

    original = AnalysisFlow._stage_claim_extraction
    attempts = {"count": 0}

    def _flaky_claim(self, package):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("transient provider timeout")
        return original(self, package)

    monkeypatch.setattr(AnalysisFlow, "_stage_claim_extraction", _flaky_claim)
    monkeypatch.setenv("TRUSTFORGE_SHARED_ANALYSIS_DB_PATH", str(db_path))
    monkeypatch.delenv("TRUSTFORGE_FORMAL_RUN_SQLITE_PATH", raising=False)
    monkeypatch.delenv("TRUSTFORGE_FORMAL_RUN_DYNAMODB_TABLE", raising=False)
    monkeypatch.setattr("trustforge.web._bedrock_allowed", lambda: False)
    monkeypatch.setattr("sys.argv", [
        "run_analysis_flow.py", "--reconcile-once", "--reconcile-timeout-seconds", "15",
    ])
    assert run_analysis_flow.main() == 0
    assert attempts["count"] == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"

    check = AnalysisFlow(db_path, readonly=True)
    try:
        assert check._conn().execute("SELECT count(*) FROM analysis_retry_queue").fetchone()[0] == 0
        assert check._conn().execute("SELECT state FROM analysis_jobs WHERE job_id=?", (job_id,)).fetchone()[0] == "completed"
    finally:
        check.close()


def test_reconcile_once_calls_formal_worker_run_once(monkeypatch, capsys):
    from scripts import run_analysis_flow

    class _Flow:
        def __init__(self, *a, **kw):
            pass

        def start(self):
            pass

        def reconcile_runtime(self):
            return {}

        def adopt_pending(self):
            pass

        def reap_stale_running(self):
            pass

        def adopt_due_retries(self):
            pass

        def drain_status(self):
            return {"pending_jobs": 0, "retry_queued": 0, "unfinished_tasks": 0, "live_timers": 0, "next_retry_at": None}

        def join(self, timeout=None):
            return True

        def stop(self):
            pass

    formal_calls = []

    class _Formal:
        def reconcile_staged(self):
            formal_calls.append("reconcile_staged")

        def run_once(self):
            formal_calls.append("run_once")
            return "idle" if formal_calls.count("run_once") > 1 else "completed"

    monkeypatch.setattr(run_analysis_flow, "AnalysisFlow", _Flow)
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_SQLITE_PATH", "/tmp/formal-test.db")
    monkeypatch.setattr("trustforge.formal_run_runtime.formal_run_worker", lambda flow: _Formal())
    monkeypatch.setattr("sys.argv", ["run_analysis_flow.py", "--reconcile-once"])
    assert run_analysis_flow.main() == 0
    assert formal_calls == ["reconcile_staged", "run_once", "run_once"]
    assert json.loads(capsys.readouterr().out)["formal_processed"] == 1


def test_reconcile_once_timeout_and_backfill_mutex(monkeypatch, capsys):
    from scripts import run_analysis_flow

    class _StuckFlow:
        def __init__(self, *a, **kw):
            pass

        def start(self):
            pass

        def reconcile_runtime(self):
            return {}

        def adopt_pending(self):
            pass

        def reap_stale_running(self):
            pass

        def adopt_due_retries(self):
            pass

        def drain_status(self):
            return {"pending_jobs": 1, "retry_queued": 1, "unfinished_tasks": 0, "live_timers": 1, "next_retry_at": None}

        def join(self, timeout=None):
            return False

        def stop(self):
            pass

    monkeypatch.setattr(run_analysis_flow, "AnalysisFlow", _StuckFlow)
    monkeypatch.delenv("TRUSTFORGE_FORMAL_RUN_SQLITE_PATH", raising=False)
    monkeypatch.delenv("TRUSTFORGE_FORMAL_RUN_DYNAMODB_TABLE", raising=False)
    monkeypatch.setattr("sys.argv", [
        "run_analysis_flow.py", "--reconcile-once", "--reconcile-timeout-seconds", "0.1",
    ])
    assert run_analysis_flow.main() == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "incomplete"
    assert payload["retry_queued"] == 1

    monkeypatch.setattr("sys.argv", ["run_analysis_flow.py", "--reconcile-once", "--backfill"])
    with pytest.raises(SystemExit) as exc_info:
        run_analysis_flow.main()
    assert exc_info.value.code == 2


def test_reconcile_once_slow_stage_exceeding_deadline_exits_1(tmp_path, monkeypatch, capsys):
    import threading
    import time as _time

    from scripts import run_analysis_flow
    from trustforge.analysis_flow import AnalysisFlow
    from trustforge.ingestion.base import Document

    db_path = tmp_path / "slow-flow.sqlite3"
    docs = [Document(id="d1", source="test", kind="news", text="BTC slow", meta={})]
    monkeypatch.setattr("trustforge.analysis_flow.collect", lambda *a, **kw: docs)
    setup = AnalysisFlow(db_path)
    snapshot = setup.create_snapshot("BTC")
    setup.enqueue_job(snapshot, "risk", "BTC slow stage")
    setup.close()

    original = AnalysisFlow._stage_claim_extraction
    release = threading.Event()

    def _slow_claim(self, package):
        release.wait(timeout=2.0)
        return original(self, package)

    monkeypatch.setattr(AnalysisFlow, "_stage_claim_extraction", _slow_claim)
    monkeypatch.setenv("TRUSTFORGE_SHARED_ANALYSIS_DB_PATH", str(db_path))
    monkeypatch.delenv("TRUSTFORGE_FORMAL_RUN_SQLITE_PATH", raising=False)
    monkeypatch.delenv("TRUSTFORGE_FORMAL_RUN_DYNAMODB_TABLE", raising=False)
    monkeypatch.setattr("trustforge.web._bedrock_allowed", lambda: False)
    monkeypatch.setattr("sys.argv", [
        "run_analysis_flow.py", "--reconcile-once", "--reconcile-timeout-seconds", "0.2",
    ])
    try:
        started = _time.monotonic()
        rc = run_analysis_flow.main()
        elapsed = _time.monotonic() - started
        assert rc == 1
        # join(timeout=0.2) stops at the deadline; stop() caps each thread join at 1s,
        # so total wall time stays well below the 2.0s blocked stage.
        assert elapsed < 1.5
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "incomplete"
        assert payload["pending_jobs"] + payload["unfinished_tasks"] >= 1
    finally:
        release.set()
        _time.sleep(0.2)


def test_worker_pre_try_db_error_still_calls_task_done_and_join_returns(tmp_path, monkeypatch):
    import sqlite3
    import subprocess
    import sys
    import time as _time

    from trustforge.analysis_flow import AnalysisFlow
    from trustforge.ingestion.base import Document

    db_path = tmp_path / "pret.db"
    docs = [Document(id="d1", source="test", kind="news", text="BTC pretry", meta={})]
    monkeypatch.setattr("trustforge.analysis_flow.collect", lambda *a, **kw: docs)
    monkeypatch.setattr("trustforge.web._bedrock_allowed", lambda: False)

    flow = AnalysisFlow(db_path)
    snapshot = flow.create_snapshot("BTC")
    job_id = flow.enqueue_job(snapshot, "risk", "BTC pre-try failure")
    original_append = AnalysisFlow._append_lineage
    injected = {"done": False}

    def _flaky_lineage(self, event_type, **kwargs):
        if event_type == "stage_started" and not injected["done"]:
            injected["done"] = True
            raise sqlite3.OperationalError("database is locked")
        return original_append(self, event_type, **kwargs)

    monkeypatch.setattr(AnalysisFlow, "_append_lineage", _flaky_lineage)
    try:
        flow.start()
        started = _time.monotonic()
        # Watchdog bound: pre-try DB failure must not leak unfinished_tasks.
        assert flow.join(timeout=4.0) is True
        assert _time.monotonic() - started < 4.0
        assert flow._queues["source_ingestion"].unfinished_tasks == 0
        # The same worker thread survives the 1s backoff retry to finish the job.
        retry_deadline = _time.monotonic() + 8.0
        row = None
        while _time.monotonic() < retry_deadline:
            flow.adopt_due_retries()
            assert flow.join(timeout=0.5) is True
            row = flow._conn().execute("SELECT state FROM analysis_jobs WHERE job_id=?", (job_id,)).fetchone()
            if row[0] in {"completed", "failed"}:
                break
            _time.sleep(0.1)
        assert row is not None and row[0] == "completed"
        assert injected["done"] is True
    finally:
        flow.stop()

    # Subprocess watchdog proof: a regression that drops task_done() cannot hang CI.
    probe_db = tmp_path / "watchdog.db"
    probe = (
        "import logging, sqlite3, threading; "
        "from trustforge.analysis_flow import AnalysisFlow; "
        f"f = AnalysisFlow({str(probe_db)!r}); "
        "f._conn().execute(\"INSERT INTO analysis_snapshots VALUES('s1','BTC',1.0,'r1','[]',0)\"); "
        "f.enqueue_job('s1', 'risk', 'q'); "
        "f._append_lineage = lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError('locked')); "
        "t = threading.Thread(target=f._worker, args=('source_ingestion',), daemon=True); "
        "t.start(); "
        "assert f.join(timeout=2.0) is True, 'join hung on leaked unfinished_tasks'; "
        "f._stop.set(); t.join(timeout=2.0); "
        "assert not t.is_alive(), 'worker hung'; "
        "assert f._queues['source_ingestion'].unfinished_tasks == 0; "
        "f.close(); print('watchdog-ok')"
    )
    completed = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True, text=True, timeout=10, check=True,
    )
    assert "watchdog-ok" in completed.stdout


def _wait_job_terminal(flow, job_id: str, timeout: float = 10.0) -> str:
    import time as _time

    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        flow.adopt_due_retries()
        flow.reconcile_runtime()
        flow.adopt_pending()
        assert flow.join(timeout=0.5) is True
        row = flow._conn().execute("SELECT state FROM analysis_jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is not None and row[0] in {"completed", "failed"}:
            return str(row[0])
        _time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not reach terminal state within {timeout}s")


def test_worker_checkpoint_running_one_shot_db_error_first_job_completes(tmp_path, monkeypatch):
    import sqlite3

    from trustforge.analysis_flow import AnalysisFlow
    from trustforge.ingestion.base import Document

    db_path = tmp_path / "first-job.db"
    docs = [Document(id="d1", source="test", kind="news", text="BTC first", meta={})]
    monkeypatch.setattr("trustforge.analysis_flow.collect", lambda *a, **kw: docs)
    monkeypatch.setattr("trustforge.web._bedrock_allowed", lambda: False)
    flow = AnalysisFlow(db_path)
    snapshot = flow.create_snapshot("BTC")
    job_id = flow.enqueue_job(snapshot, "risk", "BTC first job")
    original = AnalysisFlow._checkpoint
    injected = {"done": False}

    def _flaky_checkpoint(self, jid, stage, state, **kwargs):
        if state == "running" and not injected["done"]:
            injected["done"] = True
            raise sqlite3.OperationalError("database is locked")
        return original(self, jid, stage, state, **kwargs)

    monkeypatch.setattr(AnalysisFlow, "_checkpoint", _flaky_checkpoint)
    try:
        flow.start()
        assert flow.join(timeout=4.0) is True
        # First attempt failed before _job(); retry must still be durably queued.
        assert flow._conn().execute("SELECT count(*) FROM analysis_stage_attempts WHERE job_id=?", (job_id,)).fetchone()[0] >= 1
        assert flow._conn().execute("SELECT count(*) FROM analysis_retry_queue WHERE job_id=?", (job_id,)).fetchone()[0] == 1
        assert _wait_job_terminal(flow, job_id) == "completed"
    finally:
        flow.stop()


def test_worker_job_b_failure_lineage_never_reuses_job_a_snapshot(tmp_path, monkeypatch):
    import sqlite3
    import json as _json

    from trustforge.analysis_flow import AnalysisFlow
    from trustforge.ingestion.base import Document

    db_path = tmp_path / "two-jobs.db"
    docs = [Document(id="d1", source="test", kind="news", text="multi", meta={})]
    monkeypatch.setattr("trustforge.analysis_flow.collect", lambda *a, **kw: docs)
    monkeypatch.setattr("trustforge.web._bedrock_allowed", lambda: False)
    flow = AnalysisFlow(db_path)
    snap_a = flow.create_snapshot("BTC", query="job A")
    job_a = flow.enqueue_job(snap_a, "risk", "question A")
    original_job = AnalysisFlow._job
    target = {"job_b": None}

    def _flaky_job(self, jid):
        if jid == target["job_b"]:
            target["job_b"] = None  # one-shot failure on job B's _job() lookup
            raise sqlite3.OperationalError("database is locked")
        return original_job(self, jid)

    monkeypatch.setattr(AnalysisFlow, "_job", _flaky_job)
    try:
        flow.start()
        assert _wait_job_terminal(flow, job_a) == "completed"
        snap_b = flow.create_snapshot("ETH", query="job B")
        job_b = flow.enqueue_job(snap_b, "risk", "question B")
        target["job_b"] = job_b
        assert _wait_job_terminal(flow, job_b) == "completed"
        events = flow._conn().execute(
            "SELECT snapshot_id, metadata_json FROM analysis_lineage_events WHERE job_id=? AND event_type='stage_failed'",
            (job_b,),
        ).fetchall()
        assert len(events) == 1
        assert events[0]["snapshot_id"] == snap_b
        assert events[0]["snapshot_id"] != snap_a
        meta = _json.loads(events[0]["metadata_json"])
        assert meta["error_type"] == "OperationalError"
    finally:
        flow.stop()


def test_reconcile_once_recovers_orphan_when_retry_insert_fails(tmp_path, monkeypatch, capsys):
    import sqlite3

    from scripts import run_analysis_flow
    from trustforge.analysis_flow import AnalysisFlow
    from trustforge.ingestion.base import Document

    db_path = tmp_path / "orphan-retry.db"
    docs = [Document(id="d1", source="test", kind="news", text="BTC orphan", meta={})]
    monkeypatch.setattr("trustforge.analysis_flow.collect", lambda *a, **kw: docs)
    monkeypatch.setattr("trustforge.web._bedrock_allowed", lambda: False)
    setup = AnalysisFlow(db_path)
    snapshot = setup.create_snapshot("BTC")
    job_id = setup.enqueue_job(snapshot, "risk", "BTC orphan retry")
    setup.close()

    original_claim = AnalysisFlow._stage_claim_extraction
    original_conn = AnalysisFlow._conn
    state = {"stage_failed": False, "retry_insert_failed": False}

    def _flaky_claim(self, package):
        if not state["stage_failed"]:
            state["stage_failed"] = True
            raise RuntimeError("transient stage failure")
        return original_claim(self, package)

    class _ConnProxy:
        def __init__(self, raw):
            self._raw = raw

        def execute(self, sql, params=()):
            if (
                sql.lstrip().upper().startswith("INSERT INTO ANALYSIS_RETRY_QUEUE")
                and not state["retry_insert_failed"]
            ):
                state["retry_insert_failed"] = True
                raise sqlite3.OperationalError("database is locked")
            return self._raw.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._raw, name)

    def _proxied_conn(self):
        return _ConnProxy(original_conn(self))

    monkeypatch.setattr(AnalysisFlow, "_stage_claim_extraction", _flaky_claim)
    monkeypatch.setattr(AnalysisFlow, "_conn", _proxied_conn)
    monkeypatch.setenv("TRUSTFORGE_SHARED_ANALYSIS_DB_PATH", str(db_path))
    monkeypatch.delenv("TRUSTFORGE_FORMAL_RUN_SQLITE_PATH", raising=False)
    monkeypatch.delenv("TRUSTFORGE_FORMAL_RUN_DYNAMODB_TABLE", raising=False)
    monkeypatch.setattr("sys.argv", [
        "run_analysis_flow.py", "--reconcile-once", "--reconcile-timeout-seconds", "15",
    ])
    assert run_analysis_flow.main() == 0
    assert state["retry_insert_failed"] is True
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"

    monkeypatch.setattr(AnalysisFlow, "_conn", original_conn)
    check = AnalysisFlow(db_path, readonly=True)
    try:
        assert check._conn().execute("SELECT state FROM analysis_jobs WHERE job_id=?", (job_id,)).fetchone()[0] == "completed"
        assert check._conn().execute("SELECT count(*) FROM analysis_retry_queue").fetchone()[0] == 0
    finally:
        check.close()


def test_pg_thread_local_connection_reset_after_08006(monkeypatch, tmp_path):
    from trustforge.analysis_flow import AnalysisFlow

    class _PgErr(Exception):
        sqlstate = "08006"

    class _FakePgConn:
        def __init__(self, index):
            self.index = index
            self.closed = False
            self._in_txn = False

        def close(self):
            self.closed = True

    created = []

    def _connect():
        conn = _FakePgConn(len(created) + 1)
        created.append(conn)
        return conn

    monkeypatch.setattr("trustforge.pg_shim.connect_analysis_flow", _connect)
    flow = AnalysisFlow(tmp_path / "pg-fake.db", readonly=True)
    flow._pg = True
    first = flow._conn()
    assert first is created[0]
    assert flow._local.conn is first
    flow._reset_thread_connection(_PgErr("connection reset"))
    assert first.closed is True
    assert flow._local.conn is None
    assert first not in flow._connections
    second = flow._conn()
    assert second is created[1]
    assert second is not first
    assert first not in flow._connections
    flow.close()
    assert second.closed is True
