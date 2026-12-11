"""#1577：`admin_config.py` PostgreSQL 後端（PgAdminConfigStore）測試。

⛔ 全程不連真資料庫：注入 stateful fake connection（比照
`test_delayed_outcome_runner.py` 的 `_StatefulPgTable` 慣例），在記憶體內
語意化實作四種 SQL 形狀（config 單列讀／INSERT ON CONFLICT DO NOTHING／
UPDATE ... WHERE id AND version／audit insert／audit sk 降序 LIMIT）。

驗收項（對齊 DynamoDB 版 `test_admin_config.py` 的儲存層語意）：

  1. 列不存在 → 空 config（exists=False）。
  2. put_config CAS 建立 → 讀回（金額字串 roundtrip：1.0 → payload "1.0"
     → float 1.0）。
  3. CAS 衝突：expected_version=0 但列已存在 → VersionConflictError；
     正數 version 對不上 → VersionConflictError。
  4. 相同值重送 → 不產生新版本、不寫審計。
  5. 審計：成功 PUT 產生 audit 列、sk 字典序時間序降序讀回、token 欄位
     old/new 全程遮罩（明文/hash 不出現）。
  6. 審計寫失敗 → 設定仍成功 + audit_warning（best-effort 語意與
     DynamoDB 後端一致）。
  7. 寫入連線失敗 → AdminConfigWriteError。
  8. `_default_store()` 依 `TRUSTFORGE_ADMIN_CONFIG_BACKEND` 選擇後端
     （預設 dynamodb；postgres 明確 opt-in；未知值 fail-safe 回 dynamodb）。
"""
from __future__ import annotations

import json

import pytest

from trustforge import admin_config
from trustforge.admin_config import (
    AdminConfigReadError,
    AdminConfigWriteError,
    PgAdminConfigStore,
    VersionConflictError,
    get_config,
    list_audit,
    put_config,
)


class _FakeCursor:
    """語意化 fake：依 SQL 形狀操作 _FakePgConn 的記憶體表。"""

    def __init__(self, conn):
        self._conn = conn
        self.rowcount = 0
        self._result = None

    def execute(self, sql, params=None):
        params = tuple(params or ())
        conn = self._conn
        if sql.startswith("SELECT payload, version FROM trustforge.admin_config"):
            row = conn.config_rows.get(params[0])
            self._result = (row["payload"], row["version"]) if row else None
            self.rowcount = 1 if row else 0
        elif sql.startswith("INSERT INTO trustforge.admin_config"):
            _id, version, payload = params[0], params[1], json.loads(params[2])
            if _id in conn.config_rows:
                self.rowcount = 0  # ON CONFLICT DO NOTHING
            else:
                conn.config_rows[_id] = {"version": version, "payload": payload}
                self.rowcount = 1
        elif sql.startswith("UPDATE trustforge.admin_config"):
            version_to, payload_s, _id, expected = (
                params[0], json.loads(params[1]), params[2], params[3]
            )
            row = conn.config_rows.get(_id)
            if row is None or row["version"] != expected:
                self.rowcount = 0
            else:
                row["version"] = version_to
                row["payload"] = payload_s
                self.rowcount = 1
        elif sql.startswith("INSERT INTO trustforge.admin_audit"):
            (sk, ts, actor, changes, vf, vt, ua) = params
            conn.audit_rows.append(
                {
                    "sk": sk,
                    "ts": ts,
                    "actor": actor,
                    "changes_json": changes,
                    "version_from": vf,
                    "version_to": vt,
                    "user_agent": ua,
                }
            )
            self.rowcount = 1
        elif sql.startswith("SELECT sk, ts, actor, changes_json"):
            limit = int(params[0])
            rows = sorted(conn.audit_rows, key=lambda r: r["sk"], reverse=True)[:limit]
            self._result = [
                (
                    r["sk"], r["ts"], r["actor"], r["changes_json"],
                    r["version_from"], r["version_to"], r["user_agent"],
                )
                for r in rows
            ]
            self.rowcount = len(rows)
        else:  # pragma: no cover - 測試防呆：未預期的 SQL 直接炸
            raise AssertionError(f"unexpected SQL: {sql}")
        return self

    def fetchone(self):
        return self._result

    def fetchall(self):
        return self._result or []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakePgConn:
    """支援 `with conn:`（交易）與 `conn.cursor()` 的最小 psycopg3 語意。"""

    def __init__(self):
        self.config_rows: dict[str, dict] = {}
        self.audit_rows: list[dict] = []
        self.commits = 0
        self.rollbacks = 0
        self.fail_next_write: Exception | None = None

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False


@pytest.fixture
def pg_conn():
    return _FakePgConn()


@pytest.fixture
def pg_store(pg_conn):
    return PgAdminConfigStore(connect_factory=lambda: pg_conn)


# 1. 列不存在 → 空 config
def test_pg_get_config_missing_returns_empty(pg_store):
    cfg = get_config(pg_store, consistent=True)
    assert cfg.exists is False
    assert cfg.version is None
    assert cfg.daily_cap_usd is None


# 2. CAS 建立 → 讀回（金額字串 roundtrip）
def test_pg_put_creates_and_reads_back_with_amount_string_roundtrip(pg_store):
    result = put_config(
        {"daily_cap_usd": 1.0, "bedrock_enabled": True},
        expected_version=0,
        actor="tester@203.0.113.5",
        store=pg_store,
        now_fn=lambda: 100.0,
    )
    assert result.audit_warning is None
    assert result.config.version == 1
    assert result.config.exists is True

    cfg = get_config(pg_store, consistent=True)
    assert cfg.daily_cap_usd == 1.0
    assert cfg.bedrock_enabled is True
    assert cfg.version == 1
    assert cfg.updated_by == "tester@203.0.113.5"

    # payload 內金額以字串存放（與 DynamoDB item 同形狀）
    stored = pg_store._connection().config_rows["__admin_config__"]
    assert stored["payload"]["daily_cap_usd"] == "1.0"


# 3. CAS 衝突
def test_pg_cas_conflict_when_creating_over_existing(pg_store):
    put_config({"daily_cap_usd": 1.0}, 0, "a@x", store=pg_store, now_fn=lambda: 1.0)
    with pytest.raises(VersionConflictError):
        put_config({"daily_cap_usd": 2.0}, 0, "a@x", store=pg_store, now_fn=lambda: 2.0)


def test_pg_cas_conflict_on_wrong_positive_version(pg_store):
    put_config({"daily_cap_usd": 1.0}, 0, "a@x", store=pg_store, now_fn=lambda: 1.0)
    with pytest.raises(VersionConflictError):
        put_config({"daily_cap_usd": 2.0}, 99, "a@x", store=pg_store, now_fn=lambda: 2.0)
    cfg = get_config(pg_store, consistent=True)
    assert cfg.daily_cap_usd == 1.0  # 衝突不污染現值


# 4. 相同值重送 → 不產生新版本、不寫「第二筆」審計
def test_pg_same_value_put_is_noop(pg_store):
    put_config({"bedrock_enabled": True}, 0, "a@x", store=pg_store, now_fn=lambda: 1.0)
    result = put_config(
        {"bedrock_enabled": True}, 1, "a@x", store=pg_store, now_fn=lambda: 2.0
    )
    assert result.config.version == 1
    assert result.audit_warning is None
    assert len(pg_store._connection().audit_rows) == 1  # 只有首筆 put 的審計


# 5. 審計：降序、token 遮罩
def test_pg_audit_records_desc_and_token_masked(pg_store):
    long_token = "a" * 32
    put_config({"live_token": long_token}, 0, "admin@x", store=pg_store, now_fn=lambda: 1.0)
    put_config({"daily_cap_usd": 5.0}, 1, "admin@x", store=pg_store, now_fn=lambda: 2.0)

    records = list_audit(store=pg_store)
    assert len(records) == 2
    # sk 時間序降序：第二次 PUT 在前
    assert records[0]["changes"][0]["field"] == "daily_cap_usd"
    assert records[1]["changes"][0]["field"] == "live_token"
    token_entry = records[1]["changes"][0]
    assert token_entry["old"] == "<unset>"
    assert token_entry["new"].startswith("<set last4=")
    assert long_token not in json.dumps(records, ensure_ascii=False)
    assert admin_config.hash_live_token(long_token) not in json.dumps(records, ensure_ascii=False)


def test_pg_list_audit_limit(pg_store):
    for i in range(5):
        put_config(
            {"daily_cap_usd": float(i + 1)},
            i,
            "a@x",
            store=pg_store,
            now_fn=lambda: float(i),
        )
    assert len(list_audit(limit=3, store=pg_store)) == 3
    assert len(list_audit(limit=0, store=pg_store)) == 0


# 6. 審計寫失敗 → 設定仍成功 + audit_warning
def test_pg_audit_failure_keeps_config_and_warns(pg_store, monkeypatch):
    store = pg_store
    real_connection = store._connection

    class _FlakyConn(_FakePgConn):
        def cursor(self):
            cur = super().cursor()
            if self.audit_rows or self.config_rows:
                # config 已建立後，讓 audit INSERT 炸
                original_execute = cur.execute

                def execute(sql, params=None):
                    if sql.startswith("INSERT INTO trustforge.admin_audit"):
                        raise RuntimeError("audit table gone")
                    return original_execute(sql, params)

                cur.execute = execute
            return cur

    flaky = _FlakyConn()
    store._conn = flaky
    store._connect_factory = None
    result = put_config(
        {"daily_cap_usd": 2.0}, 0, "a@x", store=store, now_fn=lambda: 1.0
    )
    assert result.config.daily_cap_usd == 2.0
    assert result.audit_warning is not None
    assert "journal" in result.audit_warning


# 7. 寫入失敗 → AdminConfigWriteError（讀取正常，只有 config 寫入炸）
def test_pg_write_failure_raises_write_error(pg_store):
    class _WriteFailConn(_FakePgConn):
        def cursor(self):
            cur = super().cursor()
            original_execute = cur.execute

            def execute(sql, params=None):
                if sql.startswith(
                    ("INSERT INTO trustforge.admin_config", "UPDATE trustforge.admin_config")
                ):
                    raise RuntimeError("pg write down")
                return original_execute(sql, params)

            cur.execute = execute
            return cur

    store = pg_store
    store._conn = _WriteFailConn()
    store._connect_factory = None
    with pytest.raises(AdminConfigWriteError):
        put_config({"daily_cap_usd": 2.0}, 0, "a@x", store=store, now_fn=lambda: 1.0)


# 8. _default_store 後端選擇
def test_default_store_backend_selection(monkeypatch):
    def _reset():
        admin_config._default_store_instance = None

    _reset()
    monkeypatch.delenv("TRUSTFORGE_ADMIN_CONFIG_BACKEND", raising=False)
    assert isinstance(admin_config._default_store(), admin_config.AdminConfigStore)

    _reset()
    monkeypatch.setenv("TRUSTFORGE_ADMIN_CONFIG_BACKEND", "postgres")
    assert isinstance(admin_config._default_store(), PgAdminConfigStore)

    _reset()
    monkeypatch.setenv("TRUSTFORGE_ADMIN_CONFIG_BACKEND", "bogus")
    assert isinstance(admin_config._default_store(), admin_config.AdminConfigStore)

    _reset()
