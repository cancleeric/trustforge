"""#1565 connector_secret_store 測試 — 全程使用測試替身／假 PG 連線，不連真 DB。

涵蓋：
  - AES-256-GCM 加解密往返、密文/nonce/AAD（provider、secret_version）竄改 fail-closed。
  - KEK 缺檔、錯誤長度、格式錯、權限過寬／不可讀／symlink fail-closed，且不外洩材料。
  - 兩個獨立 store 實例（模擬 API 與 Worker）共享同一假 PG 狀態的跨行程撤銷與輪替。
  - 並發讀寫不會把已撤銷值重新寫回快取；缺表（42P01）／權限不足（42501）fail-closed。
  - 三個連接器模組（whale_alert / cmc / etherscan）PG 分派與 web.py Admin 安全錯誤。
"""

from __future__ import annotations

import base64
import copy
import json
import logging
import threading
from email.message import Message
from io import BytesIO

import psycopg.errors
import pytest

from trustforge import cmc_secret, connector_secret_store as store, etherscan_secret, web
from trustforge import whale_alert_secret

KEK = bytes(range(32))
KEK_B64 = base64.b64encode(KEK).decode("ascii")
KEK_HEX = KEK.hex()
SECRET_V1 = "pg-connector-secret-v1-0123456789"
SECRET_V2 = "pg-connector-secret-v2-9876543210"
MODULES = [
    (whale_alert_secret, "whale-alert", "/api/admin/whale-alert", "WHALE_ALERT_API_KEY"),
    (cmc_secret, "cmc", "/api/admin/cmc", "CMC_PRO_API_KEY"),
    (etherscan_secret, "etherscan", None, "ETHERSCAN_API_KEY"),
]


def _raise_for_sqlstate(sqlstate: str) -> None:
    if sqlstate == "42P01":
        raise psycopg.errors.UndefinedTable("relation does not exist")
    if sqlstate == "42501":
        raise psycopg.errors.InsufficientPrivilege("permission denied for table")
    raise psycopg.OperationalError("simulated PostgreSQL failure")


class FakeCursor:
    def __init__(self, rows: list[tuple] | None = None, rowcount: int = 0) -> None:
        self._rows = rows or []
        self.rowcount = rowcount

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakePostgres:
    """Shared PG state with READ COMMITTED selects and atomic commit/rollback."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.rows: dict[str, dict] = {}
        self.table_exists = True
        self.fail_sqlstate: str | None = None
        self.row_select_count = 0
        self.epoch_select_count = 0
        self.on_row_select = None
        self.before_activate = None
        self.statements: list[str] = []

    def connect(self) -> "FakeConnection":
        return FakeConnection(self)


class FakeConnection:
    def __init__(self, db: FakePostgres) -> None:
        self._db = db
        self._writes: dict[str, dict] = {}

    def __enter__(self) -> "FakeConnection":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None and self._writes:
            with self._db.lock:
                self._db.rows.update(copy.deepcopy(self._writes))
        self._writes = {}
        return False

    def execute(self, sql: str, params: tuple = ()) -> FakeCursor:
        db = self._db
        db.statements.append(sql)
        if not db.table_exists:
            raise psycopg.errors.UndefinedTable("relation does not exist")
        if db.fail_sqlstate:
            _raise_for_sqlstate(db.fail_sqlstate)

        if sql == store._READ_EPOCH_SQL:
            provider = params[0]
            with db.lock:
                row = db.rows.get(provider)
                result = (row["epoch"],) if row is not None else None
                db.epoch_select_count += 1
            return FakeCursor([result] if result is not None else [])

        if sql == store._READ_ROW_SQL:
            provider = params[0]
            with db.lock:
                row = db.rows.get(provider)
                # Single MVCC row snapshot taken at statement start.
                result = (
                    (
                        row["secret_version"],
                        row["ciphertext"],
                        row["nonce"],
                        row["epoch"],
                    )
                    if row is not None
                    else None
                )
                db.row_select_count += 1
                hook = db.on_row_select
                db.on_row_select = None
            if hook is not None:
                hook()
            return FakeCursor([result] if result is not None else [])

        if sql == store._TOMBSTONE_SQL:
            provider, epoch = params
            with db.lock:
                current = db.rows.get(provider)
                version = current["secret_version"] + 1 if current else 1
                self._writes[provider] = {
                    "secret_version": version,
                    "ciphertext": None,
                    "nonce": None,
                    "epoch": epoch,
                }
            return FakeCursor([(version,)], rowcount=1)

        if sql == store._ACTIVATE_SQL:
            next_version, ciphertext, nonce, active_epoch, provider, exp_ver, exp_epoch = params
            if db.before_activate is not None:
                db.before_activate()
            with db.lock:
                current = db.rows.get(provider)
                if (
                    current is None
                    or current["secret_version"] != exp_ver
                    or current["epoch"] != exp_epoch
                ):
                    return FakeCursor(rowcount=0)
                self._writes[provider] = {
                    "secret_version": next_version,
                    "ciphertext": bytes(ciphertext),
                    "nonce": bytes(nonce),
                    "epoch": active_epoch,
                }
            return FakeCursor(rowcount=1)

        raise AssertionError(f"unexpected SQL (runtime DDL is forbidden): {sql}")


DECRYPT_CALLS: list[str] = []


@pytest.fixture(autouse=True)
def _isolate_secret_modules(monkeypatch):
    DECRYPT_CALLS.clear()
    real_decrypt = store.decrypt_secret

    def counting_decrypt(kek, ciphertext, nonce, *, provider, secret_version):
        DECRYPT_CALLS.append(provider)
        return real_decrypt(
            kek, ciphertext, nonce, provider=provider, secret_version=secret_version
        )

    monkeypatch.setattr(store, "decrypt_secret", counting_decrypt)
    for module, _, _, key_env in MODULES:
        monkeypatch.setattr(module, "_pg_store", None)
        module.invalidate_cache()
    monkeypatch.delenv(store.BACKEND_ENV, raising=False)
    monkeypatch.delenv(store.KEK_FILE_ENV, raising=False)
    monkeypatch.delenv(store.ALLOW_ENV_FALLBACK_ENV, raising=False)
    yield
    for module, _, _, _ in MODULES:
        module.invalidate_cache()


def _write_kek(tmp_path, content: str = KEK_B64, mode: int = 0o600):
    path = tmp_path / "credential-kek"
    path.write_text(content, encoding="ascii")
    path.chmod(mode)
    return path


def _make_pg_store(db: FakePostgres, provider: str = "whale-alert", **kwargs):
    return store.PostgresConnectorSecretStore(
        provider,
        connect=db.connect,
        kek_loader=lambda: KEK,
        **kwargs,
    )


# ── KEK 載入（base64 / hex / 權限 / 格式 / 缺檔）─────────────────────────


@pytest.mark.parametrize("encoded", [KEK_B64, KEK_B64 + "\n", KEK_HEX, KEK_HEX.upper()])
def test_kek_loads_base64_and_hex(tmp_path, encoded):
    path = _write_kek(tmp_path, encoded)
    assert store.load_kek_file(str(path)) == KEK


def test_kek_loads_root_owned_readonly_cloud_run_mount(tmp_path):
    path = _write_kek(tmp_path, KEK_B64, mode=0o444)
    assert store.load_kek_file(str(path)) == KEK


@pytest.mark.parametrize(
    "content",
    [
        "",
        "not-base64!!!",
        "a" * 64 + "g",
        base64.b64encode(b"short").decode(),
        base64.b64encode(b"x" * 31).decode(),
        base64.b64encode(b"x" * 33).decode(),
        "00" * 31,
    ],
)
def test_kek_invalid_format_or_length_fails_closed(tmp_path, content):
    path = _write_kek(tmp_path, content)
    with pytest.raises(store.ConnectorSecretStoreError) as caught:
        store.load_kek_file(str(path))
    if content.strip():
        assert content.strip() not in str(caught.value)
    assert caught.value.__cause__ is None


@pytest.mark.parametrize("mode", [0o666, 0o664, 0o622, 0o000])
def test_kek_unsafe_or_unreadable_permissions_fail_closed(tmp_path, mode):
    path = _write_kek(tmp_path, KEK_B64, mode=mode)
    with pytest.raises(store.ConnectorSecretStoreError):
        store.load_kek_file(str(path))


def test_kek_missing_file_env_directory_and_symlink_fail_closed(tmp_path):
    with pytest.raises(store.ConnectorSecretStoreError):
        store.load_kek_from_env()
    with pytest.raises(store.ConnectorSecretStoreError):
        store.load_kek_file(str(tmp_path / "missing"))
    with pytest.raises(store.ConnectorSecretStoreError):
        store.load_kek_file(str(tmp_path))
    real = _write_kek(tmp_path, KEK_B64)
    link = tmp_path / "kek-link"
    link.symlink_to(real)
    with pytest.raises(store.ConnectorSecretStoreError):
        store.load_kek_file(str(link))


# ── AES-256-GCM 加解密與竄改偵測 ────────────────────────────────────────


def test_aes_gcm_round_trip_and_randomized_nonces():
    ciphertext1, nonce1 = store.encrypt_secret(
        KEK, SECRET_V1, provider="whale-alert", secret_version=1
    )
    ciphertext2, nonce2 = store.encrypt_secret(
        KEK, SECRET_V1, provider="whale-alert", secret_version=1
    )
    assert len(nonce1) == 12 and len(nonce2) == 12 and nonce1 != nonce2
    assert ciphertext1 != ciphertext2
    assert SECRET_V1.encode() not in ciphertext1
    assert store.decrypt_secret(
        KEK, ciphertext1, nonce1, provider="whale-alert", secret_version=1
    ) == SECRET_V1


@pytest.mark.parametrize("target", ["ciphertext", "nonce", "provider", "version", "kek"])
def test_aes_gcm_tamper_detection_fails_closed_without_leaking(target, caplog):
    ciphertext, nonce = store.encrypt_secret(
        KEK, SECRET_V1, provider="whale-alert", secret_version=2
    )
    bad_ct, bad_nonce, bad_provider, bad_version, bad_kek = (
        ciphertext, nonce, "whale-alert", 2, KEK
    )
    if target == "ciphertext":
        bad_ct = bytes([ciphertext[0] ^ 1]) + ciphertext[1:]
    elif target == "nonce":
        bad_nonce = bytes([nonce[0] ^ 1]) + nonce[1:]
    elif target == "provider":
        bad_provider = "cmc"
    elif target == "version":
        bad_version = 1
    else:
        bad_kek = bytes(reversed(KEK))

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(store.ConnectorSecretStoreError) as caught:
            store.decrypt_secret(
                bad_kek, bad_ct, bad_nonce, provider=bad_provider, secret_version=bad_version
            )
    message = str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    for material in (SECRET_V1, ciphertext.hex(), KEK.hex(), bad_kek.hex()):
        assert material not in message
        assert material not in caplog.text


def test_epoch_parser_accepts_v1_and_rejects_malformed():
    assert store.parse_epoch(None) is None
    assert store.parse_epoch("v1:revoked:" + "a" * 32) == ("revoked", None)
    assert store.parse_epoch("v1:active:7:" + "b" * 32) == ("active", 7)
    for bad in (
        "",
        "   ",
        "v1:revoked:",
        "v1:active:0:" + "b" * 32,
        "v1:active:01:" + "b" * 32,
        "v1:active:-1:" + "b" * 32,
        "v2:active:1:" + "b" * 32,
        123,
    ):
        with pytest.raises(ValueError):
            store.parse_epoch(bad)  # type: ignore[arg-type]


# ── 後端選擇與跨實例（API vs Worker）共享撤銷 ───────────────────────────


def test_backend_selection_defaults_to_ssm_and_rejects_unknown(monkeypatch):
    assert store.configured_backend() == "ssm"
    for module, _, _, key_env in MODULES:
        for env_name in (module._PARAMETER_ENV, module._LOCAL_KEY_FILE_ENV):
            monkeypatch.delenv(env_name, raising=False)
        monkeypatch.setenv(key_env, SECRET_V1)
        module.invalidate_cache()
        assert module.resolve_api_key() == (SECRET_V1, "environment")
    monkeypatch.setenv(store.BACKEND_ENV, "vault")
    for module, *_ in MODULES:
        module.invalidate_cache()
        assert module.resolve_api_key() == (None, "unavailable")
        with pytest.raises(store.ConnectorSecretStoreError):
            module.put_api_key(SECRET_V1)
        with pytest.raises(store.ConnectorSecretStoreError):
            module.clear_api_key()


def test_two_independent_stores_share_put_rotate_and_clear_revocation():
    db = FakePostgres()
    api = _make_pg_store(db)     # 模擬 API 程序
    worker = _make_pg_store(db)  # 模擬 Worker 程序

    # 初始未配置 → unconfigured，且不解密
    assert worker.resolve() == (None, "unconfigured")
    assert DECRYPT_CALLS == []

    # A 寫入 → B 讀到，DB 只存密文
    assert api.put(SECRET_V1) == store.SecretStatus(True, "postgres", None)
    row = db.rows["whale-alert"]
    assert row["secret_version"] == 2
    assert row["epoch"].startswith("v1:active:2:")
    assert SECRET_V1.encode() not in row["ciphertext"]
    assert worker.resolve() == (SECRET_V1, "postgres")
    assert worker.resolve() == (SECRET_V1, "postgres")  # 暖快取

    # A 輪替 → B 暖快取立即失效（第一次回 unavailable 並驅逐，第二次取得新值）
    api.put(SECRET_V2)
    assert worker.resolve() == (None, "unavailable")
    assert worker._cached_value is None
    assert worker.resolve() == (SECRET_V2, "postgres")

    # A clear → B 暖快取立即撤銷；tombstone 狀態絕不解密
    decrypts_before_clear = len(DECRYPT_CALLS)
    assert api.clear() == store.SecretStatus(False, "unconfigured", None)
    assert db.rows["whale-alert"]["ciphertext"] is None
    assert db.rows["whale-alert"]["nonce"] is None
    assert db.rows["whale-alert"]["epoch"].startswith("v1:revoked:")
    assert worker.resolve() == (None, "unavailable")
    assert worker._cached_value is None and worker._cached_epoch is None
    assert worker.resolve() == (None, "unconfigured")
    assert worker.resolve(force_refresh=True) == (None, "unconfigured")
    fresh_worker = _make_pg_store(db)
    assert fresh_worker.resolve() == (None, "unconfigured")
    assert len(DECRYPT_CALLS) == decrypts_before_clear

    # 撤銷後可重新啟用
    assert api.put(SECRET_V1) == store.SecretStatus(True, "postgres", None)
    assert worker.resolve() == (SECRET_V1, "postgres")


def test_tombstone_never_reads_ciphertext_even_if_row_still_has_ciphertext():
    """防禦縱深：即使 DB 異常殘留密文，只要 epoch 是 v1:revoked 就絕不解密。"""
    db = FakePostgres()
    api = _make_pg_store(db)
    worker = _make_pg_store(db)
    api.put(SECRET_V1)
    assert worker.resolve() == (SECRET_V1, "postgres")
    decrypts = len(DECRYPT_CALLS)
    db.rows["whale-alert"]["epoch"] = store.make_revoked_epoch()
    assert worker.resolve() == (None, "unavailable")
    assert worker.resolve() == (None, "unconfigured")
    assert len(DECRYPT_CALLS) == decrypts


def test_clear_commits_between_epoch_and_ciphertext_select_aborts_read():
    """單句 MVCC row 讀取：暖快取期間另一實例 clear → 單句 SELECT 直接看到
    revoked row（在任何隔離層級都不會新舊混讀），立即驅逐且不解密。"""
    db = FakePostgres()
    api = _make_pg_store(db)
    worker = _make_pg_store(db)
    api.put(SECRET_V1)
    assert worker.resolve() == (SECRET_V1, "postgres")

    decrypts_before = len(DECRYPT_CALLS)
    assert api.clear() == store.SecretStatus(False, "unconfigured", None)
    assert worker.resolve() == (None, "unavailable")
    assert worker._cached_value is None
    assert len(DECRYPT_CALLS) == decrypts_before
    assert worker.resolve() == (None, "unconfigured")
    assert len(DECRYPT_CALLS) == decrypts_before


def test_clear_during_ciphertext_read_is_detected_and_never_cached():
    """單句 SELECT 取得 active 快照後、解密完成前另一實例 clear → 解密後
    epoch 複核發現已變更為 revoked，拒絕回傳且不得寫入快取。"""
    db = FakePostgres()
    api = _make_pg_store(db)
    worker = _make_pg_store(db)
    api.put(SECRET_V1)
    worker.invalidate_cache()

    def revoke_mid_read():
        api.clear()

    db.on_row_select = revoke_mid_read
    assert worker.resolve() == (None, "unavailable")
    assert worker._cached_value is None and worker._cached_epoch is None
    assert worker.resolve() == (None, "unconfigured")


def test_local_invalidation_during_read_is_not_overwritten():
    db = FakePostgres()
    api = _make_pg_store(db)
    api.put(SECRET_V1)
    api.invalidate_cache()

    def local_reset():
        api.invalidate_cache()

    db.on_row_select = local_reset
    assert api.resolve() == (None, "unavailable")
    assert api._cached_value is None


def test_concurrent_put_and_clear_serialized_by_write_lock():
    db = FakePostgres()
    api = _make_pg_store(db)
    api.put(SECRET_V1)
    started = threading.Event()
    release = threading.Event()

    def block_activate():
        db.before_activate = None
        started.set()
        assert release.wait(timeout=5)

    db.before_activate = block_activate
    errors: list[Exception] = []
    clear_done = threading.Event()

    def run_put():
        try:
            api.put(SECRET_V2)
        except Exception as exc:
            errors.append(exc)

    def run_clear():
        try:
            api.clear()
        except Exception as exc:
            errors.append(exc)
        finally:
            clear_done.set()

    t_put = threading.Thread(target=run_put)
    t_put.start()
    assert started.wait(timeout=5)
    t_clear = threading.Thread(target=run_clear)
    t_clear.start()
    assert not clear_done.wait(timeout=0.05)
    release.set()
    t_put.join(timeout=5)
    t_clear.join(timeout=5)
    assert not t_put.is_alive() and not t_clear.is_alive()
    assert errors == []
    assert db.rows["whale-alert"]["epoch"].startswith("v1:revoked:")
    assert api.resolve() == (None, "unconfigured")


def test_failed_activation_leaves_revoked_tombstone():
    db = FakePostgres()
    api = _make_pg_store(db)
    api.put(SECRET_V1)

    def concurrent_clear():
        db.before_activate = None
        # 模擬另一程序在 activate 前搶先改了 epoch
        db.rows["whale-alert"]["epoch"] = store.make_revoked_epoch()

    db.before_activate = concurrent_clear
    with pytest.raises(store.ConnectorSecretStoreError):
        api.put(SECRET_V2)
    assert db.rows["whale-alert"]["ciphertext"] is None
    assert db.rows["whale-alert"]["epoch"].startswith("v1:revoked:")


def test_concurrent_put_from_two_instances_cas_allows_only_one_winner():
    db = FakePostgres()
    writer_a = _make_pg_store(db)
    writer_b = _make_pg_store(db)
    writer_a.put(SECRET_V1)

    def writer_b_interleaves():
        db.before_activate = None
        writer_b.put(SECRET_V2)

    db.before_activate = writer_b_interleaves
    with pytest.raises(store.ConnectorSecretStoreError, match="activation failed"):
        writer_a.put("pg-connector-secret-loser-abcdef123456")

    # B 是最後提交者；A 的 CAS 失敗不得覆寫 B 的密鑰。
    assert writer_a.resolve(force_refresh=True) == (SECRET_V2, "postgres")
    assert writer_b.resolve() == (SECRET_V2, "postgres")


def test_store_evict_cached_only_evicts_matching_populated_generation():
    db = FakePostgres()
    api = _make_pg_store(db)
    api.put(SECRET_V1)

    api.invalidate_cache()
    empty_gen = api._cache_generation
    api._evict_cached(empty_gen)
    api._evict_cached()
    assert api._cache_generation == empty_gen

    assert api.resolve() == (SECRET_V1, "postgres")
    warm_gen = api._cache_generation
    api._evict_cached(warm_gen - 1)
    assert api._cached_value == SECRET_V1
    assert api._cache_generation == warm_gen

    api._evict_cached(warm_gen)
    assert api._cached_value is None and api._cached_epoch is None
    assert api._cache_generation == warm_gen + 1


# ── 缺表／權限不足／缺 KEK／env fallback 預設關閉 ────────────────────────


@pytest.mark.parametrize("sqlstate", ["42P01", "42501"])
def test_missing_table_and_insufficient_privilege_fail_closed(sqlstate, caplog):
    db = FakePostgres()
    api = _make_pg_store(db)
    api.put(SECRET_V1)
    assert api.resolve() == (SECRET_V1, "postgres")

    db.fail_sqlstate = sqlstate
    with caplog.at_level(logging.ERROR):
        assert api.resolve() == (None, "unavailable")
        assert api._cached_value is None
        with pytest.raises(store.ConnectorSecretStoreError) as put_err:
            api.put(SECRET_V2)
        with pytest.raises(store.ConnectorSecretStoreError) as clear_err:
            api.clear()
    for exc in (put_err.value, clear_err.value):
        assert "permission denied" not in str(exc)
        assert "relation does not exist" not in str(exc)
    assert sqlstate in caplog.text
    assert SECRET_V1 not in caplog.text and SECRET_V2 not in caplog.text


@pytest.mark.parametrize("provider_module", MODULES)
def test_pg_mode_missing_kek_fails_closed_for_put_clear_and_resolve(
    provider_module, tmp_path, monkeypatch
):
    module, provider, _, key_env = provider_module
    db = FakePostgres()
    kek_path = _write_kek(tmp_path)
    monkeypatch.setenv(store.BACKEND_ENV, "postgres")
    monkeypatch.setenv(store.KEK_FILE_ENV, str(kek_path))
    monkeypatch.delenv(key_env, raising=False)
    pg = store.PostgresConnectorSecretStore(provider, connect=db.connect)
    monkeypatch.setattr(module, "_pg_store", pg)

    assert module.put_api_key(SECRET_V1) == store.SecretStatus(True, "postgres", None)
    assert module.resolve_api_key() == (SECRET_V1, "postgres")
    worker = store.PostgresConnectorSecretStore(
        provider, connect=db.connect, kek_loader=lambda: KEK
    )
    assert worker.resolve() == (SECRET_V1, "postgres")

    # KEK 掛載消失 → resolve/put 一律 fail-closed（暖快取也不得發放）；
    # 但 clear 不需 KEK，必須能提交 tombstone，讓 KEK 正常的 worker 立即撤銷。
    kek_path.unlink()
    assert module.resolve_api_key() == (None, "unavailable")
    with pytest.raises(store.ConnectorSecretStoreError):
        module.put_api_key(SECRET_V2)
    assert module.clear_api_key() == store.SecretStatus(False, "unconfigured", None)
    assert db.rows[provider]["epoch"].startswith("v1:revoked:")
    assert db.rows[provider]["ciphertext"] is None
    assert worker.resolve() == (None, "unavailable")
    assert worker._cached_value is None
    assert worker.resolve() == (None, "unconfigured")


def test_pg_mode_does_not_silently_fallback_to_env_unless_explicitly_enabled(
    tmp_path, monkeypatch
):
    db = FakePostgres()
    monkeypatch.setenv(store.BACKEND_ENV, "postgres")
    monkeypatch.setenv(store.KEK_FILE_ENV, str(_write_kek(tmp_path)))
    monkeypatch.setenv("WHALE_ALERT_API_KEY", "env-whale-key-1234567890")
    monkeypatch.setattr(
        whale_alert_secret,
        "_pg_store",
        store.PostgresConnectorSecretStore(
            "whale-alert",
            connect=db.connect,
            local_fallback=whale_alert_secret._fallback_local_or_env,
        ),
    )
    assert whale_alert_secret.resolve_api_key() == (None, "unconfigured")
    assert whale_alert_secret.clear_api_key() == store.SecretStatus(
        False, "unconfigured", None
    )

    monkeypatch.setenv(store.ALLOW_ENV_FALLBACK_ENV, "1")
    assert whale_alert_secret.resolve_api_key() == (
        "env-whale-key-1234567890",
        "environment",
    )


def test_clear_with_env_fallback_enabled_reports_active_local_source(monkeypatch):
    db = FakePostgres()
    monkeypatch.setenv(store.ALLOW_ENV_FALLBACK_ENV, "1")
    monkeypatch.setenv("CMC_PRO_API_KEY", "env-cmc-key-still-active-123456")
    pg = store.PostgresConnectorSecretStore(
        "cmc",
        connect=db.connect,
        kek_loader=lambda: KEK,
        local_fallback=cmc_secret._fallback_local_or_env,
    )
    pg.put(SECRET_V1)
    assert pg.clear() == store.SecretStatus(True, "environment", None)
    assert db.rows["cmc"]["ciphertext"] is None
    assert db.rows["cmc"]["epoch"].startswith("v1:revoked:")


def test_read_failure_logs_sanitized_error_type_and_sqlstate(caplog):
    db = FakePostgres()
    sensitive_detail = "secret-db-detail /var/run/secrets/kek-path"
    pg = store.PostgresConnectorSecretStore(
        "whale-alert",
        connect=db.connect,
        kek_loader=lambda: (_ for _ in ()).throw(
            store.ConnectorSecretStoreError("credential KEK is unavailable")
        ),
    )
    with caplog.at_level(logging.ERROR):
        assert pg.resolve() == (None, "unavailable")
    assert "error_type=ConnectorSecretStoreError" in caplog.text
    assert "sqlstate=-" in caplog.text
    assert "credential KEK is unavailable" not in caplog.text

    caplog.clear()
    db.fail_sqlstate = "42501"
    ok_pg = _make_pg_store(db)
    with caplog.at_level(logging.ERROR):
        assert ok_pg.resolve() == (None, "unavailable")
    assert "error_type=InsufficientPrivilege" in caplog.text
    assert "sqlstate=42501" in caplog.text
    assert "permission denied" not in caplog.text

    caplog.clear()
    db.fail_sqlstate = None

    def broken_connect():
        raise psycopg.OperationalError(sensitive_detail)

    broken_pg = store.PostgresConnectorSecretStore(
        "whale-alert", connect=broken_connect, kek_loader=lambda: KEK
    )
    with caplog.at_level(logging.ERROR):
        assert broken_pg.resolve() == (None, "unavailable")
    assert "error_type=OperationalError" in caplog.text
    assert sensitive_detail not in caplog.text


@pytest.mark.parametrize("module", [m[0] for m in MODULES])
def test_get_pg_store_singleton_is_thread_safe(module):
    barrier = threading.Barrier(8)
    instances = []

    def get_instance():
        barrier.wait(timeout=5)
        instances.append(module._get_pg_store())

    threads = [threading.Thread(target=get_instance) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert len(instances) == 8
    assert all(instance is instances[0] for instance in instances)


@pytest.mark.parametrize("provider_module", MODULES)
def test_all_three_connector_modules_use_pg_backend(
    provider_module, tmp_path, monkeypatch
):
    module, provider, _, key_env = provider_module
    db = FakePostgres()
    monkeypatch.setenv(store.BACKEND_ENV, "postgres")
    monkeypatch.setenv(store.KEK_FILE_ENV, str(_write_kek(tmp_path, KEK_HEX)))
    monkeypatch.setenv(key_env, "env-key-should-not-be-used-123456")
    monkeypatch.setattr(
        module,
        "_pg_store",
        store.PostgresConnectorSecretStore(provider, connect=db.connect),
    )

    status = module.put_api_key(SECRET_V1).as_dict()
    assert status == {
        "configured": True,
        "source": "postgres",
        "last_verified_at": None,
    }
    assert SECRET_V1 not in json.dumps(status)
    assert module.resolve_api_key() == (SECRET_V1, "postgres")
    assert module.status().as_dict()["source"] == "postgres"
    assert module.clear_api_key().as_dict() == {
        "configured": False,
        "source": "unconfigured",
        "last_verified_at": None,
    }
    assert module.resolve_api_key() == (None, "unconfigured")


@pytest.mark.parametrize(
    "module,provider,ok_payload",
    [
        (whale_alert_secret, "whale-alert", b'{"result":"success","transactions":[]}'),
        (
            cmc_secret,
            "cmc",
            b'{"data":{"BTC":{"quote":{"USD":{"price":67000.5}}}}}',
        ),
        (
            etherscan_secret,
            "etherscan",
            b'{"status":"1","result":{"SafeGasPrice":"23"}}',
        ),
    ],
)
def test_verify_connection_in_pg_mode_never_touches_ssm(
    module, provider, ok_payload, tmp_path, monkeypatch
):
    db = FakePostgres()
    monkeypatch.setenv(store.BACKEND_ENV, "postgres")
    monkeypatch.setenv(store.KEK_FILE_ENV, str(_write_kek(tmp_path)))
    monkeypatch.setattr(
        module,
        "_pg_store",
        store.PostgresConnectorSecretStore(provider, connect=db.connect),
    )
    monkeypatch.setattr(
        module,
        "_ssm_client",
        lambda: pytest.fail("PG mode must not call AWS SSM"),
    )
    module.put_api_key(SECRET_V1)
    result = module.verify_connection(fetcher=lambda *a, **kw: ok_payload).as_dict()
    assert result["configured"] is True
    assert result["source"] == "postgres"
    assert result["last_verified_at"]


def test_logs_and_errors_never_expose_plaintext_kek_or_ciphertext(tmp_path, caplog):
    db = FakePostgres()
    kek_path = _write_kek(tmp_path)
    pg = store.PostgresConnectorSecretStore(
        "whale-alert",
        connect=db.connect,
        kek_loader=lambda: store.load_kek_file(str(kek_path)),
    )
    with caplog.at_level(logging.DEBUG):
        pg.put(SECRET_V1)
        pg.resolve()
        pg.clear()
        db.fail_sqlstate = "42501"
        pg.resolve()
        with pytest.raises(store.ConnectorSecretStoreError):
            pg.put(SECRET_V2)
        store.load_kek_file(str(kek_path))
    assert SECRET_V1 not in caplog.text and SECRET_V2 not in caplog.text
    assert KEK_B64 not in caplog.text and KEK_HEX not in caplog.text
    for row in db.rows.values():
        if row["ciphertext"]:
            assert row["ciphertext"].hex() not in caplog.text


# ── web.py Admin 端點：PG 後端成功路徑與安全錯誤（無 500 堆疊／敏感細節）──


def _admin_request(method: str, path: str, *, token: str, body: dict | None = None):
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    handler = web.Handler.__new__(web.Handler)
    handler.client_address = ("127.0.0.1", 12345)
    handler.path = path
    handler.wfile = BytesIO()
    msg = Message()
    msg["X-Admin-Token"] = token
    msg["X-Forwarded-Proto"] = "https"
    if body is not None:
        msg["Content-Type"] = "application/json"
        msg["Content-Length"] = str(len(raw))
    handler.headers = msg
    handler.rfile = BytesIO(raw)
    captured: list[int] = []
    handler.send_response = lambda code: captured.append(code)
    handler.send_header = lambda name, val: None
    handler.end_headers = lambda: None
    if method == "GET":
        handler.do_GET()
    else:
        handler.do_POST()
    return captured[0], handler.wfile.getvalue().decode("utf-8")


@pytest.mark.parametrize(
    "module,provider,path,_", [m for m in MODULES if m[2] is not None]
)
def test_web_admin_endpoints_work_with_postgres_backend(
    module, provider, path, _, tmp_path, monkeypatch
):
    db = FakePostgres()
    admin_token = "unit-test-admin-token-0123456789abcdef"
    monkeypatch.setattr(web, "ADMIN_TOKEN", admin_token)
    monkeypatch.setattr(web, "TRUST_PROXY", True)
    monkeypatch.setenv(store.BACKEND_ENV, "postgres")
    monkeypatch.setenv(store.KEK_FILE_ENV, str(_write_kek(tmp_path)))
    monkeypatch.setattr(
        module,
        "_pg_store",
        store.PostgresConnectorSecretStore(provider, connect=db.connect),
    )

    code, body = _admin_request("GET", path, token=admin_token)
    assert code == 200 and json.loads(body)["data"]["source"] == "unconfigured"

    code, body = _admin_request(
        "POST", path, token=admin_token, body={"action": "set", "api_key": SECRET_V1}
    )
    assert code == 200
    assert json.loads(body)["data"] == {
        "configured": True,
        "source": "postgres",
        "last_verified_at": None,
    }
    assert SECRET_V1 not in body

    code, body = _admin_request("GET", path, token=admin_token)
    assert code == 200 and json.loads(body)["data"]["configured"] is True

    code, body = _admin_request("POST", path, token=admin_token, body={"action": "clear"})
    assert code == 200 and json.loads(body)["data"]["configured"] is False

    # 缺表 / 缺 KEK → 通用 502，無堆疊或敏感細節
    db.fail_sqlstate = "42P01"
    for action_payload in ({"action": "set", "api_key": SECRET_V2}, {"action": "clear"}):
        code, body = _admin_request("POST", path, token=admin_token, body=action_payload)
        assert code == 502
        parsed = json.loads(body)
        assert parsed["error"]["code"] == "upstream_error"
        assert "Traceback" not in body and "42P01" not in body
        assert SECRET_V2 not in body and KEK_B64 not in body and str(tmp_path) not in body
