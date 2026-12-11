"""#1577：`admin_config.py` PostgreSQL 後端（PgAdminConfigStore）測試。

⛔ 全程不連真資料庫：stateful fake（比照 `test_delayed_outcome_runner.py`
的 `_StatefulPgTable` 慣例），在記憶體內語意化實作四種 SQL 形狀（config
單列讀／INSERT ON CONFLICT DO NOTHING／UPDATE ... WHERE id AND version／
audit insert／audit sk 降序 LIMIT）。

⚠️ fake 連線**逐呼叫新開、__exit__ 即標記 closed**——完整模擬 psycopg3
真實語意（`with conn:` 離開 commit 後 close 連線）。store 必須每次操作
經 factory 新開連線；若實作退化成 cached 連線，第二次操作就會撞上
closed connection 而失敗（P0 防回歸，雙審 CISO/CPO 發現一）。

驗收項（對齊 DynamoDB 版 `test_admin_config.py` 的儲存層語意）：

  1. 列不存在 → 空 config（exists=False）。
  2. put_config CAS 建立 → 讀回（金額字串 roundtrip：1.0 → payload "1.0"
     → float 1.0）。
  3. CAS 衝突：expected_version=0 但列已存在 → VersionConflictError；
     正數 version 對不上 → VersionConflictError。
  4. 相同值重送 → 不產生新版本、不寫「第二筆」審計。
  5. 審計：成功 PUT 產生 audit 列、sk 字典序時間序降序讀回、token 欄位
     old/new 全程遮罩（明文/hash 不出現）。
  6. 審計寫失敗 → 設定仍成功 + audit_warning（best-effort 語意與
     DynamoDB 後端一致），且 warning 不含原始 DB 例外文字。
  7. 寫入失敗 → AdminConfigWriteError。
  8. `_default_store()` 依 `TRUSTFORGE_ADMIN_CONFIG_BACKEND` 選擇後端
     （預設 dynamodb；postgres 明確 opt-in；未知值 fail-safe 回 dynamodb）。
  9. P0 防回歸：連線 exit 即 closed，連續多次操作各自新開連線全部成功。
  10. ts 欄 datetime → isoformat 正規化（與 DynamoDB str 路徑對等）；
     超長 user_agent 截斷到 512（對齊 migration CHECK）。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from trustforge import admin_config
from trustforge.admin_config import (
    AdminConfigWriteError,
    PgAdminConfigStore,
    VersionConflictError,
    get_config,
    list_audit,
    put_config,
)


class _FakePgState:
    """跨連線共用的記憶體表（每條 fake 連線是同一 state 的短暫視圖）。"""

    def __init__(self):
        self.config_rows: dict[str, dict] = {}
        self.audit_rows: list[dict] = []
        # 測試掛鉤：list_audit 回傳 datetime 型 ts（模擬 timestamptz 解析）
        self.ts_as_datetime = False


class _FakeCursor:
    """語意化 fake：依 SQL 形狀操作 _FakePgState。"""

    def __init__(self, state: _FakePgState):
        self._state = state
        self.rowcount = 0
        self._result = None

    def execute(self, sql, params=None):
        params = tuple(params or ())
        state = self._state
        if sql.startswith("SELECT payload, version FROM trustforge.admin_config"):
            row = state.config_rows.get(params[0])
            self._result = (row["payload"], row["version"]) if row else None
            self.rowcount = 1 if row else 0
        elif sql.startswith("INSERT INTO trustforge.admin_config"):
            _id, version, payload = params[0], params[1], json.loads(params[2])
            if _id in state.config_rows:
                self.rowcount = 0  # ON CONFLICT DO NOTHING
            else:
                state.config_rows[_id] = {"version": version, "payload": payload}
                self.rowcount = 1
        elif sql.startswith("UPDATE trustforge.admin_config"):
            version_to, payload_s, _id, expected = (
                params[0], json.loads(params[1]), params[2], params[3]
            )
            row = state.config_rows.get(_id)
            if row is None or row["version"] != expected:
                self.rowcount = 0
            else:
                row["version"] = version_to
                row["payload"] = payload_s
                self.rowcount = 1
        elif sql.startswith("INSERT INTO trustforge.admin_audit"):
            (sk, ts, actor, changes, vf, vt, ua) = params
            state.audit_rows.append(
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
            rows = sorted(state.audit_rows, key=lambda r: r["sk"], reverse=True)[:limit]
            def _ts(r):
                if state.ts_as_datetime:
                    return datetime(2026, 12, 12, tzinfo=timezone.utc)
                return r["ts"]
            self._result = [
                (
                    r["sk"], _ts(r), r["actor"], r["changes_json"],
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
    """psycopg3 真實語意：__exit__ commit/rollback 後 **close**（本連線
    不可再用）。每條連線是 _FakePgState 的短暫視圖，store 每次操作須
    經 factory 新開。"""

    def __init__(self, state: _FakePgState):
        self._state = state
        self.closed = False
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        if self.closed:
            raise RuntimeError("the connection is closed")
        return _FakeCursor(self._state)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        # 模擬 psycopg3：with conn 離開即 commit/rollback + close
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        self.closed = True
        return False


@pytest.fixture
def pg_state():
    return _FakePgState()


@pytest.fixture
def pg_store(pg_state):
    # 每次操作新開一條（會被 exit 關閉的）連線——正確模擬 psycopg3
    return PgAdminConfigStore(connect_factory=lambda: _FakePgConn(pg_state))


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
    stored = pg_store._connect()._state.config_rows["__admin_config__"]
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
def test_pg_same_value_put_is_noop(pg_store, pg_state):
    put_config({"bedrock_enabled": True}, 0, "a@x", store=pg_store, now_fn=lambda: 1.0)
    result = put_config(
        {"bedrock_enabled": True}, 1, "a@x", store=pg_store, now_fn=lambda: 2.0
    )
    assert result.config.version == 1
    assert result.audit_warning is None
    assert len(pg_state.audit_rows) == 1  # 只有首筆 put 的審計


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


# 6. 審計寫失敗 → 設定仍成功 + audit_warning（不含原始 DB 訊息）
def test_pg_audit_failure_keeps_config_and_warns(pg_state):
    class _AuditFailConn(_FakePgConn):
        def cursor(self):
            cur = super().cursor()
            if self._state.config_rows:  # config 建立後讓 audit INSERT 炸
                original_execute = cur.execute

                def execute(sql, params=None):
                    if sql.startswith("INSERT INTO trustforge.admin_audit"):
                        raise RuntimeError('relation "trustforge.admin_audit" does not exist')
                    return original_execute(sql, params)

                cur.execute = execute
            return cur

    store = PgAdminConfigStore(connect_factory=lambda: _AuditFailConn(pg_state))
    result = put_config(
        {"daily_cap_usd": 2.0}, 0, "a@x", store=store, now_fn=lambda: 1.0
    )
    assert result.config.daily_cap_usd == 2.0
    assert result.audit_warning is not None
    assert "does not exist" not in result.audit_warning  # 不回傳內部 DB 訊息


# 7. 寫入失敗 → AdminConfigWriteError（讀取正常，只有 config 寫入炸）
def test_pg_write_failure_raises_write_error(pg_state):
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

    store = PgAdminConfigStore(connect_factory=lambda: _WriteFailConn(pg_state))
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


# 9. P0 防回歸：連線 exit 即 closed → 連續操作仍全成功（每次新開連線）
def test_pg_per_call_connections_survive_close_on_exit(pg_store, pg_state):
    # 舊 cached-conn 實作在此測試會於第二次操作撞上 closed connection 而炸
    put_config({"daily_cap_usd": 1.0}, 0, "a@x", store=pg_store, now_fn=lambda: 1.0)
    put_config({"daily_cap_usd": 2.0}, 1, "a@x", store=pg_store, now_fn=lambda: 2.0)
    put_config({"daily_cap_usd": 3.0}, 2, "a@x", store=pg_store, now_fn=lambda: 3.0)
    cfg = get_config(pg_store, consistent=True)
    assert cfg.daily_cap_usd == 3.0
    assert len(list_audit(store=pg_store)) == 3
    assert len(pg_state.audit_rows) == 3


# 10. ts 正規化 + UA 截斷
def test_pg_ts_datetime_normalized_and_ua_truncated(pg_store, pg_state):
    put_config(
        {"daily_cap_usd": 4.0},
        0,
        "a@x",
        store=pg_store,
        user_agent="U" * 600,
        now_fn=lambda: 1.0,
    )
    assert len(pg_state.audit_rows) == 1
    assert len(pg_state.audit_rows[0]["user_agent"]) == 512  # 截斷對齊 CHECK

    pg_state.ts_as_datetime = True  # 模擬 timestamptz → datetime
    records = list_audit(store=pg_store)
    assert records[0]["ts"] == "2026-12-12T00:00:00+00:00"  # isoformat 正規化


# 11. actor 長度上限對齊 migration CHECK（兩後端同一輸入同一結果）
def test_pg_actor_length_capped_at_256(pg_store):
    from trustforge.admin_config import put_config as _put

    with pytest.raises(ValueError, match="actor"):
        _put({"daily_cap_usd": 1.0}, 0, "a" * 257, store=pg_store, now_fn=lambda: 1.0)
    ok = _put({"daily_cap_usd": 1.0}, 0, "a" * 256, store=pg_store, now_fn=lambda: 1.0)
    assert ok.config.version == 1
