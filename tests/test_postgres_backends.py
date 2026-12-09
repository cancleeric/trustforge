"""Postgres storage backends（cache / cost ledger）的離線單元測試。

用注入的 fake connection（記錄 SQL＋參數、回傳罐頭結果）驗證 SQL 建構與
結果解析，不需真實資料庫。真 DB 整合由受控 migration + 部署後 E2E 覆蓋。
"""
from __future__ import annotations

import json

import pytest

from trustforge.ingestion.cache import PostgresCacheBackend
from trustforge.ledger import PostgresLedger


class _FakeCursor:
    def __init__(self, *, row=None, rows=None, rowcount=0):
        self._row = row
        self._rows = rows or []
        self.rowcount = rowcount

    def fetchone(self):
        return self._row

    def fetchall(self):
        return self._rows


class _FakeConn:
    """記錄 execute 呼叫，依 SQL 內容回傳罐頭結果；支援 with 語法。"""

    def __init__(self, script):
        self.script = script  # list of (match_substr, cursor)
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        for match, cursor in self.script:
            if match in sql:
                return cursor
        return _FakeCursor()


def _connect_returning(conn):
    return lambda: conn


# ---- PostgresCacheBackend ----

def test_cache_get_hit_parses_docs_and_fetched_at():
    conn = _FakeConn([("SELECT docs_json", _FakeCursor(row=('[{"a": 1}]', 1700.5)))])
    backend = PostgresCacheBackend(connect=_connect_returning(conn))
    result = backend.get("news:BTC")
    assert result == {"docs": [{"a": 1}], "fetched_at": 1700.5}
    sql, params = conn.calls[0]
    assert params == ("news", "BTC")
    assert "trustforge.connector_cache" in sql


def test_cache_get_accepts_jsonb_already_parsed():
    conn = _FakeConn([("SELECT docs_json", _FakeCursor(row=([{"b": 2}], 5.0)))])
    backend = PostgresCacheBackend(connect=_connect_returning(conn))
    assert backend.get("onchain:ETH") == {"docs": [{"b": 2}], "fetched_at": 5.0}


def test_cache_get_miss_returns_none():
    conn = _FakeConn([("SELECT docs_json", _FakeCursor(row=None))])
    backend = PostgresCacheBackend(connect=_connect_returning(conn))
    assert backend.get("news:BTC") is None


def test_cache_get_rejects_bad_key():
    backend = PostgresCacheBackend(connect=lambda: _FakeConn([]))
    with pytest.raises(ValueError):
        backend.get("no-separator")


def test_cache_set_upserts_with_expiry():
    conn = _FakeConn([("INSERT INTO trustforge.connector_cache", _FakeCursor())])
    backend = PostgresCacheBackend(connect=_connect_returning(conn))
    backend.set("news:BTC", [{"x": 1}], 100.0, ttl_seconds=60.0)
    sql, params = conn.calls[0]
    assert "ON CONFLICT (source_id, coin) DO UPDATE" in sql
    assert params[0] == "news" and params[1] == "BTC"
    assert params[3] == 100.0 and params[4] == 160.0  # expires_at = fetched_at + ttl


def test_cache_set_if_newer_true_when_rowcount_positive():
    conn = _FakeConn([("INSERT INTO trustforge.connector_cache", _FakeCursor(rowcount=1))])
    backend = PostgresCacheBackend(connect=_connect_returning(conn))
    assert backend.set_if_newer("news:BTC", [], 100.0) is True
    sql, _ = conn.calls[0]
    assert "WHERE EXCLUDED.fetched_at > trustforge.connector_cache.fetched_at" in sql


def test_cache_set_if_newer_false_when_no_update():
    conn = _FakeConn([("INSERT INTO trustforge.connector_cache", _FakeCursor(rowcount=0))])
    backend = PostgresCacheBackend(connect=_connect_returning(conn))
    assert backend.set_if_newer("news:BTC", [], 100.0) is False


# ---- PostgresLedger ----

def test_ledger_append_is_idempotent_on_run_id():
    conn = _FakeConn([("INSERT INTO trustforge.cost_ledger", _FakeCursor())])
    ledger = PostgresLedger(connect=_connect_returning(conn))
    ledger.append({"run_id": "r1", "ts": "2026-12-09T00:00:00Z", "cost_usd": 0.1})
    sql, params = conn.calls[0]
    assert "ON CONFLICT (run_id) DO NOTHING" in sql
    assert params[0] == "r1"
    payload = json.loads(params[2])
    assert payload["run_id"] == "r1" and payload["cost_usd"] == 0.1


def test_ledger_append_generates_run_id_and_ts_when_absent():
    conn = _FakeConn([("INSERT INTO trustforge.cost_ledger", _FakeCursor())])
    ledger = PostgresLedger(connect=_connect_returning(conn))
    ledger.append({"cost_usd": 0.2})
    _, params = conn.calls[0]
    assert params[0]  # run_id generated
    assert params[1]  # ts generated


def test_ledger_read_all_orders_and_parses():
    rows = [('{"run_id": "a", "cost_usd": 0.1}',), ({"run_id": "b", "cost_usd": 0.2},)]
    conn = _FakeConn([("SELECT payload_json FROM trustforge.cost_ledger ORDER BY sequence", _FakeCursor(rows=rows))])
    ledger = PostgresLedger(connect=_connect_returning(conn))
    assert ledger.read_all() == [
        {"run_id": "a", "cost_usd": 0.1},
        {"run_id": "b", "cost_usd": 0.2},
    ]


def test_ledger_read_all_skips_bad_payload():
    rows = [('not json',), ('{"ok": 1}',)]
    conn = _FakeConn([("SELECT payload_json", _FakeCursor(rows=rows))])
    ledger = PostgresLedger(connect=_connect_returning(conn))
    assert ledger.read_all() == [{"ok": 1}]
