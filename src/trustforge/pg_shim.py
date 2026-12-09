"""sqlite3-compatible DB-API shim over psycopg（analysis_flow port 用）。

讓 analysis_flow.py 以最小改動跑在 PostgreSQL 上：
- `?` 佔位 → `%s`（本 codebase 無字面 ? 在資料字串，全部為佔位符）
- `INSERT OR IGNORE INTO ...` → `INSERT INTO ... ON CONFLICT DO NOTHING`
- `INSERT OR REPLACE INTO ...` 無法通用翻譯（需 PK），呼叫端須改寫成明確
  `ON CONFLICT (pk) DO UPDATE`；shim 遇到會 raise 提醒。
- `PRAGMA ...` → no-op（回空 cursor）；postgres 連線參數由 pg_connect 提供
- Row 同時支援 `row['col']` 與 `row[index]`（模擬 sqlite3.Row）
- schema 由受控 migration 預建；executescript / sqlite_master / table_info
  僅供 sqlite 路徑，postgres 路徑應跳過（analysis_flow 據 backend 決定）。
"""
from __future__ import annotations

import re
from typing import Any, Iterable

_INSERT_OR_IGNORE = re.compile(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", re.IGNORECASE)
_INSERT_OR_REPLACE = re.compile(r"\bINSERT\s+OR\s+REPLACE\s+INTO\b", re.IGNORECASE)
_PRAGMA = re.compile(r"^\s*PRAGMA\b", re.IGNORECASE)
_BEGIN = re.compile(r"^\s*BEGIN(\s+(IMMEDIATE|DEFERRED|EXCLUSIVE))?\s*;?\s*$", re.IGNORECASE)


def translate_sql(sql: str) -> str:
    """Translate a sqlite-flavoured statement to postgres. Raises on OR REPLACE."""
    if _PRAGMA.match(sql):
        return ""  # no-op marker
    if _BEGIN.match(sql):
        return "BEGIN"  # postgres has no IMMEDIATE/DEFERRED/EXCLUSIVE
    if _INSERT_OR_REPLACE.search(sql):
        raise NotImplementedError(
            "INSERT OR REPLACE must be rewritten to explicit ON CONFLICT (pk) DO UPDATE for postgres"
        )
    if _INSERT_OR_IGNORE.search(sql):
        sql = _INSERT_OR_IGNORE.sub("INSERT INTO", sql).rstrip().rstrip(";")
        sql = sql + " ON CONFLICT DO NOTHING"
    return sql.replace("?", "%s")


def connect_analysis_flow():
    """建立 analysis_flow 用的 PgConnection（autocommit psycopg + shim）。

    連線參數走「密碼才進 secret」契約（pg_connect），dbname/user 固定
    trustforge_db/trustforge_app。analysis_flow 用未限定表名（sqlite 無 schema），
    故設 search_path=trustforge。schema 由受控 migration 預建。
    """
    from .pg_connect import connection_params_from_env
    import psycopg
    params = connection_params_from_env()
    base_opts = params.get("options", "")
    params["options"] = (base_opts + " -c search_path=trustforge").strip()
    raw = psycopg.connect(**params, autocommit=True)
    return PgConnection(raw)


class PgRow:
    """Simulates sqlite3.Row: access by column name or integer index."""

    __slots__ = ("_cols", "_vals", "_idx")

    def __init__(self, cols: tuple[str, ...], vals: tuple):
        self._cols = cols
        self._vals = tuple(vals)
        self._idx = {c: i for i, c in enumerate(cols)}

    def __getitem__(self, key):
        if isinstance(key, str):
            return self._vals[self._idx[key]]
        return self._vals[key]

    def __iter__(self):
        return iter(self._vals)

    def __len__(self):
        return len(self._vals)

    def __contains__(self, key):
        return key in self._idx

    def keys(self):
        return list(self._cols)

    def __eq__(self, other):
        if isinstance(other, PgRow):
            return self._vals == other._vals
        if isinstance(other, (tuple, list)):
            return self._vals == tuple(other)
        return NotImplemented

    def __repr__(self):
        return f"PgRow({dict(zip(self._cols, self._vals))!r})"


class PgCursor:
    def __init__(self, cursor, noop: bool = False):
        self._cur = cursor
        self._noop = noop

    def _wrap(self, row):
        if row is None:
            return None
        cols = tuple(d.name for d in self._cur.description) if self._cur.description else ()
        return PgRow(cols, row)

    def fetchone(self):
        if self._noop:
            return None
        return self._wrap(self._cur.fetchone())

    def fetchall(self):
        if self._noop:
            return []
        return [self._wrap(r) for r in self._cur.fetchall()]

    def fetchmany(self, size=None):
        if self._noop:
            return []
        rows = self._cur.fetchmany(size) if size is not None else self._cur.fetchmany()
        return [self._wrap(r) for r in rows]

    @property
    def rowcount(self):
        return 0 if self._noop else self._cur.rowcount

    @property
    def description(self):
        return None if self._noop else self._cur.description

    def __iter__(self):
        return iter(self.fetchall())

    def close(self):
        if not self._noop:
            self._cur.close()


class PgConnection:
    """包 psycopg 連線（需 autocommit=True）：模擬 sqlite3 isolation_level=None
    的逐句 autocommit，並支援明確 `BEGIN`/`commit()`/`rollback()` 交易。
    """

    def __init__(self, raw_conn):
        self._raw = raw_conn
        self._in_txn = False

    def _run(self, sql: str):
        cur = self._raw.cursor()
        cur.execute(sql)
        return cur

    def execute(self, sql: str, params: Iterable = ()) -> PgCursor:
        if _BEGIN.match(sql):
            if not self._in_txn:
                self._run("BEGIN")
                self._in_txn = True
            return PgCursor(None, noop=True)
        translated = translate_sql(sql)
        if translated == "":  # PRAGMA no-op
            return PgCursor(None, noop=True)
        cur = self._raw.cursor()
        cur.execute(translated, tuple(params) if params else None)
        return PgCursor(cur)

    def executemany(self, sql: str, seq_of_params) -> PgCursor:
        translated = translate_sql(sql)
        if translated == "":
            return PgCursor(None, noop=True)
        cur = self._raw.cursor()
        cur.executemany(translated, [tuple(p) for p in seq_of_params])
        return PgCursor(cur)

    def executescript(self, script: str) -> PgCursor:
        raise NotImplementedError("executescript is sqlite-only; postgres schema is pre-created via migration")

    def commit(self):
        if self._in_txn:
            self._run("COMMIT")
            self._in_txn = False

    def rollback(self):
        if self._in_txn:
            try:
                self._run("ROLLBACK")
            finally:
                self._in_txn = False

    def close(self):
        try:
            if self._in_txn:
                self.rollback()
        finally:
            self._raw.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False
