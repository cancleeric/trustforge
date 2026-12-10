from __future__ import annotations

import json
import logging
import re
import threading
from contextlib import contextmanager
from urllib.error import HTTPError

import pytest

from trustforge import whale_alert_secret
from trustforge.ingestion import whale_trades

_TEST_PARAMETER = "/trustforge/test/whale-alert-api-key"
_TEST_EPOCH_PARAMETER = f"{_TEST_PARAMETER}-epoch"


def _ssm_error(code: str) -> RuntimeError:
    error = RuntimeError(code)
    error.response = {"Error": {"Code": code}}  # type: ignore[attr-defined]
    return error


class FakeSSM:
    """Name-keyed SSM backend shared across simulated processes.

    ``stale_gets`` simulates AWS SSM delete eventual consistency: the first N
    reads of a deleted parameter still return the pre-delete value.
    """

    def __init__(self, *, stale_gets: int = 0, overwrite_stale_gets: int = 0) -> None:
        self.parameters: dict[str, dict] = {}
        self.stale_gets = stale_gets
        self.overwrite_stale_gets = overwrite_stale_gets
        self.stale_reads_remaining: dict[str, int] = {}
        self.deleted_parameters: dict[str, dict] = {}
        self.stale_versions: dict[str, list[dict]] = {}
        self.fail_on: dict[str, str] = {}
        self.malformed_get: dict[str, object] = {}
        self.omit_put_version = False
        self.on_secret_read = None
        self.on_epoch_read = None
        self.put_calls: list[dict] = []
        self.get_calls: list[dict] = []

    @property
    def value(self) -> str | None:
        param = self.parameters.get(_TEST_PARAMETER)
        return param["Value"] if param else None

    @value.setter
    def value(self, new_value: str | None) -> None:
        if new_value is None:
            self.parameters.pop(_TEST_PARAMETER, None)
        else:
            self.parameters[_TEST_PARAMETER] = {
                "Value": new_value,
                "Type": "SecureString",
                "Version": 1,
            }

    def get_parameter(self, **kwargs):
        name = kwargs["Name"]
        self.get_calls.append(kwargs)
        if name in self.fail_on:
            raise _ssm_error(self.fail_on[name])
        if name in self.malformed_get:
            return self.malformed_get[name]
        param = self.parameters.get(name)
        if param is not None:
            stale_versions = self.stale_versions.get(name)
            if name == _TEST_PARAMETER and stale_versions:
                return {"Parameter": dict(stale_versions.pop(0))}
            result = {"Parameter": dict(param)}
            if name == _TEST_PARAMETER and self.on_secret_read is not None:
                self.on_secret_read()
            if name == _TEST_EPOCH_PARAMETER and self.on_epoch_read is not None:
                self.on_epoch_read()
            return result
        remaining = self.stale_reads_remaining.get(name, 0)
        if remaining > 0:
            self.stale_reads_remaining[name] = remaining - 1
            return {"Parameter": dict(self.deleted_parameters[name])}
        raise _ssm_error("ParameterNotFound")

    def put_parameter(self, **kwargs):
        self.put_calls.append(kwargs)
        name = kwargs["Name"]
        if name in self.fail_on:
            raise _ssm_error(self.fail_on[name])
        previous = self.parameters.get(name)
        version = previous["Version"] + 1 if previous else 1
        if (
            name == _TEST_PARAMETER
            and previous is not None
            and self.overwrite_stale_gets > 0
        ):
            self.stale_versions[name] = [
                dict(previous) for _ in range(self.overwrite_stale_gets)
            ]
        self.parameters[name] = {
            "Value": kwargs["Value"],
            "Type": kwargs["Type"],
            "Version": version,
        }
        self.stale_reads_remaining.pop(name, None)
        self.deleted_parameters.pop(name, None)
        if self.omit_put_version:
            return {}
        return {"Version": version}

    def delete_parameter(self, **kwargs):
        name = kwargs["Name"]
        if name in self.fail_on:
            raise _ssm_error(self.fail_on[name])
        previous = self.parameters.pop(name, None)
        if previous is None:
            raise _ssm_error("ParameterNotFound")
        if self.stale_gets > 0:
            self.deleted_parameters[name] = previous
            self.stale_reads_remaining[name] = self.stale_gets

    def list_tags_for_resource(self, **kwargs):
        return {"TagList": []}

    def add_tags_to_resource(self, **kwargs):
        self.tags = kwargs["Tags"]

    def remove_tags_from_resource(self, **kwargs):
        self.removed_tags = kwargs["TagKeys"]


@pytest.fixture(autouse=True)
def _reset_whale_alert_cache():
    whale_alert_secret.invalidate_cache()
    yield
    whale_alert_secret.invalidate_cache()


@contextmanager
def _separate_process():
    """Isolate module-global cache so nested blocks act as independent processes."""
    saved = (
        whale_alert_secret._cached_value,
        whale_alert_secret._cached_epoch,
        whale_alert_secret._cached_at,
        whale_alert_secret._cache_generation,
    )
    whale_alert_secret.invalidate_cache()
    try:
        yield
    finally:
        (
            whale_alert_secret._cached_value,
            whale_alert_secret._cached_epoch,
            whale_alert_secret._cached_at,
            whale_alert_secret._cache_generation,
        ) = saved


def _use_fake_ssm(monkeypatch, fake: FakeSSM) -> None:
    monkeypatch.setattr(whale_alert_secret, "_ssm_client", lambda: fake)
    monkeypatch.setenv("TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER", _TEST_PARAMETER)
    monkeypatch.delenv("TRUSTFORGE_WHALE_ALERT_API_KEY_FILE", raising=False)
    monkeypatch.delenv("WHALE_ALERT_API_KEY", raising=False)


def test_write_is_secure_string_and_status_never_contains_plaintext(monkeypatch):
    fake = FakeSSM()
    monkeypatch.setenv(
        "TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER",
        "/trustforge/test/whale-alert-api-key",
    )
    monkeypatch.setattr(whale_alert_secret, "_ssm_client", lambda: fake)
    whale_alert_secret.invalidate_cache()

    secret = "test-whale-key-1234567890"
    result = whale_alert_secret.put_api_key(secret).as_dict()

    assert len(fake.put_calls) == 3
    revoke_call, secret_call, active_call = fake.put_calls
    assert revoke_call == {
        "Name": "/trustforge/test/whale-alert-api-key-epoch",
        "Value": revoke_call["Value"],
        "Type": "String",
        "Overwrite": True,
    }
    assert re.fullmatch(r"v1:revoked:[0-9a-f]{32}", revoke_call["Value"])
    assert secret_call == {
        "Name": "/trustforge/test/whale-alert-api-key",
        "Value": secret,
        "Type": "SecureString",
        "Overwrite": True,
        "Tier": "Standard",
    }
    assert active_call == {
        "Name": "/trustforge/test/whale-alert-api-key-epoch",
        "Value": active_call["Value"],
        "Type": "String",
        "Overwrite": True,
    }
    assert re.fullmatch(r"v1:active:1:[0-9a-f]{32}", active_call["Value"])
    assert revoke_call["Value"] != active_call["Value"]
    assert fake.removed_tags == ["TrustForgeLastVerifiedAt"]
    assert result == {
        "configured": True,
        "source": "ssm",
        "last_verified_at": None,
    }
    assert secret not in json.dumps(result)


def test_connection_test_is_bounded_and_status_is_masked(monkeypatch):
    fake = FakeSSM()
    fake.value = "test-whale-key-1234567890"
    monkeypatch.setenv(
        "TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER",
        "/trustforge/test/whale-alert-api-key",
    )
    monkeypatch.setattr(whale_alert_secret, "_ssm_client", lambda: fake)
    whale_alert_secret.invalidate_cache()
    observed = {}

    def fetcher(url, **kwargs):
        observed["url"] = url
        observed.update(kwargs)
        return b'{"result":"success","transactions":[]}'

    result = whale_alert_secret.verify_connection(fetcher=fetcher).as_dict()

    assert result["configured"] is True
    assert result["last_verified_at"]
    assert observed["timeout"] == 5
    assert observed["max_bytes"] == 64 * 1024
    assert observed["max_redirects"] == 0
    assert "test-whale-key-1234567890" not in json.dumps(result)


def test_environment_fallback_only_when_ssm_parameter_is_not_enabled(monkeypatch):
    monkeypatch.delenv("TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER", raising=False)
    monkeypatch.delenv("TRUSTFORGE_WHALE_ALERT_API_KEY_FILE", raising=False)
    monkeypatch.setenv("WHALE_ALERT_API_KEY", "local-whale-key-123456")
    whale_alert_secret.invalidate_cache()

    assert whale_alert_secret.resolve_api_key() == (
        "local-whale-key-123456",
        "environment",
    )


def test_secure_local_key_file_is_supported_without_exposing_value(
    monkeypatch, tmp_path
):
    key_file = tmp_path / "whale.alert.apikey"
    key_file.write_text("local-file-whale-key-123456", encoding="utf-8")
    key_file.chmod(0o600)
    monkeypatch.delenv("TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER", raising=False)
    monkeypatch.delenv("WHALE_ALERT_API_KEY", raising=False)
    monkeypatch.setenv("TRUSTFORGE_WHALE_ALERT_API_KEY_FILE", str(key_file))

    value, source = whale_alert_secret.resolve_api_key()

    assert value == "local-file-whale-key-123456"
    assert source == "file"


def test_local_key_file_fails_closed_when_permissions_are_too_broad(
    monkeypatch, tmp_path
):
    key_file = tmp_path / "whale.alert.apikey"
    key_file.write_text("local-file-whale-key-123456", encoding="utf-8")
    key_file.chmod(0o644)
    monkeypatch.delenv("TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER", raising=False)
    monkeypatch.setenv("TRUSTFORGE_WHALE_ALERT_API_KEY_FILE", str(key_file))

    assert whale_alert_secret.resolve_api_key() == (None, "unavailable")


def test_whale_connector_uses_controlled_secret_resolver(monkeypatch):
    observed = {}
    monkeypatch.setattr(
        whale_trades,
        "resolve_api_key",
        lambda: ("controlled-whale-key-123456", "ssm"),
    )

    def fake_fetch(url, extra_headers=None):
        observed["url"] = url
        return b'{"result":"success","transactions":[]}'

    monkeypatch.setattr(whale_trades, "_fetch_url", fake_fetch)

    assert whale_trades.WhaleAlertSource().fetch("BTC") == []
    assert "api_key=controlled-whale-key-123456" in observed["url"]


def test_whale_http_error_is_sanitized_without_key_or_exception_chain(monkeypatch):
    secret = "controlled-whale-key-123456"
    monkeypatch.setattr(whale_trades, "resolve_api_key", lambda: (secret, "environment"))

    def fail(url, extra_headers=None):
        raise HTTPError(url, 429, "Too Many Requests", {}, None)

    monkeypatch.setattr(whale_trades, "_fetch_url", fail)
    with pytest.raises(RuntimeError, match=r"^Whale Alert request failed: HTTP 429") as caught:
        whale_trades.WhaleAlertSource().fetch("", coin="BTC")

    assert secret not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True


def test_ssm_parameter_not_found_falls_back_to_env(monkeypatch):
    """P1#2：SSM 參數已設（非空）但尚未建立（ParameterNotFound）= 遷移中，
    应回落 env（保既有安裝升級後不靜默斷料），而非 unavailable。"""
    fake = FakeSSM()  # value=None → get_parameter 拋帶 ParameterNotFound 的例外
    monkeypatch.setattr(whale_alert_secret, "_ssm_client", lambda: fake)
    monkeypatch.setenv(
        "TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER", "/trustforge/test/whale-alert-api-key"
    )
    monkeypatch.delenv("TRUSTFORGE_WHALE_ALERT_API_KEY_FILE", raising=False)
    monkeypatch.setenv("WHALE_ALERT_API_KEY", "local-whale-key-123456")
    whale_alert_secret.invalidate_cache()

    assert whale_alert_secret.resolve_api_key() == ("local-whale-key-123456", "environment")


def test_ssm_non_parameter_not_found_error_fails_closed(monkeypatch):
    """P1#2：SSM 拋非 ParameterNotFound 錯誤（AccessDenied/網路/解密失敗）= 真故障，
    fail-closed 回 unavailable，不回落 env。"""
    class AccessDeniedSSM:
        def get_parameter(self, **kwargs):
            error = RuntimeError("denied")
            error.response = {"Error": {"Code": "AccessDenied"}}  # type: ignore[attr-defined]
            raise error

    monkeypatch.setattr(whale_alert_secret, "_ssm_client", lambda: AccessDeniedSSM())
    monkeypatch.setenv(
        "TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER", "/trustforge/test/whale-alert-api-key"
    )
    monkeypatch.delenv("TRUSTFORGE_WHALE_ALERT_API_KEY_FILE", raising=False)
    monkeypatch.setenv("WHALE_ALERT_API_KEY", "local-whale-key-123456")
    whale_alert_secret.invalidate_cache()

    assert whale_alert_secret.resolve_api_key() == (None, "unavailable")


def test_cached_ssm_key_is_rechecked_within_revocation_window(monkeypatch):
    """Legacy installs without an epoch parameter are never warm-cached (#1170
    Adv-F1): every call reads SSM through, so deletion is observed immediately."""
    fake = FakeSSM()
    fake.value = "cached-whale-key-1234567890"
    now = [100.0]
    monkeypatch.setattr(whale_alert_secret, "_ssm_client", lambda: fake)
    monkeypatch.setattr(whale_alert_secret.time, "monotonic", lambda: now[0])
    monkeypatch.setenv(
        "TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER", "/trustforge/test/whale-alert-api-key"
    )
    monkeypatch.delenv("TRUSTFORGE_WHALE_ALERT_API_KEY_FILE", raising=False)
    monkeypatch.delenv("WHALE_ALERT_API_KEY", raising=False)
    whale_alert_secret.invalidate_cache()

    assert whale_alert_secret.resolve_api_key() == (fake.value, "ssm")
    assert whale_alert_secret._cached_value is None
    fake.value = None  # another process/admin deleted the parameter
    now[0] += whale_alert_secret._CACHE_TTL_SECONDS - 0.01
    assert whale_alert_secret.resolve_api_key() == (None, "unconfigured")
    assert whale_alert_secret._CACHE_TTL_SECONDS <= 15.0


def test_put_api_key_raises_when_round_trip_drifts(monkeypatch):
    """gray 補測：put_api_key 寫入後 resolve 回的值 != 寫入值（SSM 端 drift）
    → RuntimeError，憑證未靜默啟用錯誤值。"""
    class DriftSSM(FakeSSM):
        def get_parameter(self, **kwargs):
            # 永遠回傳與寫入值不同的值 → round-trip 驗證失敗
            return {"Parameter": {"Value": "different-whale-key-1234567890"}}

    drift = DriftSSM()
    monkeypatch.setattr(whale_alert_secret, "_ssm_client", lambda: drift)
    monkeypatch.setenv(
        "TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER", "/trustforge/test/whale-alert-api-key"
    )
    whale_alert_secret.invalidate_cache()

    with pytest.raises(RuntimeError):
        whale_alert_secret.put_api_key("new-whale-key-1234567890")


# ── converge 雙審（codex P1/P2 + harper M1）第二輪：env-fallback 回歸 ──────


def test_resolve_disables_env_fallback_when_requested(monkeypatch):
    """allow_env_fallback_on_missing_ssm=False：SSM ParameterNotFound 時不再
    回落 env（即使 env 有值），直接 fail-closed unavailable。供 put 驗證與
    clear 真實狀態查詢使用。"""
    fake = FakeSSM()  # value=None → get_parameter 拋帶 ParameterNotFound 的例外
    monkeypatch.setattr(whale_alert_secret, "_ssm_client", lambda: fake)
    monkeypatch.setenv(
        "TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER", "/trustforge/test/whale-alert-api-key"
    )
    monkeypatch.delenv("TRUSTFORGE_WHALE_ALERT_API_KEY_FILE", raising=False)
    monkeypatch.setenv("WHALE_ALERT_API_KEY", "local-whale-key-123456")
    whale_alert_secret.invalidate_cache()

    assert whale_alert_secret.resolve_api_key(
        allow_env_fallback_on_missing_ssm=False
    ) == (None, "unavailable")


def test_put_api_key_rejects_env_fallback_as_activation_verification(monkeypatch):
    """harper M1：put 後驗證不可把 env fallback（值恰好相同）當啟用成功。
    put_parameter 成功但 get_parameter 拋 ParameterNotFound（SSM 端未真正
    留存），且 env 值與寫入值相同——舊邏輯會誤判成功；新邏輯因
    allow_env_fallback_on_missing_ssm=False + source!="ssm" → RuntimeError。"""

    class PutOkGetMissingSSM(FakeSSM):
        def get_parameter(self, **kwargs):
            error = RuntimeError("missing after put")
            error.response = {"Error": {"Code": "ParameterNotFound"}}  # type: ignore[attr-defined]
            raise error

    fake = PutOkGetMissingSSM()
    monkeypatch.setattr(whale_alert_secret, "_ssm_client", lambda: fake)
    monkeypatch.setenv(
        "TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER", "/trustforge/test/whale-alert-api-key"
    )
    monkeypatch.delenv("TRUSTFORGE_WHALE_ALERT_API_KEY_FILE", raising=False)
    key = "activation-equals-env-key-0123456789"
    monkeypatch.setenv("WHALE_ALERT_API_KEY", key)  # 與寫入值相同
    whale_alert_secret.invalidate_cache()

    with pytest.raises(RuntimeError):
        whale_alert_secret.put_api_key(key)


def test_clear_api_key_reports_active_env_after_ssm_delete(monkeypatch):
    """clear 只刪 SSM 參數；env 並存時 status 如實揭露仍在現役
    (True, "environment")，不誤報 unconfigured 誤導操作員以為已撤銷。"""
    fake = FakeSSM()
    fake.value = "ssm-stored-whale-key-1234567890"
    monkeypatch.setattr(whale_alert_secret, "_ssm_client", lambda: fake)
    monkeypatch.setenv(
        "TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER", "/trustforge/test/whale-alert-api-key"
    )
    monkeypatch.delenv("TRUSTFORGE_WHALE_ALERT_API_KEY_FILE", raising=False)
    monkeypatch.setenv("WHALE_ALERT_API_KEY", "legacy-env-whale-key-1234567890")
    whale_alert_secret.invalidate_cache()

    result = whale_alert_secret.clear_api_key()

    assert result == whale_alert_secret.SecretStatus(True, "environment", None)


def test_clear_api_key_disables_when_ssm_was_only_source(monkeypatch):
    """only-SSM：clear 後無 env 無檔 → 真正撤銷 (False, "unconfigured")。"""
    fake = FakeSSM()
    fake.value = "ssm-stored-whale-key-1234567890"
    monkeypatch.setattr(whale_alert_secret, "_ssm_client", lambda: fake)
    monkeypatch.setenv(
        "TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER", "/trustforge/test/whale-alert-api-key"
    )
    monkeypatch.delenv("TRUSTFORGE_WHALE_ALERT_API_KEY_FILE", raising=False)
    monkeypatch.delenv("WHALE_ALERT_API_KEY", raising=False)
    whale_alert_secret.invalidate_cache()

    result = whale_alert_secret.clear_api_key()

    assert result == whale_alert_secret.SecretStatus(False, "unconfigured", None)


# ── #1170：跨程序共享撤銷 epoch 契約 ─────────────────────────────────────


def test_epoch_parameter_name_is_deterministic_and_within_ssm_limit():
    normal = "/trustforge/production/whale-alert-api-key"
    assert whale_alert_secret._epoch_parameter_name(normal) == f"{normal}-epoch"

    for parameter in (f"/{'a' * 254}", f"/trustforge/{'b' * 240}/cc"):
        assert len(parameter) == 255
        derived = whale_alert_secret._epoch_parameter_name(parameter)
        assert derived == whale_alert_secret._epoch_parameter_name(parameter)
        assert len(derived) <= 255
        assert whale_alert_secret._PARAMETER_RE.fullmatch(derived)
        assert ".." not in derived.split("/")
        assert derived != whale_alert_secret._epoch_parameter_name(parameter[:-1] + "d")


def test_cross_process_clear_revokes_warm_cache_during_ssm_delete_lag(monkeypatch):
    """Process B 已快取 key（15s TTL 未過）→ Process A clear（SSM 仍回舊 secret）
    → Process B 第 1 次（暖驅逐）、第 2 次（冷讀）、新程序、force_refresh 皆不得
    讀取或快取舊 key；後續 put_api_key 能恢復供料。"""
    fake = FakeSSM(stale_gets=5)
    _use_fake_ssm(monkeypatch, fake)
    secret = "process-b-cached-whale-key-123456"
    new_secret = "process-b-rotated-whale-key-654321"
    now = [100.0]
    monkeypatch.setattr(whale_alert_secret.time, "monotonic", lambda: now[0])

    with _separate_process():  # Process A (admin web)
        whale_alert_secret.put_api_key(secret)

    with _separate_process():  # Process B (ingestion scheduler)
        assert whale_alert_secret.resolve_api_key() == (secret, "ssm")
        with _separate_process():  # Process A revokes while B's TTL is still fresh
            status = whale_alert_secret.clear_api_key()
            assert status == whale_alert_secret.SecretStatus(False, "unconfigured", None)

        # SSM delete 尚未傳播：stale_reads_remaining 全程保持 5（完全不去讀 secret）。
        assert fake.stale_reads_remaining[_TEST_PARAMETER] == 5
        assert fake.parameters[_TEST_EPOCH_PARAMETER]["Value"].startswith("v1:revoked:")
        secret_gets_before = sum(
            1 for call in fake.get_calls if call["Name"] == _TEST_PARAMETER
        )
        now[0] += whale_alert_secret._CACHE_TTL_SECONDS - 0.01
        assert whale_alert_secret.resolve_api_key() == (None, "unavailable")
        assert whale_alert_secret._cached_value is None
        # 第 2 次（已驅逐後的冷讀）也不得復活舊 key。
        assert whale_alert_secret.resolve_api_key() == (None, "unconfigured")
        assert whale_alert_secret._cached_value is None
        # force_refresh=True 同樣直接依 tombstone 拒用。
        assert whale_alert_secret.resolve_api_key(force_refresh=True) == (
            None,
            "unconfigured",
        )
        now[0] += whale_alert_secret._CACHE_TTL_SECONDS * 2
        assert whale_alert_secret.resolve_api_key() == (None, "unconfigured")
        with _separate_process():  # 冷啟動新程序
            assert whale_alert_secret.resolve_api_key() == (None, "unconfigured")
            assert whale_alert_secret._cached_value is None

        secret_gets_after = sum(
            1 for call in fake.get_calls if call["Name"] == _TEST_PARAMETER
        )
        assert secret_gets_after == secret_gets_before
        assert fake.stale_reads_remaining[_TEST_PARAMETER] == 5

        # 後續輪替可恢復供料。
        with _separate_process():
            whale_alert_secret.put_api_key(new_secret)
        assert whale_alert_secret.resolve_api_key() == (new_secret, "ssm")


def test_cross_process_put_rotation_invalidates_old_process_cache(monkeypatch):
    """Process A 輪替 key → Process B 舊 epoch 快取立即失效（不回落舊值），
    下一次讀取綁定新 epoch 並取得新 key。"""
    fake = FakeSSM()
    _use_fake_ssm(monkeypatch, fake)
    old_key = "old-whale-key-1234567890abcd"
    new_key = "new-whale-key-1234567890efgh"

    with _separate_process():  # Process A
        whale_alert_secret.put_api_key(old_key)

    with _separate_process():  # Process B
        assert whale_alert_secret.resolve_api_key() == (old_key, "ssm")
        first_epoch = fake.parameters[_TEST_EPOCH_PARAMETER]["Value"]
        with _separate_process():  # Process A rotates
            whale_alert_secret.put_api_key(new_key)

        assert fake.parameters[_TEST_EPOCH_PARAMETER]["Value"] != first_epoch
        assert whale_alert_secret.resolve_api_key() == (None, "unavailable")
        assert whale_alert_secret._cached_value is None
        assert whale_alert_secret.resolve_api_key() == (new_key, "ssm")
        assert (
            whale_alert_secret._cached_epoch
            == fake.parameters[_TEST_EPOCH_PARAMETER]["Value"]
        )


@pytest.mark.parametrize(
    "error_code", ["AccessDenied", "InvalidKeyId", "ThrottlingException"]
)
def test_epoch_read_error_fails_closed_without_serving_warm_cache_or_env(
    monkeypatch, error_code
):
    """epoch 讀取發生權限/KMS/網路錯誤時必須 fail-closed 並清除本程序快取，
    絕不退回舊快取值或 env fallback。"""
    fake = FakeSSM()
    _use_fake_ssm(monkeypatch, fake)
    monkeypatch.setenv("WHALE_ALERT_API_KEY", "env-fallback-key-1234567890")
    secret = "warm-cache-whale-key-1234567890"
    whale_alert_secret.put_api_key(secret)
    assert whale_alert_secret.resolve_api_key() == (secret, "ssm")

    fake.fail_on[_TEST_EPOCH_PARAMETER] = error_code

    assert whale_alert_secret.resolve_api_key() == (None, "unavailable")
    assert whale_alert_secret._cached_value is None
    assert whale_alert_secret._cached_epoch is None
    assert whale_alert_secret.resolve_api_key() == (None, "unavailable")


def test_malformed_epoch_value_fails_closed(monkeypatch):
    """epoch 參數存在但值為空白/損毀時視同故障，不得當成 legacy 降級。"""
    fake = FakeSSM()
    _use_fake_ssm(monkeypatch, fake)
    secret = "malformed-epoch-whale-key-123456"
    whale_alert_secret.put_api_key(secret)
    fake.parameters[_TEST_EPOCH_PARAMETER]["Value"] = "   "

    assert whale_alert_secret.resolve_api_key() == (None, "unavailable")
    assert whale_alert_secret._cached_value is None


def test_clear_during_secret_read_is_detected_and_never_cached(monkeypatch):
    """快取未命中讀取 secret 途中發生另一程序 clear → 前後 epoch 不一致，
    拒絕回傳且不得把讀取途中拿到的舊值存回快取。"""
    fake = FakeSSM(stale_gets=2)
    _use_fake_ssm(monkeypatch, fake)
    secret = "inflight-read-whale-key-1234567890"
    whale_alert_secret.put_api_key(secret)
    whale_alert_secret.invalidate_cache()

    def revoke_mid_read():
        fake.on_secret_read = None
        with _separate_process():
            whale_alert_secret.clear_api_key()

    fake.on_secret_read = revoke_mid_read

    assert whale_alert_secret.resolve_api_key() == (None, "unavailable")
    assert whale_alert_secret._cached_value is None
    assert whale_alert_secret._cached_epoch is None


def test_local_invalidation_during_inflight_read_is_not_overwritten(monkeypatch):
    """本程序在讀取途中呼叫 invalidate_cache() 時，in-flight 讀取不得覆寫回快取。"""
    fake = FakeSSM()
    _use_fake_ssm(monkeypatch, fake)
    secret = "inflight-local-whale-key-1234567890"
    whale_alert_secret.put_api_key(secret)
    whale_alert_secret.invalidate_cache()

    def local_reset():
        fake.on_secret_read = None
        whale_alert_secret.invalidate_cache()

    fake.on_secret_read = local_reset
    assert whale_alert_secret.resolve_api_key() == (None, "unavailable")
    assert whale_alert_secret._cached_value is None
    assert whale_alert_secret._cached_epoch is None


def test_legacy_install_without_epoch_parameter_serves_and_revokes_on_first_clear(
    monkeypatch,
):
    """既有安裝尚未建 epoch 參數但 secret 存在 → 正常供料但不寫暖快取；
    首次 clear 建立 tombstone 後，即使 SSM 仍短暫回舊 secret 也立即拒用。"""
    fake = FakeSSM(stale_gets=2)
    _use_fake_ssm(monkeypatch, fake)
    secret = "legacy-ssm-whale-key-1234567890"
    fake.value = secret  # pre-#1170 install: secret exists, no epoch parameter

    with _separate_process():  # Process B
        assert _TEST_EPOCH_PARAMETER not in fake.parameters
        assert whale_alert_secret.resolve_api_key() == (secret, "ssm")
        assert whale_alert_secret._cached_value is None
        assert whale_alert_secret.resolve_api_key() == (secret, "ssm")

        with _separate_process():  # Process A clears for the first time
            status = whale_alert_secret.clear_api_key()
            assert status == whale_alert_secret.SecretStatus(False, "unconfigured", None)

        assert _TEST_EPOCH_PARAMETER in fake.parameters
        assert fake.parameters[_TEST_EPOCH_PARAMETER]["Value"].startswith("v1:revoked:")
        assert fake.stale_reads_remaining[_TEST_PARAMETER] == 2
        assert whale_alert_secret.resolve_api_key() == (None, "unconfigured")
        assert whale_alert_secret._cached_value is None
        assert fake.stale_reads_remaining[_TEST_PARAMETER] == 2


def test_clear_api_key_aborts_before_delete_when_epoch_write_is_denied(monkeypatch):
    """若 epoch 寫入失敗（如 IAM 尚未更新），clear 必須在刪除 secret 前中止並
    清除本程序快取，避免其他程序繼續使用無法撤銷的舊快取。"""
    fake = FakeSSM()
    _use_fake_ssm(monkeypatch, fake)
    secret = "protected-whale-key-1234567890"
    whale_alert_secret.put_api_key(secret)
    fake.fail_on[_TEST_EPOCH_PARAMETER] = "AccessDenied"

    with pytest.raises(RuntimeError, match="AccessDenied"):
        whale_alert_secret.clear_api_key()

    assert fake.parameters[_TEST_PARAMETER]["Value"] == secret
    assert whale_alert_secret._cached_value is None
    assert whale_alert_secret.resolve_api_key() == (None, "unavailable")


def test_status_and_logs_never_expose_plaintext_key_across_epoch_lifecycle(
    monkeypatch, caplog
):
    fake = FakeSSM()
    _use_fake_ssm(monkeypatch, fake)
    secret = "super-secret-whale-key-abcdef1234567890"

    with caplog.at_level(logging.DEBUG):
        put_status = whale_alert_secret.put_api_key(secret).as_dict()
        status = whale_alert_secret.status().as_dict()
        verified = whale_alert_secret.verify_connection(
            fetcher=lambda *args, **kwargs: b'{"result":"success","transactions":[]}'
        ).as_dict()
        resolved, _ = whale_alert_secret.resolve_api_key()
        clear_status = whale_alert_secret.clear_api_key().as_dict()

    assert resolved == secret
    for payload in (put_status, status, verified, clear_status):
        assert secret not in json.dumps(payload)
    assert secret not in caplog.text


# ── #1170 雙審／對抗審修復回歸（Adv-F1～F4、CPO F1～F4）──────────────────


def test_put_overwrite_propagation_lag_rejects_old_secret_version(monkeypatch):
    """Epoch 已指向 v1:active:2，但 SSM secret 覆寫尚未傳播（仍回 Version 1）
    → put 驗證與其他程序冷讀皆 fail-closed 且不快取舊版；傳播完成後才接受 Version 2。"""
    fake = FakeSSM()
    _use_fake_ssm(monkeypatch, fake)
    old_key = "version-one-whale-key-1234567890"
    new_key = "version-two-whale-key-1234567890"
    whale_alert_secret.put_api_key(old_key)
    whale_alert_secret.invalidate_cache()

    # 輪替後前 3 次 secret 讀取仍回 Version 1（put 自身驗證消耗第 1 次）。
    fake.overwrite_stale_gets = 3
    with pytest.raises(RuntimeError, match="activation verification failed"):
        whale_alert_secret.put_api_key(new_key)

    assert fake.parameters[_TEST_EPOCH_PARAMETER]["Value"].startswith("v1:active:2:")
    assert len(fake.stale_versions[_TEST_PARAMETER]) == 2
    assert whale_alert_secret.resolve_api_key() == (None, "unavailable")
    assert whale_alert_secret._cached_value is None
    assert whale_alert_secret.resolve_api_key() == (None, "unavailable")
    assert whale_alert_secret._cached_value is None

    # 覆寫傳播完成 → 讀到 Version 2 才恢復供料並綁定新 epoch。
    assert whale_alert_secret.resolve_api_key() == (new_key, "ssm")
    assert (
        whale_alert_secret._cached_epoch
        == fake.parameters[_TEST_EPOCH_PARAMETER]["Value"]
    )


def test_put_api_key_fails_closed_when_put_response_lacks_version(monkeypatch):
    """put_parameter 未回傳有效 Version 時不得發布 v1:active epoch。"""
    fake = FakeSSM()
    _use_fake_ssm(monkeypatch, fake)
    fake.omit_put_version = True

    with pytest.raises(RuntimeError, match="activation verification failed"):
        whale_alert_secret.put_api_key("missing-version-whale-key-123456")

    assert fake.parameters[_TEST_EPOCH_PARAMETER]["Value"].startswith("v1:revoked:")
    assert whale_alert_secret.resolve_api_key() == (None, "unconfigured")


def test_legacy_none_epoch_cache_entry_is_never_served_without_reread(monkeypatch):
    """升級前殘留的 _cached_epoch=None 暖快取不得憑 None==None 發放；必須重讀 SSM。"""
    fake = FakeSSM()
    _use_fake_ssm(monkeypatch, fake)
    secret = "stale-legacy-cache-whale-key-123456"
    fake.value = secret

    # 模擬舊版進程遺留的 legacy 暖快取（epoch=None）。
    whale_alert_secret._cached_value = secret
    whale_alert_secret._cached_epoch = None
    whale_alert_secret._cached_at = whale_alert_secret.time.monotonic()

    fake.value = None  # secret 已在 SSM 被刪除
    assert whale_alert_secret.resolve_api_key() == (None, "unconfigured")
    assert whale_alert_secret._cached_value is None


def test_deleted_epoch_parameter_evicts_warm_cache_and_disables_caching(monkeypatch):
    """v1:active 暖快取期間 epoch 參數被刪 → 立即驅逐且不得發放舊快取；
    後續回到無 epoch 的 legacy 逐次讀取模式，不寫暖快取。"""
    fake = FakeSSM()
    _use_fake_ssm(monkeypatch, fake)
    secret = "deleted-epoch-whale-key-1234567890"
    whale_alert_secret.put_api_key(secret)
    assert whale_alert_secret.resolve_api_key() == (secret, "ssm")

    fake.parameters.pop(_TEST_EPOCH_PARAMETER)
    assert whale_alert_secret.resolve_api_key() == (None, "unavailable")
    assert whale_alert_secret._cached_value is None

    assert whale_alert_secret.resolve_api_key() == (secret, "ssm")
    assert whale_alert_secret._cached_value is None


def test_concurrent_put_and_clear_are_serialized_by_write_lock(monkeypatch):
    """ThreadingHTTPServer 下併發 set/clear：_write_lock 必須序列化整段寫入，
    clear 不得在 put 寫入 secret 途中插入 delete 而讓 put 在 clear 後復活 secret。"""
    class BlockingPutSSM(FakeSSM):
        def __init__(self) -> None:
            super().__init__()
            self.block_writes = False
            self.secret_write_started = threading.Event()
            self.allow_secret_write = threading.Event()

        def put_parameter(self, **kwargs):
            if self.block_writes and kwargs["Name"] == _TEST_PARAMETER:
                self.secret_write_started.set()
                if not self.allow_secret_write.wait(timeout=5):
                    raise RuntimeError("timed out waiting to release secret write")
            return super().put_parameter(**kwargs)

    fake = BlockingPutSSM()
    _use_fake_ssm(monkeypatch, fake)
    whale_alert_secret.put_api_key("initial-whale-key-1234567890")
    fake.block_writes = True

    errors: list[Exception] = []
    clear_finished = threading.Event()

    def run_put() -> None:
        try:
            whale_alert_secret.put_api_key("rotated-whale-key-1234567890")
        except Exception as exc:
            errors.append(exc)

    def run_clear() -> None:
        try:
            whale_alert_secret.clear_api_key()
        except Exception as exc:
            errors.append(exc)
        finally:
            clear_finished.set()

    put_thread = threading.Thread(target=run_put)
    put_thread.start()
    assert fake.secret_write_started.wait(timeout=5)

    clear_thread = threading.Thread(target=run_clear)
    clear_thread.start()
    # clear 必須阻塞在 _write_lock 上，不能在 put 寫入途中插入 delete_parameter。
    assert not clear_finished.wait(timeout=0.05)
    assert _TEST_PARAMETER in fake.parameters

    fake.allow_secret_write.set()
    put_thread.join(timeout=5)
    clear_thread.join(timeout=5)
    assert not put_thread.is_alive() and not clear_thread.is_alive()
    assert errors == []

    # clear 是最後取得 _write_lock 的寫入者 → secret 已刪除且 tombstone 生效。
    assert _TEST_PARAMETER not in fake.parameters
    assert fake.parameters[_TEST_EPOCH_PARAMETER]["Value"].startswith("v1:revoked:")
    assert whale_alert_secret.resolve_api_key() == (None, "unconfigured")


def test_warm_cache_rechecks_generation_after_epoch_read(monkeypatch):
    """暖快取在 _read_shared_epoch 返回後、回傳前必須於 _lock 內複核 generation；
    若 epoch 讀取期間本程序發生 invalidate_cache()/clear，不得照樣回傳舊快取。"""
    fake = FakeSSM()
    _use_fake_ssm(monkeypatch, fake)
    secret = "warm-recheck-whale-key-1234567890"
    whale_alert_secret.put_api_key(secret)
    assert whale_alert_secret.resolve_api_key() == (secret, "ssm")

    def invalidate_during_epoch_read() -> None:
        fake.on_epoch_read = None
        whale_alert_secret.invalidate_cache()

    fake.on_epoch_read = invalidate_during_epoch_read
    assert whale_alert_secret.resolve_api_key() == (None, "unavailable")
    assert whale_alert_secret._cached_value is None


def test_stale_warm_reader_does_not_abort_concurrent_put_verification(monkeypatch):
    """R2-1：R 暖快取阻塞於 epoch 讀取 → W 完成 put_api_key 寫入並進入 round-trip
    → 放行 R（發現 still_current=False）→ R 不得再呼叫 invalidate_cache() 推進
    generation，否則 W 的 round-trip 會誤判 generation 改變而拋 RuntimeError。"""
    class CoordinatedEpochSSM(FakeSSM):
        def __init__(self) -> None:
            super().__init__()
            self.reader_thread: threading.Thread | None = None
            self.writer_thread: threading.Thread | None = None
            self.reader_blocked = threading.Event()
            self.allow_reader_return = threading.Event()
            self.writer_in_roundtrip = threading.Event()
            self.reader_finished = threading.Event()

        def get_parameter(self, **kwargs):
            current = threading.current_thread()
            if (
                kwargs["Name"] == _TEST_EPOCH_PARAMETER
                and current is self.reader_thread
            ):
                self.reader_blocked.set()
                if not self.allow_reader_return.wait(timeout=5):
                    raise RuntimeError("timed out waiting to release warm reader")
            if (
                kwargs["Name"] == _TEST_PARAMETER
                and current is self.writer_thread
            ):
                self.writer_in_roundtrip.set()
                if not self.reader_finished.wait(timeout=5):
                    raise RuntimeError("timed out waiting for warm reader to finish")
            return super().get_parameter(**kwargs)

    fake = CoordinatedEpochSSM()
    _use_fake_ssm(monkeypatch, fake)
    old_key = "r2-old-whale-key-1234567890"
    new_key = "r2-new-whale-key-1234567890"
    whale_alert_secret.put_api_key(old_key)
    assert whale_alert_secret.resolve_api_key() == (old_key, "ssm")

    reader_outcome: list[tuple[str | None, str]] = []
    writer_outcome: list[whale_alert_secret.SecretStatus] = []
    writer_errors: list[Exception] = []

    def run_reader() -> None:
        try:
            reader_outcome.append(whale_alert_secret.resolve_api_key())
        finally:
            fake.reader_finished.set()

    def run_writer() -> None:
        try:
            writer_outcome.append(whale_alert_secret.put_api_key(new_key))
        except Exception as exc:
            writer_errors.append(exc)

    reader = threading.Thread(target=run_reader)
    writer = threading.Thread(target=run_writer)
    fake.reader_thread = reader
    fake.writer_thread = writer

    reader.start()
    assert fake.reader_blocked.wait(timeout=5)
    writer.start()
    assert fake.writer_in_roundtrip.wait(timeout=5)

    fake.allow_reader_return.set()
    reader.join(timeout=5)
    writer.join(timeout=5)
    assert not reader.is_alive() and not writer.is_alive()

    assert reader_outcome == [(None, "unavailable")]
    assert writer_errors == []
    assert writer_outcome == [whale_alert_secret.SecretStatus(True, "ssm", None)]
    assert whale_alert_secret.resolve_api_key() == (new_key, "ssm")


def _exercise_cold_reader_vs_put_race(monkeypatch, *, reader_version: int) -> None:
    """冷讀 R 取得 before_epoch 後阻塞於 secret 讀取 → W 完成 put_api_key 寫入
    並阻塞於 round-trip after_epoch → 放行 R → 檢驗 R 的自我驅逐是否干擾 W。"""
    class CoordinatedColdReadSSM(FakeSSM):
        def __init__(self) -> None:
            super().__init__()
            self.reader_thread: threading.Thread | None = None
            self.writer_thread: threading.Thread | None = None
            self.stale_for_reader: dict | None = None
            self.reader_blocked = threading.Event()
            self.allow_reader_return = threading.Event()
            self.writer_in_after_epoch = threading.Event()
            self.reader_finished = threading.Event()

        def get_parameter(self, **kwargs):
            current = threading.current_thread()
            if (
                kwargs["Name"] == _TEST_PARAMETER
                and current is self.reader_thread
            ):
                self.reader_blocked.set()
                if not self.allow_reader_return.wait(timeout=5):
                    raise RuntimeError("timed out waiting to release cold reader")
                if self.stale_for_reader is not None:
                    return {"Parameter": dict(self.stale_for_reader)}
            if (
                kwargs["Name"] == _TEST_EPOCH_PARAMETER
                and current is self.writer_thread
            ):
                # W 在 put_api_key 中唯一的 epoch get 即 round-trip after_epoch。
                self.writer_in_after_epoch.set()
                if not self.reader_finished.wait(timeout=5):
                    raise RuntimeError("timed out waiting for cold reader to finish")
            return super().get_parameter(**kwargs)

    fake = CoordinatedColdReadSSM()
    _use_fake_ssm(monkeypatch, fake)
    keys = {
        1: "r3-v1-whale-key-1234567890ab",
        2: "r3-v2-whale-key-1234567890cd",
        3: "r3-v3-whale-key-1234567890ef",
    }
    whale_alert_secret.put_api_key(keys[1])
    v1_param = dict(fake.parameters[_TEST_PARAMETER])
    if reader_version == 2:
        whale_alert_secret.put_api_key(keys[2])
    whale_alert_secret.invalidate_cache()
    fake.stale_for_reader = v1_param

    reader_outcome: list[tuple[str | None, str]] = []
    writer_outcome: list[whale_alert_secret.SecretStatus] = []
    writer_errors: list[Exception] = []

    def run_reader() -> None:
        try:
            reader_outcome.append(whale_alert_secret.resolve_api_key())
        finally:
            fake.reader_finished.set()

    def run_writer() -> None:
        try:
            writer_outcome.append(whale_alert_secret.put_api_key(keys[3]))
        except Exception as exc:
            writer_errors.append(exc)

    reader = threading.Thread(target=run_reader)
    writer = threading.Thread(target=run_writer)
    fake.reader_thread = reader
    fake.writer_thread = writer

    reader.start()
    assert fake.reader_blocked.wait(timeout=5)
    writer.start()
    assert fake.writer_in_after_epoch.wait(timeout=5)

    fake.allow_reader_return.set()
    reader.join(timeout=5)
    writer.join(timeout=5)
    assert not reader.is_alive() and not writer.is_alive()

    assert reader_outcome == [(None, "unavailable")]
    assert writer_errors == []
    assert writer_outcome == [whale_alert_secret.SecretStatus(True, "ssm", None)]
    assert whale_alert_secret.resolve_api_key() == (keys[3], "ssm")


def test_stale_cold_reader_epoch_change_does_not_abort_put_verification(monkeypatch):
    """R3-1（after_epoch != before_epoch）：冷讀 R 取得 E1 後阻塞於 secret 讀取
    → W 完成 put_api_key 並進入 round-trip after_epoch → 放行 R →
    R 驅逐不得推進 generation 而中止 W 的 round-trip。"""
    _exercise_cold_reader_vs_put_race(monkeypatch, reader_version=1)


def test_stale_version_mismatch_reader_does_not_abort_put_verification(monkeypatch):
    """R3-1 變體（version mismatch）：R 以 E2 為 before_epoch，讀到舊 Version 1
    觸發版本不符自我驅逐時，不得中止正在 round-trip 的 W。"""
    _exercise_cold_reader_vs_put_race(monkeypatch, reader_version=2)


def test_evict_cached_only_evicts_matching_populated_generation(monkeypatch):
    """_evict_cached(expected_generation) 僅在 generation 相符且快取非空時清空並
    遞增 generation；空快取或舊快照皆為 no-op，不干擾新快取或進行中的驗證。"""
    fake = FakeSSM()
    _use_fake_ssm(monkeypatch, fake)
    key = "evict-helper-whale-key-123456"
    whale_alert_secret.put_api_key(key)

    # 空快取：no-op，不遞增 generation。
    whale_alert_secret.invalidate_cache()
    empty_gen = whale_alert_secret._cache_generation
    whale_alert_secret._evict_cached(empty_gen)
    whale_alert_secret._evict_cached()
    assert whale_alert_secret._cache_generation == empty_gen

    # 非空快取 + 舊快照：no-op，不清除新快取。
    assert whale_alert_secret.resolve_api_key() == (key, "ssm")
    warm_gen = whale_alert_secret._cache_generation
    assert whale_alert_secret._cached_value is not None
    whale_alert_secret._evict_cached(warm_gen - 1)
    assert whale_alert_secret._cached_value is not None
    assert whale_alert_secret._cache_generation == warm_gen

    # 非空快取 + 相符快照：清空並遞增 generation。
    whale_alert_secret._evict_cached(warm_gen)
    assert whale_alert_secret._cached_value is None
    assert whale_alert_secret._cached_epoch is None
    assert whale_alert_secret._cache_generation == warm_gen + 1


def test_ssm_client_init_failure_fails_closed_and_clears_cache(monkeypatch):
    """_ssm_client() 建構失敗（憑證/endpoint 錯誤）必須 fail-closed 並清快取。"""
    fake = FakeSSM()
    _use_fake_ssm(monkeypatch, fake)
    secret = "client-init-whale-key-1234567890"
    whale_alert_secret.put_api_key(secret)
    assert whale_alert_secret.resolve_api_key() == (secret, "ssm")

    def broken_client():
        raise RuntimeError("credential resolution failed")

    monkeypatch.setattr(whale_alert_secret, "_ssm_client", broken_client)
    assert whale_alert_secret.resolve_api_key() == (None, "unavailable")
    assert whale_alert_secret._cached_value is None
    assert whale_alert_secret._cached_epoch is None


@pytest.mark.parametrize(
    "bad_response",
    [None, [], "bad", {"Parameter": None}, {"Parameter": []}, {"Parameter": "bad"}],
)
def test_malformed_get_parameter_response_fails_closed_without_raising(
    monkeypatch, bad_response
):
    """畸形 get_parameter 回應不得拋 AttributeError 穿透 WhaleAlertSource.fetch()。"""
    fake = FakeSSM()
    _use_fake_ssm(monkeypatch, fake)
    whale_alert_secret.put_api_key("malformed-test-whale-key-123456")

    def forbidden_fetch(*args, **kwargs):
        raise AssertionError("must not call Whale Alert without a valid key")

    monkeypatch.setattr(whale_trades, "_fetch_url", forbidden_fetch)

    fake.malformed_get[_TEST_EPOCH_PARAMETER] = bad_response
    assert whale_alert_secret.resolve_api_key() == (None, "unavailable")
    assert whale_alert_secret._cached_value is None
    assert whale_alert_secret.resolve_api_key() == (None, "unavailable")
    assert whale_trades.WhaleAlertSource().fetch("BTC") == []

    del fake.malformed_get[_TEST_EPOCH_PARAMETER]
    fake.malformed_get[_TEST_PARAMETER] = bad_response
    assert whale_alert_secret.resolve_api_key() == (None, "unavailable")
    assert whale_trades.WhaleAlertSource().fetch("BTC") == []


@pytest.mark.parametrize("code", ["AccessDenied", "AccessDeniedException"])
def test_epoch_access_denied_logs_sanitized_single_line_diagnostic(
    monkeypatch, caplog, code
):
    """epoch 讀寫遇 AccessDenied 時輸出單行去敏 error（參數名 + code + 修復提示），
    不記錄明文 key、URL 或 exception chain。"""
    fake = FakeSSM()
    _use_fake_ssm(monkeypatch, fake)
    secret = "denied-log-whale-key-1234567890"
    whale_alert_secret.put_api_key(secret)
    assert whale_alert_secret.resolve_api_key() == (secret, "ssm")

    with caplog.at_level(logging.ERROR):
        fake.fail_on[_TEST_EPOCH_PARAMETER] = code
        assert whale_alert_secret.resolve_api_key() == (None, "unavailable")
        with pytest.raises(RuntimeError, match=code):
            whale_alert_secret.clear_api_key()

    records = [
        r
        for r in caplog.records
        if r.name == whale_alert_secret.__name__ and r.levelno == logging.ERROR
    ]
    assert len(records) == 2
    for record in records:
        message = record.getMessage()
        assert _TEST_EPOCH_PARAMETER in message
        assert code in message
        assert "deploy/setup_whale_alert_ssm.sh" in message
        assert "\n" not in message
        assert record.exc_info is None
        assert record.exc_text is None
    assert secret not in caplog.text
    assert "Traceback" not in caplog.text
    assert "http" not in caplog.text.lower()
