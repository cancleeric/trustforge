"""Offline unit tests for the shared PostgreSQL connection builder (#1549)."""
from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType

import pytest

from trustforge import pg_connect


EXPECTED_OPTIONS = "-c statement_timeout=15000 -c lock_timeout=5000"


@pytest.fixture()
def password_file(tmp_path: Path) -> Path:
    path = tmp_path / "db_password"
    path.write_text("s3cret-password\n", encoding="utf-8")
    return path


@pytest.fixture()
def pg_env(monkeypatch: pytest.MonkeyPatch, password_file: Path) -> Path:
    monkeypatch.setenv("TRUSTFORGE_DATABASE_PASSWORD_FILE", str(password_file))
    monkeypatch.setenv("TRUSTFORGE_DATABASE_HOST", "db.internal.example")
    monkeypatch.delenv("TRUSTFORGE_DATABASE_PORT", raising=False)
    return password_file


@pytest.fixture()
def fake_psycopg(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    calls: list[dict] = []
    module = ModuleType("psycopg")

    def _connect(**kwargs):
        calls.append(kwargs)
        return {"connection_index": len(calls)}

    module.connect = _connect  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "psycopg", module)
    return calls


def test_connection_params_defaults_and_password_trimming(pg_env: Path) -> None:
    params = pg_connect.connection_params_from_env()
    assert params == {
        "dbname": "trustforge_db",
        "user": "trustforge_app",
        "password": "s3cret-password",
        "host": "db.internal.example",
        "port": 5432,
        "connect_timeout": 5,
        "options": EXPECTED_OPTIONS,
    }


def test_connection_params_custom_identity_and_port(
    pg_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRUSTFORGE_DATABASE_PORT", "6543")
    params = pg_connect.connection_params_from_env(dbname="custom_db", user="custom_user")
    assert params["dbname"] == "custom_db"
    assert params["user"] == "custom_user"
    assert params["port"] == 6543
    assert isinstance(params["port"], int)


def test_connection_params_explicit_env_overrides_ambient(
    pg_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRUSTFORGE_DATABASE_HOST", "ambient-host")
    pw = tmp_path / "explicit_pw"
    pw.write_text("explicit-secret\n", encoding="utf-8")
    params = pg_connect.connection_params_from_env(env={
        "TRUSTFORGE_DATABASE_HOST": "explicit-host",
        "TRUSTFORGE_DATABASE_PORT": "5433",
        "TRUSTFORGE_DATABASE_PASSWORD_FILE": str(pw),
    })
    assert params["host"] == "explicit-host"
    assert params["port"] == 5433
    assert params["password"] == "explicit-secret"
    with pytest.raises(RuntimeError, match="^PostgreSQL configuration is required$"):
        pg_connect.connection_params_from_env(env={})


def test_make_connect_accepts_explicit_env(
    pg_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_psycopg: list[dict]
) -> None:
    pw = tmp_path / "explicit_pw"
    pw.write_text("make-connect-secret\n", encoding="utf-8")
    connector = pg_connect.make_connect(env={
        "TRUSTFORGE_DATABASE_HOST": "explicit-pg.internal",
        "TRUSTFORGE_DATABASE_PASSWORD_FILE": str(pw),
    })
    assert fake_psycopg == []
    assert connector() == {"connection_index": 1}
    assert fake_psycopg[0]["host"] == "explicit-pg.internal"
    assert fake_psycopg[0]["password"] == "make-connect-secret"
    with pytest.raises(RuntimeError, match="^PostgreSQL configuration is required$"):
        pg_connect.make_connect(env={})


def test_connection_params_accepts_max_length_password(
    pg_env: Path,
) -> None:
    pg_env.write_text("x" * 8192, encoding="utf-8")
    assert len(pg_connect.connection_params_from_env()["password"]) == 8192


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("TRUSTFORGE_DATABASE_PASSWORD_FILE", None),
        ("TRUSTFORGE_DATABASE_PASSWORD_FILE", ""),
        ("TRUSTFORGE_DATABASE_HOST", None),
        ("TRUSTFORGE_DATABASE_HOST", ""),
    ],
)
def test_missing_required_env_fails_closed(
    pg_env: Path, monkeypatch: pytest.MonkeyPatch, key: str, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, value)
    with pytest.raises(RuntimeError, match="^PostgreSQL configuration is required$"):
        pg_connect.connection_params_from_env()


@pytest.mark.parametrize(
    "content",
    ["", "   \n", "line1\nline2", "line1\rline2", "x" * 8193],
)
def test_invalid_password_contents_fail_closed_without_leaking(
    pg_env: Path, content: str
) -> None:
    pg_env.write_text(content, encoding="utf-8")
    with pytest.raises(
        RuntimeError, match="^PostgreSQL configuration is unavailable or invalid$"
    ) as exc_info:
        pg_connect.connection_params_from_env()
    assert exc_info.value.__cause__ is None
    assert str(pg_env) not in str(exc_info.value)
    if content.strip():
        assert content.strip()[:16] not in str(exc_info.value)


def test_missing_password_file_fails_closed(
    pg_env: Path,
) -> None:
    pg_env.unlink()
    with pytest.raises(
        RuntimeError, match="^PostgreSQL configuration is unavailable or invalid$"
    ) as exc_info:
        pg_connect.connection_params_from_env()
    assert exc_info.value.__cause__ is None
    assert str(pg_env) not in str(exc_info.value)


@pytest.mark.parametrize("host", ["   ", "db\nhost", "db\rhost", "db\x00host"])
def test_invalid_hosts_fail_closed(
    pg_env: Path, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    # os.environ 本身拒絕嵌入 NUL byte，直接注入 env mapping 驗證 NUL 防護分支。
    monkeypatch.setattr(
        pg_connect.os,
        "environ",
        {
            "TRUSTFORGE_DATABASE_PASSWORD_FILE": str(pg_env),
            "TRUSTFORGE_DATABASE_HOST": host,
        },
    )
    with pytest.raises(
        RuntimeError, match="^PostgreSQL configuration is unavailable or invalid$"
    ):
        pg_connect.connection_params_from_env()


@pytest.mark.parametrize("port", ["", "0", "65536", "-1", "abc", "54.32", " 5432 "])
def test_invalid_ports_fail_closed(
    pg_env: Path, monkeypatch: pytest.MonkeyPatch, port: str
) -> None:
    monkeypatch.setenv("TRUSTFORGE_DATABASE_PORT", port)
    with pytest.raises(
        RuntimeError, match="^PostgreSQL configuration is unavailable or invalid$"
    ):
        pg_connect.connection_params_from_env()


def test_connect_from_env_delegates_to_psycopg(pg_env: Path, fake_psycopg: list[dict]) -> None:
    conn = pg_connect.connect_from_env(dbname="app_db", user="app_user")
    assert conn == {"connection_index": 1}
    assert fake_psycopg == [
        {
            "dbname": "app_db",
            "user": "app_user",
            "password": "s3cret-password",
            "host": "db.internal.example",
            "port": 5432,
            "connect_timeout": 5,
            "options": EXPECTED_OPTIONS,
        }
    ]


def test_connect_from_env_invalid_config_never_calls_psycopg(
    pg_env: Path, monkeypatch: pytest.MonkeyPatch, fake_psycopg: list[dict]
) -> None:
    monkeypatch.delenv("TRUSTFORGE_DATABASE_HOST")
    with pytest.raises(RuntimeError):
        pg_connect.connect_from_env()
    assert fake_psycopg == []


def test_make_connect_validates_eagerly_and_connects_lazily(
    pg_env: Path, monkeypatch: pytest.MonkeyPatch, fake_psycopg: list[dict]
) -> None:
    monkeypatch.setenv("TRUSTFORGE_DATABASE_PORT", "not-a-port")
    with pytest.raises(RuntimeError):
        pg_connect.make_connect()
    assert fake_psycopg == []

    monkeypatch.setenv("TRUSTFORGE_DATABASE_PORT", "5433")
    connector = pg_connect.make_connect(dbname="ledger_db", user="ledger_user")
    assert fake_psycopg == []

    first = connector()
    second = connector()
    assert first == {"connection_index": 1}
    assert second == {"connection_index": 2}
    assert len(fake_psycopg) == 2
    assert fake_psycopg[0] == fake_psycopg[1]
    assert fake_psycopg[0]["dbname"] == "ledger_db"
    assert fake_psycopg[0]["user"] == "ledger_user"
    assert fake_psycopg[0]["port"] == 5433
