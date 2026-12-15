"""Runtime composition for the formal-run shared authority.

GCP production uses Cloud SQL PostgreSQL exclusively.  SQLite remains an explicit
single-host development/test adapter; the legacy DynamoDB adapter is retained for
adapter-level tests and explicit development use, never as a production fallback.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from .formal_run_idempotency import FormalRunIdempotencyStore, IdempotencyUnavailable
from .runtime_control import is_production_environment

_PRODUCTION_ENVIRONMENTS = {"prod", "production"}
_DEVELOPMENT_ENVIRONMENTS = {"test", "development"}


def _resolved_environment(environment: str | None) -> str:
    return (
        environment if environment is not None else os.getenv("TRUSTFORGE_ENV", "")
    ).strip().lower()


def _is_production(resolved_environment: str) -> bool:
    return is_production_environment() or resolved_environment in _PRODUCTION_ENVIRONMENTS


def formal_run_backend(
    *, environment: str | None = None, configured: str | None = None
) -> str:
    """Resolve the formal authority backend with explicit fail-closed rules.

    - ``postgres`` is mandatory in production.
    - ``sqlite`` is the default only for test/development.
    - ``dynamodb`` is legacy and only accepted outside production when explicitly
      selected.
    - Unknown/missing production configuration never silently falls back.
    """
    resolved = _resolved_environment(environment)
    backend = (
        configured
        if configured is not None
        else os.getenv("TRUSTFORGE_FORMAL_RUN_BACKEND", "")
    ).strip().lower()
    production = _is_production(resolved)
    if production:
        if backend != "postgres":
            raise IdempotencyUnavailable(
                "production formal-run authority must use the explicit postgres backend"
            )
        return "postgres"
    if resolved not in _DEVELOPMENT_ENVIRONMENTS:
        raise IdempotencyUnavailable(
            "formal-run environment must be explicitly test or development"
        )
    if backend in {"", "sqlite"}:
        return "sqlite"
    if backend in {"postgres", "dynamodb"}:
        return backend
    raise IdempotencyUnavailable("unsupported formal-run authority backend")


def formal_run_configured() -> bool:
    """Whether the formal worker should be composed in this process."""
    if os.getenv("TRUSTFORGE_FORMAL_RUN_BACKEND", "").strip():
        return True
    return any(
        os.getenv(name, "").strip()
        for name in (
            "TRUSTFORGE_FORMAL_RUN_SQLITE_PATH",
            "TRUSTFORGE_FORMAL_RUN_DYNAMODB_TABLE",
        )
    )


@lru_cache(maxsize=1)
def _formal_run_postgres_pool():
    """One bounded pool per process, shared by store and budget authority."""
    from .formal_run_postgres import make_formal_run_pool

    try:
        return make_formal_run_pool()
    except IdempotencyUnavailable:
        raise
    except Exception as exc:
        # Do not copy connection parameters/DSNs into the public error path.
        raise IdempotencyUnavailable("formal-run PostgreSQL pool is unavailable") from None


@lru_cache(maxsize=1)
def formal_run_rate_limit_store():
    """Shared formal admission limiter, using the same Cloud SQL pool."""
    from .formal_rate_limit_postgres import PostgresFormalRateLimitStore

    return PostgresFormalRateLimitStore(pool=_formal_run_postgres_pool())


def _legacy_dynamodb_resources():
    table = os.getenv("TRUSTFORGE_FORMAL_RUN_DYNAMODB_TABLE", "").strip()
    region = (
        os.getenv("AWS_REGION", "").strip()
        or os.getenv("AWS_DEFAULT_REGION", "").strip()
    )
    if not table or not region:
        raise IdempotencyUnavailable(
            "legacy DynamoDB formal-run authority is not configured"
        )
    try:
        import boto3

        client = boto3.client("dynamodb", region_name=region)
    except Exception as exc:
        raise IdempotencyUnavailable(
            "legacy DynamoDB formal-run authority is unavailable"
        ) from exc
    return client, table


def formal_run_store(
    *,
    environment: str | None = None,
    sqlite_path: str | Path | None = None,
    backend: str | None = None,
) -> FormalRunIdempotencyStore:
    """Build the authority selected by the trusted runtime environment."""
    resolved = _resolved_environment(environment)
    selected = formal_run_backend(environment=resolved, configured=backend)

    if selected == "postgres":
        from .formal_run_idempotency_postgres import PostgresFormalRunIdempotencyStore

        try:
            return PostgresFormalRunIdempotencyStore(
                pool=_formal_run_postgres_pool(), environment=resolved
            )
        except IdempotencyUnavailable:
            raise
        except Exception as exc:
            raise IdempotencyUnavailable(
                "formal-run PostgreSQL authority is unavailable"
            ) from None

    if selected == "dynamodb":
        from .formal_run_idempotency_dynamodb import DynamoDbFormalRunIdempotencyStore

        client, table = _legacy_dynamodb_resources()
        return DynamoDbFormalRunIdempotencyStore(client, table_name=table)

    configured_path = (
        str(sqlite_path)
        if sqlite_path is not None
        else os.getenv("TRUSTFORGE_FORMAL_RUN_SQLITE_PATH", "").strip()
    )
    if not configured_path:
        raise IdempotencyUnavailable(
            "development formal-run SQLite authority path is not configured"
        )
    if configured_path != ":memory:" and not Path(configured_path).is_absolute():
        raise IdempotencyUnavailable(
            "development formal-run SQLite authority path must be absolute"
        )
    from .formal_run_idempotency_sqlite import SqliteFormalRunIdempotencyStore

    return SqliteFormalRunIdempotencyStore(
        configured_path, environment=resolved
    )


def _secret(name: str, *, allow_ssm: bool | None = None) -> bytes:
    value = os.getenv(name, "").encode("utf-8")
    if len(value) >= 32:
        return value
    if allow_ssm is None:
        resolved = _resolved_environment(None)
        selected = os.getenv("TRUSTFORGE_FORMAL_RUN_BACKEND", "").strip().lower()
        allow_ssm = not (_is_production(resolved) or selected == "postgres")
    if allow_ssm:
        # Legacy/local only.  Production PostgreSQL must receive every active
        # authority secret from Secret Manager via env.
        from .ssm_params import get_runtime_token

        ssm_value = get_runtime_token(name)
        if ssm_value and len(ssm_value) >= 32:
            return ssm_value.encode("utf-8")
        raise IdempotencyUnavailable(
            f"{name} must contain at least 32 bytes (env or SSM under TRUSTFORGE_TOKEN_SSM_PREFIX)"
        )
    raise IdempotencyUnavailable(
        f"{name} must be configured with at least 32 bytes via Secret Manager/env"
    )


_SECRET_KEY_ID = re.compile(r"^[A-Za-z][A-Za-z0-9._:-]{0,127}$")


def _secret_keyring(
    *,
    label: str,
    single_env: str,
    keyring_env: str,
    active_id_env: str,
    default_id: str,
    allow_ssm: bool,
    require_keyring: bool = False,
) -> tuple[str, bytes, tuple[tuple[str, bytes], ...]]:
    """Load the active secret plus explicit rotation-overlap keys.

    The singular env is the legacy one-key contract.  Deployments that need
    rotation inject a JSON keyring under the plural env and select the active
    id via the existing key-id env.  Every key in the ring is trusted runtime
    configuration; no request input can add one.  GCP production/PostgreSQL
    passes ``allow_ssm=False`` so neither the keyring nor the active key can
    silently fall back to the retired AWS SSM path.
    """
    raw_active = os.getenv(active_id_env)
    active_id = raw_active.strip() if raw_active is not None else default_id
    if not active_id or _SECRET_KEY_ID.fullmatch(active_id) is None:
        raise IdempotencyUnavailable(f"{label} active key id is invalid")
    if require_keyring and (raw_active is None or not raw_active.strip()):
        raise IdempotencyUnavailable(
            f"{label} production keyring requires an explicit active key id"
        )

    raw = os.getenv(keyring_env, "").strip()
    if require_keyring and not raw:
        raise IdempotencyUnavailable(
            f"{label} production keyring is required"
        )
    if not raw and allow_ssm:
        from .ssm_params import get_runtime_token

        ssm_value = get_runtime_token(keyring_env)
        if ssm_value:
            raw = ssm_value.strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise IdempotencyUnavailable(f"{label} keyring is invalid") from exc
        if not isinstance(parsed, dict) or not parsed:
            raise IdempotencyUnavailable(f"{label} keyring is invalid")
        entries: list[tuple[str, bytes]] = []
        seen_secrets: set[bytes] = set()
        for key_id, value in parsed.items():
            if not isinstance(key_id, str) or _SECRET_KEY_ID.fullmatch(key_id) is None:
                raise IdempotencyUnavailable(f"{label} keyring has an invalid key id")
            if not isinstance(value, str):
                raise IdempotencyUnavailable(f"{label} keyring is invalid")
            secret = value.encode("utf-8")
            if len(secret) < 32:
                raise IdempotencyUnavailable(
                    f"{label} key must contain at least 32 bytes"
                )
            if secret in seen_secrets:
                raise IdempotencyUnavailable(
                    f"{label} keyring has duplicate secret values"
                )
            seen_secrets.add(secret)
            entries.append((key_id, secret))
        by_id = dict(entries)
        if active_id not in by_id:
            raise IdempotencyUnavailable(
                f"{label} active key id is missing from keyring"
            )
        previous = tuple(item for item in entries if item[0] != active_id)
        return active_id, by_id[active_id], previous

    return active_id, _secret(single_env, allow_ssm=allow_ssm), ()


def _formal_budget_authority(environment: str, *, backend: str | None = None):
    resolved = _resolved_environment(environment)
    selected = formal_run_backend(environment=resolved, configured=backend)

    if selected == "postgres":
        from .formal_budget_reservation_postgres import PostgresFormalBudgetAuthority

        try:
            return PostgresFormalBudgetAuthority(
                pool=_formal_run_postgres_pool(), environment=resolved
            )
        except IdempotencyUnavailable:
            raise
        except Exception as exc:
            raise IdempotencyUnavailable(
                "formal-run PostgreSQL budget authority is unavailable"
            ) from None

    if selected == "dynamodb":
        from .formal_budget_reservation import DynamoDbFormalBudgetAuthority

        try:
            client, table = _legacy_dynamodb_resources()
            return DynamoDbFormalBudgetAuthority(client, table_name=table)
        except Exception as exc:
            raise IdempotencyUnavailable("legacy formal budget authority unavailable") from exc

    from .formal_budget_reservation import SqliteFormalBudgetAuthority

    budget_path = os.getenv("TRUSTFORGE_FORMAL_BUDGET_SQLITE_PATH", "").strip()
    if not budget_path or not Path(budget_path).is_absolute():
        raise IdempotencyUnavailable("formal budget authority path is unavailable")
    return SqliteFormalBudgetAuthority(budget_path, environment=resolved)


@lru_cache(maxsize=1)
def formal_run_coordinator():
    """Compose the HTTP coordinator with a tokenized budget authority."""
    from . import budget_guard
    from .analysis_flow import AnalysisFlow
    from .formal_run_coordinator import FormalRunCoordinator, FormalRunSecrets

    environment = _resolved_environment(None)
    selected = formal_run_backend(environment=environment)
    analysis_backend = os.getenv("ANALYSIS_BACKEND", "sqlite").strip().lower()
    if (selected == "postgres") != (analysis_backend == "postgres"):
        raise IdempotencyUnavailable(
            "formal-run authority and shared analysis projection backends must match"
        )
    store = formal_run_store(environment=environment, backend=selected)

    if selected == "postgres":
        flow = AnalysisFlow()
    else:
        flow_path = os.getenv("TRUSTFORGE_SHARED_ANALYSIS_DB_PATH", "").strip()
        if not flow_path or not Path(flow_path).is_absolute():
            raise IdempotencyUnavailable("shared analysis projection path is unavailable")
        flow = AnalysisFlow(flow_path)

    budget = _formal_budget_authority(environment, backend=selected)
    allow_ssm = selected != "postgres"
    require_keyring = _is_production(environment)

    def reserve(operation_id: str):
        return budget.reserve(
            reservation_id="br_" + hashlib.sha256(operation_id.encode()).hexdigest()[:32],
            # Formal settled spend lives inside the token authority. Feed only
            # legacy/non-formal ledger spend so both paths share one cap
            # without counting formal receipts twice.
            spent=Decimal(str(budget_guard.daily_nonformal_cost_usd())),
            cost=Decimal(str(budget_guard.request_max_cost_usd())),
            cap=Decimal(str(budget_guard.daily_cap_usd())),
            now=datetime.now(timezone.utc),
        )

    caller_key_id, caller_secret, caller_previous = _secret_keyring(
        label="caller",
        single_env="TRUSTFORGE_FORMAL_CALLER_SECRET",
        keyring_env="TRUSTFORGE_FORMAL_CALLER_SECRETS",
        active_id_env="TRUSTFORGE_FORMAL_CALLER_KEY_ID",
        default_id="caller-v1",
        allow_ssm=allow_ssm,
        require_keyring=require_keyring,
    )
    idempotency_key_id, idempotency_secret, idempotency_previous = _secret_keyring(
        label="idempotency",
        single_env="TRUSTFORGE_FORMAL_IDEMPOTENCY_SECRET",
        keyring_env="TRUSTFORGE_FORMAL_IDEMPOTENCY_SECRETS",
        active_id_env="TRUSTFORGE_FORMAL_IDEMPOTENCY_KEY_ID",
        default_id="key-v1",
        allow_ssm=allow_ssm,
        require_keyring=require_keyring,
    )
    retention_key_id, retention_secret, retention_previous = _secret_keyring(
        label="retention",
        single_env="TRUSTFORGE_FORMAL_RETENTION_SECRET",
        keyring_env="TRUSTFORGE_FORMAL_RETENTION_SECRETS",
        active_id_env="TRUSTFORGE_FORMAL_RETENTION_KEY_ID",
        default_id="retention-v1",
        allow_ssm=allow_ssm,
        require_keyring=require_keyring,
    )
    fingerprint_key_id, fingerprint_secret, fingerprint_previous = _secret_keyring(
        label="fingerprint",
        single_env="TRUSTFORGE_FORMAL_FINGERPRINT_SECRET",
        keyring_env="TRUSTFORGE_FORMAL_FINGERPRINT_SECRETS",
        active_id_env="TRUSTFORGE_FORMAL_FINGERPRINT_KEY_ID",
        default_id="fingerprint-v1",
        allow_ssm=allow_ssm,
        require_keyring=require_keyring,
    )
    content_key_id, content_secret, content_previous = _secret_keyring(
        label="content",
        single_env="TRUSTFORGE_FORMAL_CONTENT_SECRET",
        keyring_env="TRUSTFORGE_FORMAL_CONTENT_SECRETS",
        active_id_env="TRUSTFORGE_FORMAL_CONTENT_KEY_ID",
        default_id="content-v1",
        allow_ssm=allow_ssm,
        require_keyring=require_keyring,
    )

    return FormalRunCoordinator(
        store=store,
        flow=flow,
        secrets=FormalRunSecrets(
            caller_secret=caller_secret,
            caller_key_id=caller_key_id,
            idempotency_secret=idempotency_secret,
            idempotency_key_id=idempotency_key_id,
            retention_locator_secret=retention_secret,
            fingerprint_secret=fingerprint_secret,
            fingerprint_key_id=fingerprint_key_id,
            content_secret=content_secret,
            content_key_id=content_key_id,
            retention_key_id=retention_key_id,
            caller_previous=caller_previous,
            idempotency_previous=idempotency_previous,
            retention_previous=retention_previous,
            fingerprint_previous=fingerprint_previous,
            content_previous=content_previous,
        ),
        reserve_budget=reserve,
        release_budget=lambda token: budget.release(token),
    )


def formal_run_worker(flow):
    """Compose the daemon worker against the same durable authorities as HTTP."""
    from .formal_run_worker import FormalRunWorker

    environment = _resolved_environment(None)
    selected = formal_run_backend(environment=environment)
    flow_backend = str(getattr(flow, "backend", "sqlite")).strip().lower()
    if (selected == "postgres") != (flow_backend == "postgres"):
        raise IdempotencyUnavailable(
            "formal-run worker authority and shared analysis projection backends must match"
        )
    store = formal_run_store(environment=environment, backend=selected)
    budget = _formal_budget_authority(environment, backend=selected)
    return FormalRunWorker(
        store=store,
        queue=flow,
        execute=flow.dispatch_formal_projection,
        reconcile=flow.reconcile_formal_projection,
        settle_budget=budget.settle,
        budget_authority=budget,
    )
