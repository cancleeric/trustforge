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
        translated = sql.replace("%s", "?")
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
        (BATCH_ID, "zh-Hant", "admitted", NOW - 100),
    )
    report = verify_consistency(pg, now=NOW)
    assert "projection_owner_residue" in _codes(report)
    assert "projection_queue_residue" in _codes(report)


def test_batch_and_snapshot_filters(pg):
    assert verify_consistency(pg, batch_ids=["ma-missing"], now=NOW)["status"] == "ok"
    assert verify_consistency(pg, snapshot_ids=[SNAPSHOT_ID], now=NOW)["status"] == "ok"
    missing_snap = verify_consistency(pg, snapshot_ids=["snap-other"], now=NOW)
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
