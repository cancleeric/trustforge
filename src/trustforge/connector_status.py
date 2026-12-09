"""Credential boundary states for connector/runtime status (#1429).

Missing credentials and unavailable providers must be *visible as states* —
never silently flattened into "ready" or an empty success. This module
reports each credentialed connector's state using the #1424 source-state
taxonomy (`ready` / `credential-gated` / `archive-required` / `blocked`).

Security boundary (AC: no leaks):

- Status payloads carry the credential **environment variable name** and a
  boolean ``credential_present`` — never the credential value, never a
  credential file path. ``tests/test_connector_status.py`` proves serialized
  output cannot contain configured secret values or paths.
- All checks are pure ``os.environ`` reads plus the existing operator
  enable/disable mechanism (`ingestion.base._source_enabled`); no network
  calls, no secret-store reads, so this is safe on synchronous status paths.

Honest limitation: Whale Alert can also resolve its key from AWS SSM or a
key file (`whale_alert_secret`). This module reports it configured when the
env var, the key-file env pointer, or an explicit SSM parameter env override
is set; deployments relying on the built-in default SSM parameter should set
``TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER`` so the status reflects reality.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .commercial_evidence import SOURCE_STATES
from .ingestion.base import get_source_enabled

__all__ = [
    "CREDENTIALED_CONNECTORS",
    "ConnectorCredential",
    "connector_credential_statuses",
]


@dataclass(frozen=True)
class ConnectorCredential:
    """A connector that needs a credential before it can serve live data."""

    name: str
    provider: str
    credential_env: str
    # Additional env pointers that also count as "configured" (e.g. a key-file
    # path env or secret-store parameter env). Only their *presence* is read.
    auxiliary_env: tuple[str, ...] = ()
    # Real ingestion source names this credential gates. The connector is
    # ``blocked`` only when *every* one of them is disabled through the
    # operator mechanism (`ingestion.base.get_source_enabled`). Defaults to
    # the connector name itself.
    source_names: tuple[str, ...] = ()
    # When set, a blank value here means the connector is disabled because its
    # endpoint is unconfigured (not by operator action) — the blocked reason
    # names this env var instead.
    endpoint_env: str | None = None

    def effective_source_names(self) -> tuple[str, ...]:
        return self.source_names or (self.name,)


CREDENTIALED_CONNECTORS: tuple[ConnectorCredential, ...] = (
    ConnectorCredential(
        name="whale-alert",
        provider="Whale Alert",
        credential_env="WHALE_ALERT_API_KEY",
        auxiliary_env=(
            "TRUSTFORGE_WHALE_ALERT_API_KEY_FILE",
            "TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER",
        ),
    ),
    ConnectorCredential(
        name="arkham-intel",
        provider="Arkham",
        credential_env="ARKHAM_API_KEY",
    ),
    ConnectorCredential(
        name="coingecko",
        provider="CoinGecko",
        credential_env="COINGECKO_API_KEY",
        source_names=("coingecko-price", "coingecko-sentiment", "coingecko-dev"),
    ),
    ConnectorCredential(
        name="cryptopanic",
        provider="CryptoPanic",
        credential_env="CRYPTOPANIC_TOKEN",
    ),
    ConnectorCredential(
        name="hoyabit-ticker",
        provider="HOYA BIT",
        credential_env="TRUSTFORGE_HOYABIT_API_TOKEN",
        endpoint_env="TRUSTFORGE_HOYABIT_TICKER_URL",
    ),
)


def _credential_present(spec: ConnectorCredential, env: Mapping[str, str]) -> bool:
    if env.get(spec.credential_env, "").strip():
        return True
    return any(env.get(name, "").strip() for name in spec.auxiliary_env)


def connector_credential_statuses(
    env: Mapping[str, str] | None = None,
    *,
    enabled_fn: Callable[[str], bool] | None = None,
    archive_overrides: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Per-connector credential boundary states for runtime/API status.

    State precedence (first match wins):

    1. ``blocked`` — the operator disabled the connector (existing
       enable/disable mechanism); reason is non-secret.
    2. ``archive-required`` — licensing terms require an archived payload for
       the requested use (supplied via ``archive_overrides`` name→reason).
       Reasons MUST be static non-secret strings: never interpolate env
       values, credential material, or request input into them.
    3. ``credential-gated`` — the credential env (and any auxiliary pointer)
       is unset; the reason names the env var, never its value.
    4. ``ready`` — enabled and credential configured.
    """
    environ = os.environ if env is None else env
    is_enabled = get_source_enabled if enabled_fn is None else enabled_fn
    archive = archive_overrides or {}

    rows: list[dict[str, Any]] = []
    for spec in CREDENTIALED_CONNECTORS:
        present = _credential_present(spec, environ)
        row: dict[str, Any] = {
            "name": spec.name,
            "provider": spec.provider,
            "credential_env": spec.credential_env,
            "credential_present": present,
        }
        if not any(is_enabled(source) for source in spec.effective_source_names()):
            row["source_state"] = "blocked"
            if spec.endpoint_env and not environ.get(spec.endpoint_env, "").strip():
                row["state_reason"] = (
                    f"connector endpoint not configured: set {spec.endpoint_env}"
                )
            else:
                row["state_reason"] = "connector disabled by operator configuration"
        elif spec.name in archive:
            row["source_state"] = "archive-required"
            row["state_reason"] = archive[spec.name]
        elif not present:
            row["source_state"] = "credential-gated"
            row["state_reason"] = (
                f"set {spec.credential_env} to enable live {spec.provider} data"
            )
        else:
            row["source_state"] = "ready"
        if row["source_state"] not in SOURCE_STATES:
            raise ValueError(f"unknown source_state: {row['source_state']}")
        rows.append(row)
    return rows
