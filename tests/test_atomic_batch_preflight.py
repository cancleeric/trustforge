"""Offline unit tests for #1171 Gap 1 PostgreSQL atomic-batch preflight."""
from __future__ import annotations

import copy
import json

import pytest

from scripts import check_atomic_batch_pg_readiness as cli
from trustforge import atomic_batch_preflight as preflight


def _healthy_catalog() -> dict:
    tables = []
    columns = []
    indexes = []
    privileges = []
    for table, cols, uniques, non_uniques, privs in preflight._TABLE_SPECS:
        tables.append({"table_name": table, "owner_name": "trustforge_owner_role"})
        for col in cols:
            columns.append({
                "table_name": table,
                "column_name": col,
                "data_type": "jsonb" if (table, col) == ("atomic_batches", "payload_json") else "text",
            })
        for key in uniques:
            indexes.append({
                "table_name": table,
                "index_name": f"{table}_{'_'.join(key)}_key",
                "is_unique": True,
                "is_primary": True,
                "columns": list(key),
            })
        for idx_cols in non_uniques:
            indexes.append({
                "table_name": table,
                "index_name": f"idx_{table}_{'_'.join(idx_cols)}",
                "is_unique": False,
                "is_primary": False,
                "columns": list(idx_cols),
            })
        privileges.append({
            "table_name": table,
            "can_select": "SELECT" in privs,
            "can_insert": "INSERT" in privs,
            "can_update": "UPDATE" in privs,
            "can_delete": "DELETE" in privs,
            "can_truncate": "TRUNCATE" in privs,
            "can_references": "REFERENCES" in privs,
            "can_trigger": "TRIGGER" in privs,
        })
    triggers = [
        {
            "table_name": table,
            "trigger_name": trigger,
            "enabled": "O",
            "trigger_type": 0x03 | preflight._TRIGGER_EVENT_BITS[event],
            "function_name": func,
            "function_schema": "trustforge",
        }
        for table, trigger, event, func in preflight.REQUIRED_APPEND_ONLY_TRIGGERS
    ]
    return {
        "public_privileges": [],
        "sequences": [{
            "table_name": "cost_ledger",
            "sequence_name": "cost_ledger_sequence_seq",
            "has_usage": True,
            "has_update": False,
            "public_usage": False,
        }],
        "identity": [{
            "database_name": "trustforge_db",
            "current_user_name": "trustforge_app",
            "session_user_name": "trustforge_app",
        }],
        "role": [{
            "rolname": "trustforge_app",
            "rolsuper": False,
            "rolcreaterole": False,
            "rolcreatedb": False,
            "rolreplication": False,
            "rolbypassrls": False,
            "is_owner_member": False,
        }],
        "schema": [{
            "schema_name": "trustforge",
            "owner_name": "trustforge_owner_role",
            "has_usage": True,
            "can_create": False,
        }],
        "tables": tables,
        "columns": columns,
        "indexes": indexes,
        "privileges": privileges,
        "triggers": triggers,
    }


class _FakeCursor:
    def __init__(self, conn: "_FakePgConnection") -> None:
        self._conn = conn
        self.description = None
        self._rows: list = []

    def execute(self, sql: str, params=()) -> None:
        self._conn.executed.append(sql.strip())
        head = sql.lstrip().split(None, 1)[0].upper()
        if head not in {"SELECT", "BEGIN", "ROLLBACK"}:
            raise AssertionError(f"preflight attempted non-read-only SQL: {sql}")
        if head in {"BEGIN", "ROLLBACK"}:
            self.description = None
            self._rows = []
            return
        self.description = [("col",)]
        if sql == preflight.SQL_TRANSACTION_STATE:
            self._rows = [{
                "transaction_read_only": self._conn.tx_read_only,
                "transaction_isolation": self._conn.tx_isolation,
            }]
        elif sql == preflight.SQL_IDENTITY:
            self._rows = copy.deepcopy(self._conn.catalog["identity"])
        elif sql == preflight.SQL_ROLE_ATTRIBUTES:
            self._rows = copy.deepcopy(self._conn.catalog["role"])
        elif sql == preflight.SQL_SCHEMA:
            self._rows = copy.deepcopy(self._conn.catalog["schema"])
        elif sql == preflight.SQL_TABLES:
            self._rows = copy.deepcopy(self._conn.catalog["tables"])
        elif sql == preflight.SQL_COLUMNS:
            self._rows = copy.deepcopy(self._conn.catalog["columns"])
        elif sql == preflight.SQL_INDEXES:
            self._rows = copy.deepcopy(self._conn.catalog["indexes"])
        elif sql == preflight.SQL_TRIGGERS:
            self._rows = copy.deepcopy(self._conn.catalog["triggers"])
        elif sql == preflight.SQL_TABLE_PRIVILEGES:
            self._rows = copy.deepcopy(self._conn.catalog["privileges"])
        elif sql == preflight.SQL_PUBLIC_TABLE_PRIVILEGES:
            self._rows = copy.deepcopy(self._conn.catalog["public_privileges"])
        elif sql == preflight.SQL_SEQUENCE_PRIVILEGES:
            self._rows = copy.deepcopy(self._conn.catalog["sequences"])
        else:
            raise AssertionError(f"unexpected SQL in preflight: {sql}")

    def fetchall(self) -> list:
        return self._rows

    def close(self) -> None:
        pass


class _FakePgConnection:
    def __init__(self, catalog: dict) -> None:
        self.catalog = catalog
        self.executed: list[str] = []
        self.closed = False
        self.tx_read_only = "on"
        self.tx_isolation = "repeatable read"

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def close(self) -> None:
        self.closed = True


@pytest.fixture()
def pg_env() -> dict[str, str]:
    return {
        "ANALYSIS_BACKEND": "postgres",
        "COST_LEDGER_BACKEND": "postgres",
        "CACHE_BACKEND": "postgres",
    }


@pytest.mark.parametrize("exclusive", [None, "0", "1"])
def test_healthy_postgres_config_passes_without_authorizing_cutover(pg_env, exclusive):
    if exclusive is not None:
        pg_env["TRUSTFORGE_ATOMIC_BATCH_EXCLUSIVE"] = exclusive
    conn = _FakePgConnection(_healthy_catalog())
    report = preflight.run_preflight(env=pg_env, conn=conn)
    assert report["status"] == "ok"
    assert report["infrastructure_ready"] is True
    assert report["feature_enabled"] is (exclusive == "1")
    assert report["cutover_authorized"] is False
    assert report["failures"] == []
    assert conn.closed is False  # caller-injected connection stays caller-owned
    assert "ROLLBACK" in conn.executed
    assert all(
        sql.split()[0].upper() in {"SELECT", "BEGIN", "ROLLBACK"}
        for sql in conn.executed
    )
    owned = _FakePgConnection(_healthy_catalog())
    assert preflight.run_preflight(env=pg_env, connect_factory=lambda: owned)["status"] == "ok"
    assert owned.closed is True


@pytest.mark.parametrize("name", preflight.REQUIRED_POSTGRES_BACKENDS)
@pytest.mark.parametrize("value", [None, "", "sqlite", "json", "jsonl", "dynamodb"])
def test_non_postgres_or_unset_backends_fail_closed(pg_env, name, value):
    if value is None:
        pg_env.pop(name, None)
    else:
        pg_env[name] = value
    called = []
    report = preflight.run_preflight(
        env=pg_env, connect_factory=lambda: called.append(True)
    )
    assert report["status"] == "error"
    assert report["infrastructure_ready"] is False
    assert report["cutover_authorized"] is False
    codes = {f["code"] for f in report["failures"]}
    assert codes & {"backend_not_explicit", "backend_not_postgres"}
    assert called == []


def test_shared_sqlite_path_rejected_with_explicit_cloud_run_message(pg_env):
    pg_env["TRUSTFORGE_SHARED_ANALYSIS_DB_PATH"] = "/var/lib/trustforge/analysis.sqlite3"
    called = []
    report = preflight.run_preflight(
        env=pg_env, connect_factory=lambda: called.append(True)
    )
    assert report["infrastructure_ready"] is False
    failure = next(f for f in report["failures"] if f["code"] == "ephemeral_local_path_forbidden")
    assert "Cloud Run has no shared local disk" in failure["message"]
    assert "Cloud SQL PostgreSQL" in failure["message"]
    assert called == []


@pytest.mark.parametrize(
    "name", ["TRUSTFORGE_SQLITE_PATH", "TRUSTFORGE_FORMAL_RUN_SQLITE_PATH", "TRUSTFORGE_ATOMIC_BATCH_TABLE"]
)
def test_other_local_sqlite_and_retired_aws_envs_rejected(pg_env, name):
    pg_env[name] = "/tmp/local.db" if "SQLITE" in name else "trustforge-atomic"
    report = preflight.run_preflight(env=pg_env, conn=_FakePgConnection(_healthy_catalog()))
    assert report["infrastructure_ready"] is False


@pytest.mark.parametrize("database", ["postgres", "squid_staging", ""])
def test_wrong_database_fails_closed(pg_env, database):
    catalog = _healthy_catalog()
    catalog["identity"][0]["database_name"] = database
    report = preflight.run_preflight(env=pg_env, conn=_FakePgConnection(catalog))
    assert "wrong_database" in {f["code"] for f in report["failures"]}


@pytest.mark.parametrize("attribute", ["rolsuper", "rolcreaterole", "rolcreatedb", "rolreplication", "rolbypassrls", "is_owner_member"])
def test_elevated_runtime_role_fails_closed(pg_env, attribute):
    catalog = _healthy_catalog()
    catalog["role"][0][attribute] = True
    report = preflight.run_preflight(env=pg_env, conn=_FakePgConnection(catalog))
    assert "elevated_runtime_role" in {f["code"] for f in report["failures"]}


def test_runtime_schema_or_table_ownership_fails_closed(pg_env):
    catalog = _healthy_catalog()
    catalog["schema"][0]["owner_name"] = "trustforge_app"
    catalog["schema"][0]["can_create"] = True
    catalog["tables"][0]["owner_name"] = "trustforge_app"
    report = preflight.run_preflight(env=pg_env, conn=_FakePgConnection(catalog))
    codes = {f["code"] for f in report["failures"]}
    assert {"runtime_owns_schema", "schema_create_forbidden", "runtime_owns_table"} <= codes


@pytest.mark.parametrize("table", ["analysis_jobs", "analysis_atomic_projection_queue", "atomic_batches", "cost_ledger"])
def test_missing_table_fails_closed(pg_env, table):
    catalog = _healthy_catalog()
    catalog["tables"] = [t for t in catalog["tables"] if t["table_name"] != table]
    report = preflight.run_preflight(env=pg_env, conn=_FakePgConnection(catalog))
    assert "missing_table" in {f["code"] for f in report["failures"]}


def test_missing_runtime_added_column_fails_closed(pg_env):
    catalog = _healthy_catalog()
    catalog["columns"] = [
        c for c in catalog["columns"]
        if not (c["table_name"] == "analysis_jobs" and c["column_name"] == "atomic_batch_id")
    ]
    report = preflight.run_preflight(env=pg_env, conn=_FakePgConnection(catalog))
    failures = [f for f in report["failures"] if f["code"] == "missing_column"]
    assert len(failures) == 1 and "atomic_batch_id" in failures[0]["message"]


def test_missing_unique_index_fails_closed(pg_env):
    catalog = _healthy_catalog()
    catalog["indexes"] = [
        i for i in catalog["indexes"]
        if not (i["table_name"] == "analysis_atomic_owners" and i["is_unique"] and i["columns"] == ["batch_id", "mode"])
    ]
    report = preflight.run_preflight(env=pg_env, conn=_FakePgConnection(catalog))
    assert "missing_unique_constraint" in {f["code"] for f in report["failures"]}


@pytest.mark.parametrize("mutation", ["missing", "disabled", "wrong_function"])
def test_append_only_trigger_enforced(pg_env, mutation):
    catalog = _healthy_catalog()
    if mutation == "missing":
        catalog["triggers"] = [t for t in catalog["triggers"] if t["trigger_name"] != "analysis_lineage_no_update"]
    elif mutation == "disabled":
        next(t for t in catalog["triggers"] if t["trigger_name"] == "trust_features_no_delete")["enabled"] = "D"
    else:
        next(t for t in catalog["triggers"] if t["trigger_name"] == "analysis_lineage_no_delete")["function_name"] = "other"
    report = preflight.run_preflight(env=pg_env, conn=_FakePgConnection(catalog))
    codes = {f["code"] for f in report["failures"]}
    assert codes & {"missing_append_only_trigger", "invalid_append_only_trigger"}


def test_insufficient_dml_privilege_fails_closed(pg_env):
    catalog = _healthy_catalog()
    next(p for p in catalog["privileges"] if p["table_name"] == "analysis_jobs")["can_update"] = False
    next(p for p in catalog["privileges"] if p["table_name"] == "cost_ledger")["can_insert"] = False
    report = preflight.run_preflight(env=pg_env, conn=_FakePgConnection(catalog))
    failures = [f for f in report["failures"] if f["code"] == "insufficient_table_privilege"]
    assert len(failures) == 2


def test_missing_pg_connect_env_fails_closed_without_leaking(tmp_path, monkeypatch, pg_env):
    secret = tmp_path / "pw"
    secret.write_text("super-secret-pw\n", encoding="utf-8")
    monkeypatch.delenv("TRUSTFORGE_DATABASE_HOST", raising=False)
    monkeypatch.setenv("TRUSTFORGE_DATABASE_PASSWORD_FILE", str(secret))
    report = preflight.run_preflight(env=pg_env)
    assert report["infrastructure_ready"] is False
    assert "pg_connect_invalid" in {f["code"] for f in report["failures"]}
    assert "super-secret-pw" not in json.dumps(report)
    assert str(secret) not in json.dumps(report)


def test_cli_exit_codes_and_exclusive_expectation(pg_env, capsys):
    conn = _FakePgConnection(_healthy_catalog())
    assert cli.main([], connect_factory=lambda: conn, env=pg_env) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["infrastructure_ready"] is True
    assert payload["gate_passed"] is True
    assert payload["cutover_authorized"] is False

    assert cli.main(["--expect-no-exclusive"], connect_factory=lambda: conn, env=pg_env) == 0
    capsys.readouterr()

    pg_env["TRUSTFORGE_ATOMIC_BATCH_EXCLUSIVE"] = "1"
    assert cli.main(["--expect-no-exclusive"], connect_factory=lambda: conn, env=pg_env) == 1
    mismatch = json.loads(capsys.readouterr().out)
    assert mismatch["status"] == "error"
    assert mismatch["infrastructure_ready"] is True
    assert mismatch["gate_passed"] is False
    assert cli.main(["--expect-exclusive"], connect_factory=lambda: conn, env=pg_env) == 0
    assert json.loads(capsys.readouterr().out)["gate_passed"] is True

    pg_env["ANALYSIS_BACKEND"] = "sqlite"
    assert cli.main([], connect_factory=lambda: conn, env=pg_env) == 1
    failed = json.loads(capsys.readouterr().out)
    assert failed["infrastructure_ready"] is False
    assert failed["gate_passed"] is False


@pytest.mark.parametrize("event_bit", [1 << 3, (1 << 2) | (1 << 4), 1 << 2])
def test_trigger_named_no_update_but_wrong_tgtype_fails_closed(pg_env, event_bit):
    catalog = _healthy_catalog()
    # Name still contains "update", but actual tgtype is BEFORE DELETE (or multi-event / INSERT).
    next(t for t in catalog["triggers"] if t["trigger_name"] == "analysis_lineage_no_update")["trigger_type"] = 0x03 | event_bit
    report = preflight.run_preflight(env=pg_env, conn=_FakePgConnection(catalog))
    assert "invalid_append_only_trigger" in {f["code"] for f in report["failures"]}


def test_trigger_missing_before_or_row_bit_fails_closed(pg_env):
    catalog = _healthy_catalog()
    next(t for t in catalog["triggers"] if t["trigger_name"] == "trust_features_no_update")["trigger_type"] = 0x01 | (1 << 4)
    report = preflight.run_preflight(env=pg_env, conn=_FakePgConnection(catalog))
    assert "invalid_append_only_trigger" in {f["code"] for f in report["failures"]}


def test_trigger_bound_to_public_same_name_function_fails_closed(pg_env):
    catalog = _healthy_catalog()
    next(t for t in catalog["triggers"] if t["trigger_name"] == "analysis_lineage_no_delete")["function_schema"] = "public"
    report = preflight.run_preflight(env=pg_env, conn=_FakePgConnection(catalog))
    assert "invalid_append_only_trigger" in {f["code"] for f in report["failures"]}


@pytest.mark.parametrize(
    ("table", "flag"),
    [
        ("cost_ledger", "can_delete"),
        ("cost_ledger", "can_update"),
        ("atomic_jobs", "can_delete"),
        ("atomic_budget", "can_truncate"),
        ("analysis_jobs", "can_truncate"),
        ("analysis_jobs", "can_references"),
        ("analysis_jobs", "can_trigger"),
    ],
)
def test_over_broad_table_privileges_fail_closed(pg_env, table, flag):
    catalog = _healthy_catalog()
    next(p for p in catalog["privileges"] if p["table_name"] == table)[flag] = True
    report = preflight.run_preflight(env=pg_env, conn=_FakePgConnection(catalog))
    assert "excessive_table_privilege" in {f["code"] for f in report["failures"]}


def test_public_table_privileges_fail_closed(pg_env):
    catalog = _healthy_catalog()
    catalog["public_privileges"] = [{"table_name": "cost_ledger", "privilege_type": "SELECT"}]
    report = preflight.run_preflight(env=pg_env, conn=_FakePgConnection(catalog))
    assert "public_table_privilege" in {f["code"] for f in report["failures"]}


def test_identity_sequence_usage_and_excess_fail_closed(pg_env):
    catalog = _healthy_catalog()
    catalog["sequences"][0]["has_usage"] = False
    report = preflight.run_preflight(env=pg_env, conn=_FakePgConnection(catalog))
    assert "missing_sequence_usage" in {f["code"] for f in report["failures"]}

    catalog = _healthy_catalog()
    catalog["sequences"][0]["has_update"] = True
    catalog["sequences"][0]["public_usage"] = True
    report = preflight.run_preflight(env=pg_env, conn=_FakePgConnection(catalog))
    assert "excessive_sequence_privilege" in {f["code"] for f in report["failures"]}


def test_invalid_payload_json_column_type_fails_closed(pg_env):
    catalog = _healthy_catalog()
    next(
        c for c in catalog["columns"]
        if c["table_name"] == "atomic_batches" and c["column_name"] == "payload_json"
    )["data_type"] = "integer"
    report = preflight.run_preflight(env=pg_env, conn=_FakePgConnection(catalog))
    assert "invalid_column_type" in {f["code"] for f in report["failures"]}


def test_non_autocommit_in_transaction_or_read_write_conn_fails_closed(pg_env):
    class _Info:
        def __init__(self, status):
            self.transaction_status = status

    non_autocommit = _FakePgConnection(_healthy_catalog())
    non_autocommit.autocommit = False
    non_autocommit.info = _Info(0)
    report = preflight.run_preflight(env=pg_env, conn=non_autocommit)
    assert report["infrastructure_ready"] is False
    assert "autocommit" in report["failures"][0]["message"]

    in_txn = _FakePgConnection(_healthy_catalog())
    in_txn.autocommit = True
    in_txn.info = _Info(2)  # INTRANS
    report = preflight.run_preflight(env=pg_env, conn=in_txn)
    assert report["infrastructure_ready"] is False
    assert "already inside a transaction" in report["failures"][0]["message"]

    read_write = _FakePgConnection(_healthy_catalog())
    read_write.tx_read_only = "off"
    report = preflight.run_preflight(env=pg_env, conn=read_write)
    assert report["infrastructure_ready"] is False
    assert "READ ONLY" in report["failures"][0]["message"]

    wrong_iso = _FakePgConnection(_healthy_catalog())
    wrong_iso.tx_isolation = "read committed"
    report = preflight.run_preflight(env=pg_env, conn=wrong_iso)
    assert report["infrastructure_ready"] is False


def test_check_connection_contract_uses_explicit_env(tmp_path):
    pw = tmp_path / "pw"
    pw.write_text("secret\n", encoding="utf-8")
    good_env = {
        "TRUSTFORGE_DATABASE_HOST": "cloudsql.internal",
        "TRUSTFORGE_DATABASE_PASSWORD_FILE": str(pw),
    }
    assert preflight.check_connection_contract(good_env) == []
    assert preflight.check_connection_contract({})[0].code == "pg_connect_invalid"


def test_connect_readonly_from_env_sets_autocommit_and_readonly_option(tmp_path, monkeypatch):
    import sys
    from types import ModuleType

    pw = tmp_path / "pw"
    pw.write_text("secret\n", encoding="utf-8")
    captured = {}
    fake = ModuleType("psycopg")
    fake.connect = lambda **kwargs: captured.update(kwargs) or object()
    monkeypatch.setitem(sys.modules, "psycopg", fake)
    preflight.connect_readonly_from_env({
        "TRUSTFORGE_DATABASE_HOST": "cloudsql.internal",
        "TRUSTFORGE_DATABASE_PASSWORD_FILE": str(pw),
    })
    assert captured["autocommit"] is True
    assert captured["user"] == "trustforge_app"
    assert "-c default_transaction_read_only=on" in captured["options"]
