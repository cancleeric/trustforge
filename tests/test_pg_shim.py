"""pg_shim 單元測試（離線，注入 fake psycopg cursor）。"""
from __future__ import annotations

import pytest

from trustforge.pg_shim import PgConnection, PgRow, translate_sql


# ---- translate_sql ----

def test_placeholders_converted():
    assert translate_sql("SELECT * FROM t WHERE a=? AND b=?") == "SELECT * FROM t WHERE a=%s AND b=%s"


def test_insert_or_ignore_becomes_on_conflict_do_nothing():
    out = translate_sql("INSERT OR IGNORE INTO t VALUES(?,?)")
    assert out == "INSERT INTO t VALUES(%s,%s) ON CONFLICT DO NOTHING"


def test_insert_or_ignore_strips_trailing_semicolon():
    out = translate_sql("INSERT OR IGNORE INTO t VALUES(?) ;")
    assert out.endswith("ON CONFLICT DO NOTHING") and ";" not in out


def test_insert_or_replace_raises():
    with pytest.raises(NotImplementedError):
        translate_sql("INSERT OR REPLACE INTO t VALUES(?)")


def test_pragma_is_noop():
    assert translate_sql("PRAGMA journal_mode=WAL") == ""
    assert translate_sql("  PRAGMA busy_timeout=10000") == ""


def test_on_conflict_do_update_preserved():
    sql = "INSERT INTO t VALUES(?) ON CONFLICT(k) DO UPDATE SET v=excluded.v"
    assert translate_sql(sql) == "INSERT INTO t VALUES(%s) ON CONFLICT(k) DO UPDATE SET v=excluded.v"


# ---- PgRow ----

def test_prow_access_by_name_and_index():
    r = PgRow(("id", "coin", "n"), ("j1", "BTC", 5))
    assert r["id"] == "j1" and r["coin"] == "BTC" and r["n"] == 5
    assert r[0] == "j1" and r[2] == 5
    assert len(r) == 3
    assert list(r) == ["j1", "BTC", 5]
    assert "coin" in r and "missing" not in r
    assert r.keys() == ["id", "coin", "n"]


def test_prow_equals_tuple():
    assert PgRow(("a", "b"), (1, 2)) == (1, 2)


# ---- PgConnection / PgCursor with a fake psycopg connection ----

class _FakeRawCursor:
    def __init__(self, rows, description):
        self._rows = list(rows)
        self.description = description
        self.rowcount = len(self._rows)
        self.executed = None

    def execute(self, sql, params):
        self.executed = (sql, params)

    def executemany(self, sql, seq):
        self.executed = (sql, list(seq))

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchall(self):
        r, self._rows = self._rows, []
        return r

    def close(self):
        pass


class _FakeRawConn:
    def __init__(self, rows, description):
        self._cur = _FakeRawCursor(rows, description)
        self.committed = False

    def cursor(self):
        return self._cur

    def commit(self):
        self.committed = True

    def close(self):
        pass


def test_connection_execute_translates_and_wraps_rows():
    raw = _FakeRawConn(rows=[("j1", "BTC")], description=[type("D", (), {"name": "job_id"})(), type("D", (), {"name": "coin"})()])
    conn = PgConnection(raw)
    cur = conn.execute("SELECT job_id, coin FROM t WHERE coin=?", ("BTC",))
    assert raw._cur.executed == ("SELECT job_id, coin FROM t WHERE coin=%s", ("BTC",))
    row = cur.fetchone()
    assert row["job_id"] == "j1" and row[1] == "BTC"


def test_connection_pragma_returns_noop_cursor():
    raw = _FakeRawConn(rows=[], description=None)
    conn = PgConnection(raw)
    cur = conn.execute("PRAGMA busy_timeout=10000")
    assert cur.fetchone() is None and cur.fetchall() == [] and cur.rowcount == 0


def test_connection_executescript_is_intentionally_unsupported():
    # postgres schema 由受控 migration 預建；runtime 不得執行 sqlite 多句 DDL script。
    raw = _FakeRawConn(rows=[], description=None)
    conn = PgConnection(raw)
    with pytest.raises(NotImplementedError, match="executescript is sqlite-only"):
        conn.executescript("CREATE TABLE t (id INTEGER)")


def test_connection_commit_delegates():
    # commit() 只在明確 BEGIN 後才下 COMMIT（autocommit 模式，逐句已自動提交）
    raw = _FakeRawConn(rows=[], description=None)
    conn = PgConnection(raw)
    conn.commit()  # 無 BEGIN → no-op
    assert raw.committed is False


# ---- transaction handling ----

def test_begin_immediate_translates_to_begin():
    assert translate_sql("BEGIN IMMEDIATE") == "BEGIN"
    assert translate_sql("BEGIN") == "BEGIN"


def test_connection_begin_commit_flow():
    class _Raw:
        def __init__(self): self.sqls = []
        def cursor(self):
            raw = self
            class C:
                description = None; rowcount = 0
                def execute(self, s, p=None): raw.sqls.append(s)
                def fetchone(self): return None
                def fetchall(self): return []
                def close(self): pass
            return C()
        def close(self): pass
    raw = _Raw()
    conn = PgConnection(raw)
    conn.execute("BEGIN IMMEDIATE")
    assert conn._in_txn is True
    conn.execute("INSERT INTO t VALUES(?)", (1,))
    conn.commit()
    assert conn._in_txn is False
    assert raw.sqls == ["BEGIN", "INSERT INTO t VALUES(%s)", "COMMIT"]


def test_connection_rollback_only_when_in_txn():
    class _Raw:
        def __init__(self): self.sqls = []
        def cursor(self):
            raw = self
            class C:
                description = None; rowcount = 0
                def execute(self, s, p=None): raw.sqls.append(s)
                def fetchone(self): return None
                def fetchall(self): return []
                def close(self): pass
            return C()
        def close(self): pass
    raw = _Raw()
    conn = PgConnection(raw)
    conn.rollback()  # no-op, not in txn
    assert raw.sqls == []
    conn.execute("BEGIN")
    conn.rollback()
    assert raw.sqls == ["BEGIN", "ROLLBACK"] and conn._in_txn is False
