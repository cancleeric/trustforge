from unittest.mock import Mock
from uuid import uuid4

import pytest

from trustforge.manual_postgres import PostgresRunRepository


IDENTITY = ("trustforge_db", "trustforge_app") + (False,) * 11


def connection(*, identity=IDENTITY):
    conn = Mock()
    conn.__enter__ = Mock(return_value=conn)
    conn.__exit__ = Mock(return_value=False)
    conn.execute.side_effect = lambda query, *args: Mock(fetchone=Mock(return_value=identity if "current_database()" in query else (0, 0)))
    return conn


def test_save_only_reports_success_after_transaction_exit():
    conn = connection()
    repo = PostgresRunRepository(lambda: conn)
    record = {"run_id": str(uuid4()), "persisted": False, "input": {"query": "private evidence"}}
    result = repo.save_run(record)
    assert result["persisted"] is True
    assert record["persisted"] is False
    conn.__exit__.assert_called_once_with(None, None, None)
    query, params = conn.execute.call_args.args
    assert "private evidence" not in query
    assert params[0] == record["run_id"]
    conn.__exit__.side_effect = RuntimeError("commit unavailable")
    with pytest.raises(RuntimeError, match="commit unavailable"):
        repo.save_run(record)


@pytest.mark.parametrize("identity", [
    ("other_db", "trustforge_app") + (False,) * 11,
    ("trustforge_db", "trustforge_owner") + (False,) * 11,
    *[IDENTITY[:index] + (True,) + IDENTITY[index + 1:] for index in range(2, 13)],
    IDENTITY[:6],
])
def test_runtime_rejects_wrong_or_privileged_identity(identity):
    conn = connection(identity=identity)
    repo = PostgresRunRepository(lambda: conn)
    with pytest.raises(RuntimeError, match="identity"):
        repo.check_ready()
    assert conn.execute.call_count == 1


def test_absent_configuration_does_not_fallback(monkeypatch):
    monkeypatch.delenv("TRUSTFORGE_DATABASE_PASSWORD_FILE", raising=False)
    monkeypatch.delenv("TRUSTFORGE_DATABASE_HOST", raising=False)
    with pytest.raises(RuntimeError, match="configuration"):
        PostgresRunRepository.from_env()


def _write_password(tmp_path, content="s3cret"):
    secret = tmp_path / "pw"
    secret.write_text(content)
    return str(secret)


def test_from_env_reads_password_from_file_and_builds_connection(monkeypatch, tmp_path):
    captured = {}

    class FakePsycopg:
        @staticmethod
        def connect(**kwargs):
            captured.update(kwargs)
            return Mock()

    monkeypatch.setitem(__import__("sys").modules, "psycopg", FakePsycopg)
    monkeypatch.setenv("TRUSTFORGE_DATABASE_PASSWORD_FILE", _write_password(tmp_path))
    monkeypatch.setenv("TRUSTFORGE_DATABASE_HOST", "/cloudsql/proj:region:inst")
    monkeypatch.delenv("TRUSTFORGE_DATABASE_PORT", raising=False)
    repo = PostgresRunRepository.from_env()
    repo._connect()
    assert captured["dbname"] == "trustforge_db"
    assert captured["user"] == "trustforge_app"
    assert captured["password"] == "s3cret"
    assert captured["host"] == "/cloudsql/proj:region:inst"
    assert captured["port"] == 5432


@pytest.mark.parametrize("env", [
    {"TRUSTFORGE_DATABASE_PASSWORD_FILE": "", "TRUSTFORGE_DATABASE_HOST": "/cloudsql/x"},
    {"TRUSTFORGE_DATABASE_HOST": ""},  # password file set below, host missing
])
def test_from_env_requires_password_file_and_host(monkeypatch, tmp_path, env):
    monkeypatch.setenv("TRUSTFORGE_DATABASE_PASSWORD_FILE",
                       env.get("TRUSTFORGE_DATABASE_PASSWORD_FILE", _write_password(tmp_path)))
    monkeypatch.setenv("TRUSTFORGE_DATABASE_HOST", env["TRUSTFORGE_DATABASE_HOST"])
    with pytest.raises(RuntimeError, match="configuration"):
        PostgresRunRepository.from_env()


@pytest.mark.parametrize("content", ["", "with\nnewline", "with\rcr"])
def test_from_env_rejects_bad_password_content(monkeypatch, tmp_path, content):
    monkeypatch.setenv("TRUSTFORGE_DATABASE_PASSWORD_FILE", _write_password(tmp_path, content))
    monkeypatch.setenv("TRUSTFORGE_DATABASE_HOST", "/cloudsql/x")
    with pytest.raises(RuntimeError, match="unavailable or invalid"):
        PostgresRunRepository.from_env()


@pytest.mark.parametrize("port", ["0", "abc", "70000", "-1"])
def test_from_env_rejects_bad_port(monkeypatch, tmp_path, port):
    monkeypatch.setenv("TRUSTFORGE_DATABASE_PASSWORD_FILE", _write_password(tmp_path))
    monkeypatch.setenv("TRUSTFORGE_DATABASE_HOST", "/cloudsql/x")
    monkeypatch.setenv("TRUSTFORGE_DATABASE_PORT", port)
    with pytest.raises(RuntimeError, match="unavailable or invalid"):
        PostgresRunRepository.from_env()


def test_missing_relation_is_not_initialized():
    conn = connection()
    conn.execute.side_effect = [Mock(fetchone=Mock(return_value=IDENTITY)), RuntimeError("missing relation")]
    with pytest.raises(RuntimeError, match="missing relation"):
        PostgresRunRepository(lambda: conn).check_ready()
    assert conn.execute.call_count == 2
    assert conn.execute.call_args.args[0].startswith("SELECT")


@pytest.mark.parametrize("readiness", [(True, True, True), (False, True, True),
                                        (True, False, True), (True, True, False)])
def test_readiness_requires_expected_types_and_write_privilege_without_writes(readiness):
    conn = connection()
    conn.execute.side_effect = [
        Mock(fetchone=Mock(return_value=IDENTITY)),
        Mock(fetchone=Mock(return_value=readiness)),
    ]
    repo = PostgresRunRepository(lambda: conn)
    if all(readiness):
        assert repo.check_ready() is True
    else:
        with pytest.raises(RuntimeError, match="schema or write access"):
            repo.check_ready()
    assert all(call.args[0].startswith("SELECT") for call in conn.execute.call_args_list)
    assert "has_column_privilege" in conn.execute.call_args.args[0]


@pytest.mark.parametrize("counts", [(1000, 0), (1, 30)])
def test_global_admission_denies_before_insert(counts):
    from trustforge.manual_postgres import StorageLimitError
    conn = connection()
    conn.execute.side_effect = [Mock(fetchone=Mock(return_value=IDENTITY)), Mock(), Mock(fetchone=Mock(return_value=counts))]
    with pytest.raises(StorageLimitError):
        PostgresRunRepository(lambda: conn).save_run({"run_id": str(uuid4()), "created_at": "2026-12-02T00:00:00+00:00"})
    assert not any(call.args[0].startswith("INSERT") for call in conn.execute.call_args_list)
    assert "pg_advisory_xact_lock" in conn.execute.call_args_list[1].args[0]
