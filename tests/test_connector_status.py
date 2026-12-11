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
        spec = next(s for s in CREDENTIALED_CONNECTORS if s.name == row["name"])
        if spec.credential_optional:
            # Keyless-capable connectors must NOT claim credentials are needed.
            assert row["source_state"] == "ready"
            assert "keyless" in row["state_reason"]
            continue
        assert row["source_state"] == "credential-gated"
        assert row["credential_present"] is False
        # Reason names the env var so operators can act, without any value.
        assert row["credential_env"] in row["state_reason"]


def test_keyless_coingecko_is_ready_not_credential_gated(clean_env) -> None:
    # Adversarial F1: CoinGecko fetches live data without a key (the key only
    # raises rate limits), so a missing key must never surface credential-gated.
    rows = _by_name(
        connector_credential_statuses(clean_env, enabled_fn=lambda name: True)
    )
    assert rows["coingecko"]["source_state"] == "ready"
    assert rows["coingecko"]["credential_present"] is False
    assert "credential-gated" not in json.dumps(rows["coingecko"])


def test_every_registered_source_name_is_a_real_source(monkeypatch) -> None:
    # Registry reconciliation: a typo'd source name would silently default to
    # enabled and could never report blocked (the original P1 failure mode).
    # CryptoPanic registers conditionally on its token, so provide one here to
    # enumerate the full registry.
    monkeypatch.setenv("CRYPTOPANIC_TOKEN", "registry-reconciliation-probe")
    from trustforge.ingestion.coingecko import build_coingecko_sources
    from trustforge.ingestion.hoyabit import build_hoyabit_sources
    from trustforge.ingestion.news import build_news_sources
    from trustforge.ingestion.onchain import build_onchain_sources
    from trustforge.ingestion.regulatory import build_regulatory_sources
    from trustforge.ingestion.social import build_social_sources
    from trustforge.ingestion.taiwan_regulatory import (
        build_taiwan_regulatory_sources,
    )
    from trustforge.ingestion.whale_trades import build_whale_sources
    from trustforge.ingestion.cmc import build_cmc_sources
    from trustforge.ingestion.defillama import build_defillama_sources
    from trustforge.ingestion.etherscan import build_etherscan_sources

    real_names = {
        source.name
        for builder in (
            build_news_sources,
            build_onchain_sources,
            build_social_sources,
            build_regulatory_sources,
            build_taiwan_regulatory_sources,
            build_coingecko_sources,
            build_hoyabit_sources,
            build_whale_sources,
            build_defillama_sources,
            build_cmc_sources,
            build_etherscan_sources,
        )
        for source in builder()
    }
    for spec in CREDENTIALED_CONNECTORS:
        for source_name in spec.effective_source_names():
            assert source_name in real_names, (
                f"{spec.name}: {source_name} is not a registered source"
            )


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


def test_postgres_secret_backend_with_kek_pointer_counts_as_configured(clean_env) -> None:
    """#1565：PG 後端 + KEK 掛載指標 → 三個支援的連接器視為已配置；
    不支援 PG 後端的 arkham-intel 不得被誤判為 ready，且不洩漏 KEK 路徑。"""
    clean_env["TRUSTFORGE_CONNECTOR_SECRET_BACKEND"] = "postgres"
    clean_env["TRUSTFORGE_CREDENTIAL_KEK_FILE"] = "/var/run/secrets/connector-kek"
    rows = _by_name(
        connector_credential_statuses(clean_env, enabled_fn=lambda name: True)
    )
    for name in ("whale-alert", "coinmarketcap-price", "etherscan-whale"):
        assert rows[name]["credential_present"] is True
        assert rows[name]["source_state"] == "ready"
    assert rows["arkham-intel"]["credential_present"] is False
    assert rows["arkham-intel"]["source_state"] == "credential-gated"
    assert "/var/run/secrets/connector-kek" not in json.dumps(rows)


def test_postgres_secret_backend_without_kek_pointer_stays_credential_gated(
    clean_env,
) -> None:
    clean_env["TRUSTFORGE_CONNECTOR_SECRET_BACKEND"] = "postgres"
    rows = _by_name(
        connector_credential_statuses(clean_env, enabled_fn=lambda name: True)
    )
    for name in ("whale-alert", "coinmarketcap-price", "etherscan-whale"):
        assert rows[name]["credential_present"] is False
        assert rows[name]["source_state"] == "credential-gated"


def test_operator_disabled_connector_surfaces_blocked_with_non_secret_reason(
    clean_env,
) -> None:
    clean_env["COINGECKO_API_KEY"] = "cg-secret-value"
    rows = _by_name(
        connector_credential_statuses(
            clean_env,
            enabled_fn=lambda name: not name.startswith("coingecko-"),
        )
    )
    row = rows["coingecko"]
    assert row["source_state"] == "blocked"
    assert row["state_reason"] == "connector disabled by operator configuration"
    # Blocked wins over credential state and never echoes the key.
    assert "cg-secret-value" not in json.dumps(row)


def test_connector_blocked_only_when_every_real_source_disabled(clean_env) -> None:
    # CoinGecko gates three real sources (coingecko-price/-sentiment/-dev);
    # disabling one leaves the connector live, so it must NOT report blocked.
    clean_env["COINGECKO_API_KEY"] = "cg-secret-value"
    rows = _by_name(
        connector_credential_statuses(
            clean_env,
            enabled_fn=lambda name: name != "coingecko-price",
        )
    )
    assert rows["coingecko"]["source_state"] == "ready"


def test_coingecko_group_blocked_via_real_operator_mechanism(clean_env) -> None:
    from trustforge.ingestion.base import (
        reset_source_enabled_overrides,
        set_source_enabled_override,
    )

    reset_source_enabled_overrides()
    try:
        for source in ("coingecko-price", "coingecko-sentiment", "coingecko-dev"):
            set_source_enabled_override(source, False)
        rows = _by_name(connector_credential_statuses(clean_env))
        assert rows["coingecko"]["source_state"] == "blocked"
    finally:
        reset_source_enabled_overrides()


def test_whitespace_only_credential_is_not_configured(clean_env) -> None:
    # .strip() semantics match arkham/coingecko/hoyabit readers; pinned here
    # so a future reader that skips strip (e.g. CRYPTOPANIC_TOKEN in news.py)
    # cannot silently diverge the status from reality unnoticed.
    clean_env["ARKHAM_API_KEY"] = "   "
    rows = _by_name(
        connector_credential_statuses(clean_env, enabled_fn=lambda name: True)
    )
    assert rows["arkham-intel"]["source_state"] == "credential-gated"


def test_blocked_wins_over_archive_required(clean_env) -> None:
    rows = _by_name(
        connector_credential_statuses(
            clean_env,
            enabled_fn=lambda name: name != "arkham-intel",
            archive_overrides={"arkham-intel": "archive only"},
        )
    )
    assert rows["arkham-intel"]["source_state"] == "blocked"


def test_unconfigured_endpoint_reports_endpoint_reason_not_operator(
    clean_env,
) -> None:
    # hoyabit-ticker is disabled by default when its endpoint env is unset —
    # that is not an operator action and the reason must say so.
    rows = _by_name(
        connector_credential_statuses(clean_env, enabled_fn=lambda name: False)
    )
    assert rows["hoyabit-ticker"]["source_state"] == "blocked"
    assert "TRUSTFORGE_HOYABIT_TICKER_URL" in rows["hoyabit-ticker"]["state_reason"]


def test_invalid_endpoint_reports_endpoint_reason_not_operator(clean_env) -> None:
    # Adversarial F2: a set-but-invalid endpoint (non-https) must not be
    # misreported as an operator disable.
    clean_env["TRUSTFORGE_HOYABIT_TICKER_URL"] = "http://insecure.example.com"
    rows = _by_name(
        connector_credential_statuses(clean_env, enabled_fn=lambda name: False)
    )
    assert rows["hoyabit-ticker"]["source_state"] == "blocked"
    reason = rows["hoyabit-ticker"]["state_reason"]
    assert "TRUSTFORGE_HOYABIT_TICKER_URL" in reason
    assert "operator" not in reason


def test_cmc_and_etherscan_missing_keys_are_credential_gated(clean_env) -> None:
    rows = _by_name(
        connector_credential_statuses(clean_env, enabled_fn=lambda name: True)
    )
    assert rows["coinmarketcap-price"]["source_state"] == "credential-gated"
    assert rows["etherscan-whale"]["source_state"] == "credential-gated"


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
