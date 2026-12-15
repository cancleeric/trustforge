import secrets
import sqlite3

import pytest

from trustforge import byok, byok_store

KEY = "synthetic-installer-key-1234567890"
ORIGIN = "http://127.0.0.1:4174"


def _setup(monkeypatch, tmp_path, *, mode=0o600):
    kek = tmp_path / "byok-installer.kek"
    kek.write_text(secrets.token_hex(32), encoding="ascii")
    kek.chmod(mode)
    db = tmp_path / "byok-installer.sqlite3"
    monkeypatch.setenv("TRUSTFORGE_ENV", "development")
    monkeypatch.setenv("TRUSTFORGE_BYOK_ENABLED", "1")
    monkeypatch.setenv("TRUSTFORGE_BYOK_ALLOWED_ORIGINS", ORIGIN)
    monkeypatch.setenv(byok_store.KEK_ENV, str(kek))
    monkeypatch.setenv(byok_store.DB_ENV, str(db))
    return db


def test_installer_key_roundtrip_is_encrypted_and_not_returned(monkeypatch, tmp_path):
    db = _setup(monkeypatch, tmp_path)
    byok_store.save_installer_key("deepseek", KEY)
    assert byok_store.load_installer_key() == ("deepseek", KEY)
    assert byok.metadata()["installer_key"] == {"available": True, "provider": "deepseek"}
    assert byok.installer_key_for("deepseek") == KEY
    assert byok.installer_key_for("openai") is None
    assert KEY.encode() not in db.read_bytes()
    connection = sqlite3.connect(db)
    try:
        row = connection.execute(
            "SELECT provider, ciphertext, nonce FROM byok_installer_key WHERE singleton=1"
        ).fetchone()
    finally:
        connection.close()
    assert row and row[0] == "deepseek" and row[1] and row[2]
    assert KEY.encode() not in row[1]


def test_corrupt_store_fails_closed(monkeypatch, tmp_path):
    db = _setup(monkeypatch, tmp_path)
    byok_store.save_installer_key("deepseek", KEY)
    connection = sqlite3.connect(db)
    try:
        connection.execute("UPDATE byok_installer_key SET ciphertext = zeroblob(32) WHERE singleton=1")
        connection.commit()
    finally:
        connection.close()
    assert byok_store.load_installer_key() is None
    assert byok.metadata()["installer_key"]["available"] is False


def test_store_is_disabled_in_production_and_with_unsafe_kek(monkeypatch, tmp_path):
    db = _setup(monkeypatch, tmp_path)
    byok_store.save_installer_key("deepseek", KEY)
    monkeypatch.setenv("TRUSTFORGE_ENV", "production")
    assert byok_store.configured() is False
    assert byok_store.load_installer_key() is None
    with pytest.raises(byok_store.ByokStoreError):
        byok_store.save_installer_key("deepseek", KEY)
    monkeypatch.setenv("TRUSTFORGE_ENV", "development")
    (tmp_path / "byok-installer.kek").chmod(0o644)
    assert byok_store.load_installer_key() is None
    assert db.exists()


def test_clear_removes_the_single_key(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    byok_store.save_installer_key("deepseek", KEY)
    byok_store.clear_installer_key()
    assert byok_store.load_installer_key() is None
    assert byok.metadata()["installer_key"] == {"available": False, "provider": None}
