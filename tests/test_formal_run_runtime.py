from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

import trustforge.formal_run_runtime as runtime
from trustforge.formal_run_coordinator import FormalRunCoordinator
from trustforge.formal_run_idempotency import IdempotencyUnavailable
from trustforge.formal_run_idempotency_dynamodb import DynamoDbFormalRunIdempotencyStore
from trustforge.formal_run_idempotency_sqlite import SqliteFormalRunIdempotencyStore
from trustforge.formal_run_runtime import (
    _formal_budget_authority,
    _secret,
    _secret_keyring,
    formal_run_backend,
    formal_run_configured,
    formal_run_coordinator,
    formal_run_store,
    formal_run_worker,
)


@pytest.fixture(autouse=True)
def _isolate_runtime_environment(monkeypatch):
    for name in (
        "TRUSTFORGE_ENV",
        "CACHE_BACKEND",
        "AWS_REGION",
        "AWS_DEFAULT_REGION",
        "ANALYSIS_BACKEND",
        "TRUSTFORGE_FORMAL_RUN_BACKEND",
        "TRUSTFORGE_FORMAL_RUN_SQLITE_PATH",
        "TRUSTFORGE_FORMAL_BUDGET_SQLITE_PATH",
        "TRUSTFORGE_FORMAL_RUN_DYNAMODB_TABLE",
        "TRUSTFORGE_SHARED_ANALYSIS_DB_PATH",
        "TRUSTFORGE_DATABASE_PASSWORD_FILE",
        "TRUSTFORGE_DATABASE_HOST",
        "TRUSTFORGE_DATABASE_PORT",
        "TRUSTFORGE_FORMAL_RUN_DB_POOL_SIZE",
        "TRUSTFORGE_FORMAL_CALLER_SECRETS",
        "TRUSTFORGE_FORMAL_IDEMPOTENCY_SECRETS",
        "TRUSTFORGE_FORMAL_RETENTION_SECRETS",
        "TRUSTFORGE_FORMAL_FINGERPRINT_SECRETS",
        "TRUSTFORGE_FORMAL_CONTENT_SECRETS",
        "TRUSTFORGE_FORMAL_CALLER_KEY_ID",
        "TRUSTFORGE_FORMAL_IDEMPOTENCY_KEY_ID",
        "TRUSTFORGE_FORMAL_RETENTION_KEY_ID",
        "TRUSTFORGE_FORMAL_FINGERPRINT_KEY_ID",
        "TRUSTFORGE_FORMAL_CONTENT_KEY_ID",
        "TRUSTFORGE_TOKEN_SSM_PREFIX",
    ):
        monkeypatch.delenv(name, raising=False)
    runtime.formal_run_coordinator.cache_clear()
    yield
    runtime.formal_run_coordinator.cache_clear()


def test_development_factory_requires_explicit_absolute_sqlite_path(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TRUSTFORGE_ENV", "development")
    with pytest.raises(IdempotencyUnavailable, match="path is not configured"):
        formal_run_store()
    with pytest.raises(IdempotencyUnavailable, match="absolute"):
        formal_run_store(sqlite_path="relative.db")
    store = formal_run_store(sqlite_path=tmp_path / "formal.db")
    assert isinstance(store, SqliteFormalRunIdempotencyStore)


def test_unknown_environment_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setenv("TRUSTFORGE_ENV", "staging")
    with pytest.raises(IdempotencyUnavailable, match="explicitly"):
        formal_run_store(sqlite_path=tmp_path / "formal.db")


def test_production_requires_explicit_postgres_backend(monkeypatch, tmp_path):
    monkeypatch.setenv("TRUSTFORGE_ENV", "production")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_SQLITE_PATH", str(tmp_path / "formal.db"))
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_DYNAMODB_TABLE", "formal-authority")
    for backend in ("", "sqlite", "dynamodb"):
        if backend:
            monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_BACKEND", backend)
        else:
            monkeypatch.delenv("TRUSTFORGE_FORMAL_RUN_BACKEND", raising=False)
        with pytest.raises(IdempotencyUnavailable, match="postgres backend"):
            formal_run_store()
        assert not (tmp_path / "formal.db").exists()


def test_cache_backend_dynamodb_is_production_for_formal_selection(monkeypatch):
    monkeypatch.setenv("CACHE_BACKEND", "dynamodb")
    with pytest.raises(IdempotencyUnavailable, match="postgres backend"):
        formal_run_backend()


@pytest.mark.parametrize(
    ("environment", "configured", "expected"),
    [
        ("development", "", "sqlite"),
        ("test", "sqlite", "sqlite"),
        ("development", "postgres", "postgres"),
        ("development", "dynamodb", "dynamodb"),
        ("prod", "postgres", "postgres"),
    ],
)
def test_backend_matrix_outside_production(environment, configured, expected):
    assert (
        formal_run_backend(environment=environment, configured=configured)
        == expected
    )


def test_unknown_backend_is_rejected():
    with pytest.raises(IdempotencyUnavailable, match="unsupported"):
        formal_run_backend(environment="development", configured="postgresql")


def test_production_postgres_store_and_budget_share_pool(monkeypatch):
    monkeypatch.setenv("TRUSTFORGE_ENV", "production")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_BACKEND", "postgres")
    calls = []
    pool = object()

    class FakeStore:
        def __init__(self, *, pool, environment):
            calls.append(("store", pool, environment))

    class FakeBudget:
        def __init__(self, *, pool, environment):
            calls.append(("budget", pool, environment))

    monkeypatch.setattr(runtime, "_formal_run_postgres_pool", lambda: pool)
    monkeypatch.setattr(
        "trustforge.formal_run_idempotency_postgres.PostgresFormalRunIdempotencyStore",
        FakeStore,
    )
    monkeypatch.setattr(
        "trustforge.formal_budget_reservation_postgres.PostgresFormalBudgetAuthority",
        FakeBudget,
    )

    assert isinstance(formal_run_store(), FakeStore)
    assert isinstance(_formal_budget_authority("production"), FakeBudget)
    assert calls == [
        ("store", pool, "production"),
        ("budget", pool, "production"),
    ]


def test_production_postgres_missing_database_configuration_fails_closed(monkeypatch):
    monkeypatch.setenv("TRUSTFORGE_ENV", "production")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_BACKEND", "postgres")
    with pytest.raises(IdempotencyUnavailable, match="PostgreSQL"):
        formal_run_store()


def test_development_explicit_dynamodb_is_legacy_only(monkeypatch):
    monkeypatch.setenv("TRUSTFORGE_ENV", "development")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_BACKEND", "dynamodb")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_DYNAMODB_TABLE", "formal-authority")
    monkeypatch.setenv("AWS_REGION", "ap-northeast-1")

    class Client:
        get_item = put_item = update_item = delete_item = transact_write_items = (
            lambda self, **_kwargs: {}
        )

    monkeypatch.setattr("boto3.client", lambda *_args, **_kwargs: Client())
    assert isinstance(formal_run_store(), DynamoDbFormalRunIdempotencyStore)


def test_secret_prefers_env_when_present(monkeypatch):
    monkeypatch.setenv("TEST_FORMAL_SECRET", "x" * 40)
    assert _secret("TEST_FORMAL_SECRET") == b"x" * 40


def test_secret_falls_back_to_ssm_when_env_absent(monkeypatch):
    from trustforge import ssm_params

    monkeypatch.setattr(ssm_params, "get_runtime_token", lambda name: "y" * 50)
    assert _secret("TEST_FORMAL_SECRET") == b"y" * 50


def test_secret_fails_closed_when_env_and_ssm_absent(monkeypatch):
    from trustforge import ssm_params

    monkeypatch.setattr(ssm_params, "get_runtime_token", lambda name: None)
    with pytest.raises(IdempotencyUnavailable, match="32 bytes"):
        _secret("TEST_FORMAL_SECRET")


@pytest.mark.parametrize(
    ("environment", "backend"),
    [
        ("production", ""),
        ("development", "postgres"),
        ("production", "postgres"),
    ],
)
def test_secret_never_uses_ssm_in_production_or_postgres(
    monkeypatch, environment, backend
):
    from trustforge import ssm_params

    monkeypatch.setenv("TRUSTFORGE_ENV", environment)
    if backend:
        monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_BACKEND", backend)
    monkeypatch.setattr(
        ssm_params,
        "get_runtime_token",
        lambda name: (_ for _ in ()).throw(
            AssertionError("production/postgres must not read AWS SSM")
        ),
    )
    with pytest.raises(IdempotencyUnavailable, match="32 bytes"):
        _secret("TEST_FORMAL_SECRET")


def test_secret_keyring_loads_active_and_previous_keys(monkeypatch):
    monkeypatch.setenv(
        "TEST_SECRETS",
        json.dumps({"v1": "a" * 32, "v2": "b" * 32, "v3": "c" * 32}),
    )
    monkeypatch.setenv("TEST_ACTIVE", "v2")
    active, secret, previous = _secret_keyring(
        label="test",
        single_env="TEST_SINGLE",
        keyring_env="TEST_SECRETS",
        active_id_env="TEST_ACTIVE",
        default_id="v2",
        allow_ssm=False,
    )
    assert active == "v2"
    assert secret == b"b" * 32
    assert previous == (("v1", b"a" * 32), ("v3", b"c" * 32))


@pytest.mark.parametrize(
    "raw",
    [
        "not-json",
        "{}",
        json.dumps({"v1": "a" * 31}),
        json.dumps({"v1": "a" * 32, "v2": "a" * 32}),
        json.dumps({"bad key": "a" * 32, "v2": "b" * 32}),
    ],
)
def test_secret_keyring_rejects_invalid_configuration(monkeypatch, raw):
    monkeypatch.setenv("TEST_SECRETS", raw)
    monkeypatch.setenv("TEST_ACTIVE", "v2")
    with pytest.raises(IdempotencyUnavailable):
        _secret_keyring(
            label="test",
            single_env="TEST_SINGLE",
            keyring_env="TEST_SECRETS",
            active_id_env="TEST_ACTIVE",
            default_id="v2",
            allow_ssm=False,
        )


def test_secret_keyring_requires_active_key_in_keyring(monkeypatch):
    monkeypatch.setenv("TEST_SECRETS", json.dumps({"v1": "a" * 32}))
    monkeypatch.setenv("TEST_ACTIVE", "v2")
    with pytest.raises(IdempotencyUnavailable, match="missing from keyring"):
        _secret_keyring(
            label="test",
            single_env="TEST_SINGLE",
            keyring_env="TEST_SECRETS",
            active_id_env="TEST_ACTIVE",
            default_id="v2",
            allow_ssm=False,
        )


def test_secret_keyring_never_reads_ssm_when_disabled(monkeypatch):
    from trustforge import ssm_params

    monkeypatch.setattr(
        ssm_params,
        "get_runtime_token",
        lambda name: (_ for _ in ()).throw(
            AssertionError("disabled SSM fallback must not be called")
        ),
    )
    with pytest.raises(IdempotencyUnavailable, match="32 bytes"):
        _secret_keyring(
            label="test",
            single_env="TEST_SINGLE",
            keyring_env="TEST_SECRETS",
            active_id_env="TEST_ACTIVE",
            default_id="v2",
            allow_ssm=False,
        )


def test_production_keyring_requires_plural_and_explicit_active_id(monkeypatch):
    with pytest.raises(IdempotencyUnavailable, match="production keyring"):
        _secret_keyring(
            label="test",
            single_env="TEST_SINGLE",
            keyring_env="TEST_SECRETS",
            active_id_env="TEST_ACTIVE",
            default_id="v2",
            allow_ssm=False,
            require_keyring=True,
        )
    monkeypatch.setenv("TEST_SECRETS", json.dumps({"v2": "b" * 32}))
    with pytest.raises(IdempotencyUnavailable, match="explicit active key id"):
        _secret_keyring(
            label="test",
            single_env="TEST_SINGLE",
            keyring_env="TEST_SECRETS",
            active_id_env="TEST_ACTIVE",
            default_id="v2",
            allow_ssm=False,
            require_keyring=True,
        )
    monkeypatch.setenv("TEST_ACTIVE", "v2")
    active, secret, previous = _secret_keyring(
        label="test",
        single_env="TEST_SINGLE",
        keyring_env="TEST_SECRETS",
        active_id_env="TEST_ACTIVE",
        default_id="v2",
        allow_ssm=False,
        require_keyring=True,
    )
    assert (active, secret, previous) == ("v2", b"b" * 32, ())


def test_runtime_coordinator_uses_keyring_env(monkeypatch):
    monkeypatch.setenv("TRUSTFORGE_ENV", "production")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_BACKEND", "postgres")
    monkeypatch.setenv("ANALYSIS_BACKEND", "postgres")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_CALLER_KEY_ID", "caller-v2")
    monkeypatch.setenv(
        "TRUSTFORGE_FORMAL_CALLER_SECRETS",
        json.dumps({"caller-v1": "c" * 32, "caller-v2": "d" * 32}),
    )
    calls = []
    flow_calls = []
    _patch_coordinator_dependencies(
        monkeypatch, calls=calls, flow_calls=flow_calls
    )
    coordinator = formal_run_coordinator()
    assert coordinator._secrets.caller_key_id == "caller-v2"
    assert coordinator._secrets.caller_secret == b"d" * 32
    assert coordinator._secrets.caller_previous == (("caller-v1", b"c" * 32),)


def test_formal_run_configured_detects_backend_or_legacy(monkeypatch):
    assert not formal_run_configured()
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_BACKEND", "postgres")
    assert formal_run_configured()
    monkeypatch.delenv("TRUSTFORGE_FORMAL_RUN_BACKEND")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_SQLITE_PATH", "/tmp/formal.db")
    assert formal_run_configured()
    monkeypatch.delenv("TRUSTFORGE_FORMAL_RUN_SQLITE_PATH")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_DYNAMODB_TABLE", "formal-authority")
    assert formal_run_configured()


def _patch_coordinator_dependencies(monkeypatch, *, calls, flow_calls, keyrings=True):
    store = object()
    budget = SimpleNamespace(release=lambda _token: True)

    def store_factory(**kwargs):
        calls.append(("store", kwargs))
        return store

    def budget_factory(environment, **kwargs):
        calls.append(("budget", environment, kwargs))
        return budget

    class FakeFlow:
        def __init__(self, *args, **kwargs):
            flow_calls.append(args)
            self.backend = "postgres"

    monkeypatch.setattr(runtime, "formal_run_store", store_factory)
    monkeypatch.setattr(runtime, "_formal_budget_authority", budget_factory)
    monkeypatch.setattr(
        "trustforge.analysis_flow.AnalysisFlow",
        FakeFlow,
    )
    monkeypatch.setattr(
        runtime,
        "_secret",
        lambda name, **kwargs: b"s" * 32,
    )
    if keyrings:
        for label, active in (
            ("caller", "caller-v1"), ("idempotency", "key-v1"),
            ("retention", "retention-v1"), ("fingerprint", "fingerprint-v1"),
            ("content", "content-v1"),
        ):
            if not os.getenv(f"TRUSTFORGE_FORMAL_{label.upper()}_SECRETS"):
                monkeypatch.setenv(
                    f"TRUSTFORGE_FORMAL_{label.upper()}_SECRETS",
                    json.dumps({active: (label[0] + "x" * 31)}),
                )
            if not os.getenv(f"TRUSTFORGE_FORMAL_{label.upper()}_KEY_ID"):
                monkeypatch.setenv(f"TRUSTFORGE_FORMAL_{label.upper()}_KEY_ID", active)
    return store, budget


def test_coordinator_uses_postgres_projection_without_absolute_path(monkeypatch):
    monkeypatch.setenv("TRUSTFORGE_ENV", "production")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_BACKEND", "postgres")
    monkeypatch.setenv("ANALYSIS_BACKEND", "postgres")
    calls = []
    flow_calls = []
    _patch_coordinator_dependencies(
        monkeypatch, calls=calls, flow_calls=flow_calls
    )
    coordinator = formal_run_coordinator()
    assert isinstance(coordinator, FormalRunCoordinator)
    assert flow_calls == [()]
    assert calls[0][0] == "store"
    assert calls[0][1] == {"environment": "production", "backend": "postgres"}
    assert calls[1] == ("budget", "production", {"backend": "postgres"})


def test_coordinator_rejects_mismatched_projection_backend(monkeypatch):
    monkeypatch.setenv("TRUSTFORGE_ENV", "production")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_BACKEND", "postgres")
    monkeypatch.setenv("ANALYSIS_BACKEND", "sqlite")
    with pytest.raises(IdempotencyUnavailable, match="backends must match"):
        formal_run_coordinator()


def test_sqlite_coordinator_keeps_absolute_shared_path_contract(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TRUSTFORGE_ENV", "development")
    monkeypatch.setenv("ANALYSIS_BACKEND", "sqlite")
    calls = []
    flow_calls = []
    _patch_coordinator_dependencies(
        monkeypatch, calls=calls, flow_calls=flow_calls
    )
    with pytest.raises(IdempotencyUnavailable, match="projection path is unavailable"):
        formal_run_coordinator()

    shared_path = tmp_path / "shared.sqlite3"
    monkeypatch.setenv("TRUSTFORGE_SHARED_ANALYSIS_DB_PATH", str(shared_path))
    coordinator = formal_run_coordinator()
    assert isinstance(coordinator, FormalRunCoordinator)
    assert flow_calls == [(str(shared_path),)]


def test_formal_worker_requires_matching_projection_backend(monkeypatch):
    monkeypatch.setenv("TRUSTFORGE_ENV", "production")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_BACKEND", "postgres")
    flow = SimpleNamespace(
        backend="sqlite",
        dispatch_formal_projection=lambda *_args: None,
        reconcile_formal_projection=lambda *_args: ("unknown", None),
    )
    with pytest.raises(IdempotencyUnavailable, match="backends must match"):
        formal_run_worker(flow)


def test_formal_worker_composes_postgres_authorities(monkeypatch):
    monkeypatch.setenv("TRUSTFORGE_ENV", "production")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_BACKEND", "postgres")
    store = object()
    budget = SimpleNamespace(settle=lambda _reservation, _cost: True)
    store_calls = []
    budget_calls = []

    def store_factory(**kwargs):
        store_calls.append(kwargs)
        return store

    def budget_factory(environment, **kwargs):
        budget_calls.append((environment, kwargs))
        return budget

    monkeypatch.setattr(runtime, "formal_run_store", store_factory)
    monkeypatch.setattr(runtime, "_formal_budget_authority", budget_factory)
    flow = SimpleNamespace(
        backend="postgres",
        dispatch_formal_projection=lambda *_args: None,
        reconcile_formal_projection=lambda *_args: ("unknown", None),
    )
    worker = formal_run_worker(flow)
    assert worker is not None
    assert store_calls == [{"environment": "production", "backend": "postgres"}]
    assert budget_calls == [("production", {"backend": "postgres"})]


def test_run_analysis_flow_starts_formal_worker_for_postgres_backend(
    monkeypatch, capsys
):
    from scripts import run_analysis_flow

    class Flow:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

        def reconcile_runtime(self):
            return {}

        def adopt_pending(self):
            pass

        def reap_stale_running(self):
            pass

        def adopt_due_retries(self):
            pass

        def drain_status(self):
            return {
                "pending_jobs": 0,
                "retry_queued": 0,
                "unfinished_tasks": 0,
                "live_timers": 0,
                "next_retry_at": None,
            }

        def join(self, timeout=None):
            return True

        def stop(self):
            pass

    formal_calls = []

    class Formal:
        def reconcile_staged(self):
            formal_calls.append("reconcile_staged")

        def run_once(self):
            formal_calls.append("run_once")
            return "idle" if formal_calls.count("run_once") > 1 else "completed"

    monkeypatch.setattr(run_analysis_flow, "AnalysisFlow", Flow)
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_BACKEND", "postgres")
    monkeypatch.setattr(
        "trustforge.formal_run_runtime.formal_run_worker",
        lambda flow: Formal(),
    )
    monkeypatch.setattr("sys.argv", ["run_analysis_flow.py", "--reconcile-once"])
    assert run_analysis_flow.main() == 0
    assert formal_calls == ["reconcile_staged", "run_once", "run_once"]
    assert json.loads(capsys.readouterr().out)["formal_processed"] == 1


def test_production_coordinator_requires_all_keyrings(monkeypatch):
    monkeypatch.setenv("TRUSTFORGE_ENV", "production")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_BACKEND", "postgres")
    monkeypatch.setenv("ANALYSIS_BACKEND", "postgres")
    calls = []
    flow_calls = []
    _patch_coordinator_dependencies(
        monkeypatch, calls=calls, flow_calls=flow_calls, keyrings=False
    )
    with pytest.raises(IdempotencyUnavailable, match="production keyring"):
        formal_run_coordinator()
