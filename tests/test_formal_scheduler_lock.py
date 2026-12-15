from __future__ import annotations

from types import SimpleNamespace

import pytest

from scripts import run_with_pg_scheduler_lock as wrapper


class FakeCursor:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class FakeConnection:
    def __init__(self, acquired=True):
        self.acquired = acquired
        self.calls = []
        self.closed = False

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        if "pg_try_advisory_lock" in sql:
            return FakeCursor((self.acquired,))
        return FakeCursor(("ok",))

    def close(self):
        self.closed = True


def _install_connection(monkeypatch, conn):
    monkeypatch.setattr(wrapper, "connection_params_from_env", lambda: {})
    monkeypatch.setattr("psycopg.connect", lambda **kwargs: conn)
    return conn


def test_scheduler_lock_holds_lock_for_child_and_releases(monkeypatch):
    conn = _install_connection(monkeypatch, FakeConnection(acquired=True))
    completed = []

    def fake_run(command):
        completed.append(command)
        return SimpleNamespace(returncode=7)

    monkeypatch.setattr(wrapper.subprocess, "run", fake_run)
    code = wrapper.main(
        ["--lock-key", "0x54524657524B", "--", "python", "worker.py", "--once"]
    )
    assert code == 7
    assert completed == [["python", "worker.py", "--once"]]
    assert any("pg_try_advisory_lock" in sql for sql, _ in conn.calls)
    assert any("pg_advisory_unlock" in sql for sql, _ in conn.calls)
    assert conn.closed is True


def test_scheduler_lock_skips_overlapping_execution(monkeypatch):
    conn = _install_connection(monkeypatch, FakeConnection(acquired=False))
    monkeypatch.setattr(
        wrapper.subprocess,
        "run",
        lambda _command: (_ for _ in ()).throw(
            AssertionError("overlapping child must not run")
        ),
    )
    code = wrapper.main(
        ["--lock-key", "0x54524657524B", "--", "python", "worker.py", "--once"]
    )
    assert code == 0
    assert not any("pg_advisory_unlock" in sql for sql, _ in conn.calls)
    assert conn.closed is True


def test_scheduler_lock_requires_a_command(monkeypatch):
    with pytest.raises(SystemExit):
        wrapper.main(["--lock-key", "1"])


@pytest.mark.parametrize("value", ["0", "-1", "9223372036854775808", "not-a-number"])
def test_scheduler_lock_rejects_bad_lock_key(value):
    with pytest.raises(SystemExit):
        wrapper.main(["--lock-key", value, "--", "true"])
