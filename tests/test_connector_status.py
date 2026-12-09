"""Credential boundary state tests (#1429).

Missing credentials and unavailable providers surface as states — never as
"ready" or empty success — and status payloads never leak credential values
or credential file paths.
"""
from __future__ import annotations

import json

import pytest

from trustforge.commercial_evidence import SOURCE_STATES
from trustforge.connector_status import (
    CREDENTIALED_CONNECTORS,
    connector_credential_statuses,
)


@pytest.fixture()
def clean_env() -> dict[str, str]:
    """An environment with every credentialed connector's env vars unset."""
    env: dict[str, str] = {}
    for spec in CREDENTIALED_CONNECTORS:
        env[spec.credential_env] = ""
        for name in spec.auxiliary_env:
            env[name] = ""
    return env


def _by_name(rows: list[dict]) -> dict[str, dict]:
    return {row["name"]: row for row in rows}


def test_missing_api_keys_surface_as_credential_gated_not_ready(clean_env) -> None:
    rows = connector_credential_statuses(clean_env, enabled_fn=lambda name: True)
    assert len(rows) == len(CREDENTIALED_CONNECTORS)
    for row in rows:
        assert row["source_state"] == "credential-gated"
        assert row["credential_present"] is False
        # Reason names the env var so operators can act, without any value.
        assert row["credential_env"] in row["state_reason"]


def test_configured_credential_surfaces_ready(clean_env) -> None:
    clean_env["ARKHAM_API_KEY"] = "ark-secret-value"
    rows = _by_name(
        connector_credential_statuses(clean_env, enabled_fn=lambda name: True)
    )
    assert rows["arkham-intel"]["source_state"] == "ready"
    assert rows["arkham-intel"]["credential_present"] is True
    assert "state_reason" not in rows["arkham-intel"]
    # Everything still unconfigured stays credential-gated.
    assert rows["whale-alert"]["source_state"] == "credential-gated"


def test_auxiliary_env_pointer_counts_as_configured(clean_env) -> None:
    clean_env["TRUSTFORGE_WHALE_ALERT_API_KEY_FILE"] = "/run/secrets/whale"
    rows = _by_name(
        connector_credential_statuses(clean_env, enabled_fn=lambda name: True)
    )
    assert rows["whale-alert"]["source_state"] == "ready"
    assert rows["whale-alert"]["credential_present"] is True


def test_operator_disabled_connector_surfaces_blocked_with_non_secret_reason(
    clean_env,
) -> None:
    clean_env["COINGECKO_API_KEY"] = "cg-secret-value"
    rows = _by_name(
        connector_credential_statuses(
            clean_env, enabled_fn=lambda name: name != "coingecko"
        )
    )
    row = rows["coingecko"]
    assert row["source_state"] == "blocked"
    assert row["state_reason"] == "connector disabled by operator configuration"
    # Blocked wins over credential state and never echoes the key.
    assert "cg-secret-value" not in json.dumps(row)


def test_disabled_wins_over_missing_credential(clean_env) -> None:
    rows = _by_name(
        connector_credential_statuses(
            clean_env, enabled_fn=lambda name: name != "arkham-intel"
        )
    )
    assert rows["arkham-intel"]["source_state"] == "blocked"


def test_archive_required_transition_carries_reason(clean_env) -> None:
    clean_env["COINGECKO_API_KEY"] = "cg-secret-value"
    rows = _by_name(
        connector_credential_statuses(
            clean_env,
            enabled_fn=lambda name: True,
            archive_overrides={
                "coingecko": "historical replay requires the licensed archive payload"
            },
        )
    )
    row = rows["coingecko"]
    assert row["source_state"] == "archive-required"
    assert "licensed archive" in row["state_reason"]


def test_all_four_states_can_coexist_in_one_payload(clean_env) -> None:
    clean_env["ARKHAM_API_KEY"] = "ark-secret-value"
    clean_env["COINGECKO_API_KEY"] = "cg-secret-value"
    rows = connector_credential_statuses(
        clean_env,
        enabled_fn=lambda name: name != "hoyabit-ticker",
        archive_overrides={"coingecko": "archive only"},
    )
    states = {row["source_state"] for row in rows}
    assert states == set(SOURCE_STATES)


def test_status_payload_never_leaks_secret_values_or_paths(clean_env) -> None:
    sentinels = {
        "WHALE_ALERT_API_KEY": "sentinel-whale-key-7f3a",
        "ARKHAM_API_KEY": "sentinel-arkham-key-9b1c",
        "COINGECKO_API_KEY": "sentinel-coingecko-key-2d4e",
        "CRYPTOPANIC_TOKEN": "sentinel-cryptopanic-token-6a8f",
        "TRUSTFORGE_HOYABIT_API_TOKEN": "sentinel-hoyabit-token-1c3b",
        "TRUSTFORGE_WHALE_ALERT_API_KEY_FILE": "/very/secret/path/whale.key",
    }
    clean_env.update(sentinels)
    payload = json.dumps(
        connector_credential_statuses(clean_env, enabled_fn=lambda name: True)
    )
    for sentinel in sentinels.values():
        assert sentinel not in payload
    assert "/very/secret/path" not in payload


def test_default_enabled_fn_uses_operator_override_mechanism(clean_env) -> None:
    from trustforge.ingestion.base import (
        reset_source_enabled_overrides,
        set_source_enabled_override,
    )

    reset_source_enabled_overrides()
    try:
        set_source_enabled_override("arkham-intel", False)
        rows = _by_name(connector_credential_statuses(clean_env))
        assert rows["arkham-intel"]["source_state"] == "blocked"
    finally:
        reset_source_enabled_overrides()
