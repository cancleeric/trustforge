"""Single-installation encrypted BYOK key store (local development only).

This is the bridge for a single installer supplying one provider key.  The
plaintext key is held only in process memory and never returned by the API;
the SQLite row contains AES-256-GCM ciphertext.  A local 0600 KEK file is
required.  Production and multi-tenant storage are separate designs.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import secrets
import sqlite3
import stat
import time
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

DB_ENV = "TRUSTFORGE_BYOK_INSTALLER_DB"
KEK_ENV = "TRUSTFORGE_BYOK_INSTALLER_KEK_FILE"
_TABLE = "byok_installer_key"
_KEK_BYTES = 32
_NONCE_BYTES = 12
_MAX_KEY_BYTES = 4096
_PROVIDER_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_AAD_PREFIX = b"trustforge-byok-installer/v1\x00"


class ByokStoreError(RuntimeError):
    """Sanitized installer-key store failure; never includes the key."""


def _development() -> bool:
    return os.getenv("TRUSTFORGE_ENV", "").strip().lower() == "development"


def _valid_key(value: object) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= _MAX_KEY_BYTES
        and all(33 <= ord(char) <= 126 for char in value)
    )


def _private_stat(path: Path, *, max_size: int, min_size: int = 1) -> os.stat_result | None:
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or not min_size <= info.st_size <= max_size
    ):
        return None
    return info


def _kek() -> bytes:
    path = os.getenv(KEK_ENV, "").strip()
    if not path or _private_stat(Path(path), max_size=256) is None:
        raise ByokStoreError("BYOK installer encryption key is unavailable")
    try:
        raw = Path(path).read_text(encoding="ascii").strip()
        if re.fullmatch(r"[0-9a-fA-F]{64}", raw):
            kek = bytes.fromhex(raw)
        else:
            kek = base64.b64decode(raw, validate=True)
    except (OSError, UnicodeDecodeError, binascii.Error, ValueError):
        raise ByokStoreError("BYOK installer encryption key is invalid") from None
    if len(kek) != _KEK_BYTES:
        raise ByokStoreError("BYOK installer encryption key is invalid")
    return kek


def _db_path(*, create: bool) -> Path | None:
    path = os.getenv(DB_ENV, "").strip()
    if not path:
        return None
    candidate = Path(path)
    if _private_stat(candidate, max_size=50_000_000, min_size=0) is None:
        if not create or candidate.exists() or candidate.is_symlink():
            return None
        try:
            candidate.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            descriptor = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(descriptor)
        except OSError:
            return None
        if _private_stat(candidate, max_size=50_000_000, min_size=0) is None:
            return None
    return candidate


def _aad(provider: str) -> bytes:
    return _AAD_PREFIX + provider.encode("ascii")


def _connect(path: Path, *, readonly: bool):
    mode = "ro" if readonly else "rwc"
    connection = sqlite3.connect(f"file:{path}?mode={mode}", uri=True, timeout=5)
    connection.execute("PRAGMA trusted_schema=OFF")
    return connection


def configured() -> bool:
    """Whether this process may use the local installer key store."""
    return bool(_development() and os.getenv(DB_ENV, "").strip() and os.getenv(KEK_ENV, "").strip())


def load_installer_key() -> tuple[str, str] | None:
    """Read and decrypt the single installer key; failures fail closed."""
    if not configured():
        return None
    path = _db_path(create=False)
    if path is None:
        return None
    try:
        connection = _connect(path, readonly=True)
        try:
            row = connection.execute(
                "SELECT provider, ciphertext, nonce FROM byok_installer_key "
                "WHERE singleton = 1"
            ).fetchone()
        finally:
            connection.close()
        if (
            not row
            or not isinstance(row[0], str)
            or not _PROVIDER_RE.fullmatch(row[0])
            or not isinstance(row[1], (bytes, bytearray, memoryview))
            or not isinstance(row[2], (bytes, bytearray, memoryview))
            or len(row[2]) != _NONCE_BYTES
        ):
            return None
        plaintext = AESGCM(_kek()).decrypt(
            bytes(row[2]), bytes(row[1]), _aad(row[0])
        ).decode("utf-8")
        if not _valid_key(plaintext):
            return None
        return row[0], plaintext
    except (OSError, sqlite3.Error, UnicodeDecodeError, InvalidTag, ByokStoreError, ValueError, TypeError):
        return None


def save_installer_key(provider: str, key: str) -> None:
    """Encrypt and upsert the single installer key (explicit installer action)."""
    if not configured():
        raise ByokStoreError("BYOK installer key store is unavailable")
    if not isinstance(provider, str) or not _PROVIDER_RE.fullmatch(provider) or not _valid_key(key):
        raise ByokStoreError("BYOK installer key input is invalid")
    path = _db_path(create=True)
    if path is None:
        raise ByokStoreError("BYOK installer key store is unavailable")
    kek = _kek()
    nonce = secrets.token_bytes(_NONCE_BYTES)
    ciphertext = AESGCM(kek).encrypt(nonce, key.encode("utf-8"), _aad(provider))
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        connection = _connect(path, readonly=False)
        try:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS byok_installer_key ("
                "singleton INTEGER PRIMARY KEY CHECK (singleton = 1), "
                "provider TEXT NOT NULL, ciphertext BLOB NOT NULL, "
                "nonce BLOB NOT NULL, updated_at TEXT NOT NULL)"
            )
            connection.execute(
                "INSERT INTO byok_installer_key "
                "(singleton, provider, ciphertext, nonce, updated_at) "
                "VALUES (1, ?, ?, ?, ?) "
                "ON CONFLICT(singleton) DO UPDATE SET "
                "provider = excluded.provider, ciphertext = excluded.ciphertext, "
                "nonce = excluded.nonce, updated_at = excluded.updated_at",
                (provider, ciphertext, nonce, now),
            )
            connection.commit()
        finally:
            connection.close()
    except sqlite3.Error:
        raise ByokStoreError("BYOK installer key store is unavailable") from None
    if _private_stat(path, max_size=50_000_000) is None:
        raise ByokStoreError("BYOK installer key store is unavailable")


def clear_installer_key() -> None:
    """Remove the single installer key if the store exists."""
    if not _development():
        raise ByokStoreError("BYOK installer key store is unavailable")
    path = _db_path(create=False)
    if path is None:
        return
    try:
        connection = _connect(path, readonly=False)
        try:
            connection.execute("DELETE FROM byok_installer_key WHERE singleton = 1")
            connection.commit()
        finally:
            connection.close()
    except sqlite3.Error:
        raise ByokStoreError("BYOK installer key store is unavailable") from None
