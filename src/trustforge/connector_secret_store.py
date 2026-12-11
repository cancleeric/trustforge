"""Shared connector credential contract and PostgreSQL secret store (#1565).

Provides one backend-neutral revocation-epoch contract, AES-256-GCM envelope
encryption (KEK mounted from GCP Secret Manager), and a DML-only PostgreSQL
store shared by Whale Alert / CMC / Etherscan. Runtime never executes DDL.

Security invariants:
  - Plaintext API keys, the KEK, and ciphertext never appear in logs or errors.
  - Missing/invalid KEK, unknown backend, missing table, or insufficient DB
    privilege always fail closed (never fall back to a stale cache).
  - ``v1:revoked:<nonce>`` is committed BEFORE overwrite/clear; while revoked,
    readers never SELECT or decrypt ciphertext.
  - ``v1:active:<version>:<nonce>`` binds the exact monotonic ``secret_version``
    via AES-GCM AAD, so ciphertext cannot be swapped across providers/versions.
"""

from __future__ import annotations

import base64
import binascii
import logging
import os
import re
import secrets
import stat
import threading
import time
from dataclasses import dataclass
from typing import Callable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

logger = logging.getLogger(__name__)

BACKEND_ENV = "TRUSTFORGE_CONNECTOR_SECRET_BACKEND"
KEK_FILE_ENV = "TRUSTFORGE_CREDENTIAL_KEK_FILE"
ALLOW_ENV_FALLBACK_ENV = "TRUSTFORGE_CONNECTOR_SECRET_ALLOW_ENV_FALLBACK"
TABLE = "trustforge.connector_secrets"

EPOCH_PREFIX = "v1"
STATE_REVOKED = "revoked"
STATE_ACTIVE = "active"

_PROVIDER_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_HEX_KEK_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_KEK_BYTES = 32
_KEK_MAX_FILE_BYTES = 256
_NONCE_BYTES = 12
_MAX_PLAINTEXT_BYTES = 512
_MAX_CIPHERTEXT_BYTES = 4096
_MAX_CACHE_TTL_SECONDS = 15.0
_AAD_PREFIX = "trustforge-connector-secret/v1"

_READ_EPOCH_SQL = (
    "SELECT epoch FROM trustforge.connector_secrets WHERE provider = %s"
)
# Single-statement MVCC row read: (secret_version, ciphertext, nonce, epoch) are
# always from one consistent row snapshot under any transaction isolation level.
_READ_ROW_SQL = (
    "SELECT secret_version, ciphertext, nonce, epoch "
    "FROM trustforge.connector_secrets WHERE provider = %s"
)
_TOMBSTONE_SQL = (
    "INSERT INTO trustforge.connector_secrets "
    "(provider, secret_version, ciphertext, nonce, epoch, updated_at) "
    "VALUES (%s, 1, NULL, NULL, %s, now()) "
    "ON CONFLICT (provider) DO UPDATE SET "
    "secret_version = trustforge.connector_secrets.secret_version + 1, "
    "ciphertext = NULL, nonce = NULL, epoch = EXCLUDED.epoch, updated_at = now() "
    "RETURNING secret_version"
)
_ACTIVATE_SQL = (
    "UPDATE trustforge.connector_secrets "
    "SET secret_version = %s, ciphertext = %s, nonce = %s, epoch = %s, updated_at = now() "
    "WHERE provider = %s AND secret_version = %s AND epoch = %s"
)


class ConnectorSecretStoreError(RuntimeError):
    """Sanitized store/config failure; never carries secret material or chains."""


@dataclass(frozen=True)
class SecretStatus:
    configured: bool
    source: str
    last_verified_at: str | None

    def as_dict(self) -> dict[str, object]:
        return {
            "configured": self.configured,
            "source": self.source,
            "last_verified_at": self.last_verified_at,
        }


def validate_secret(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("API key must be a string")
    clean = value.strip()
    if len(clean) < 16 or len(clean) > 512 or any(ch.isspace() for ch in clean):
        raise ValueError("API key format is invalid")
    return clean


def read_local_fallback(file_env: str, key_env: str) -> tuple[str | None, str]:
    """本機檔案 / 環境變數 fallback（僅在明確允許時由呼叫端使用）。"""
    key_file = os.getenv(file_env, "").strip()
    if key_file:
        try:
            path_stat = os.lstat(key_file)
            if (
                not stat.S_ISREG(path_stat.st_mode)
                or stat.S_IMODE(path_stat.st_mode) != 0o600
                or path_stat.st_uid != os.getuid()
                or path_stat.st_size > 512
            ):
                return None, "unavailable"
            with open(key_file, encoding="utf-8") as handle:
                local_file_value = handle.read(513).strip()
            return validate_secret(local_file_value), "file"
        except (OSError, ValueError):
            return None, "unavailable"
    local = os.getenv(key_env, "").strip()
    return (local or None), ("environment" if local else "unconfigured")


def configured_backend() -> str:
    """Return ``ssm`` (default) or ``postgres``; unknown values fail closed."""
    backend = os.getenv(BACKEND_ENV, "ssm").strip().lower() or "ssm"
    if backend not in ("ssm", "postgres"):
        raise ConnectorSecretStoreError("unsupported connector secret backend")
    return backend


def env_fallback_allowed() -> bool:
    """PG 模式下是否明確允許 env/file fallback（預設 False，密鑰以 DB 為準）。"""
    return os.getenv(ALLOW_ENV_FALLBACK_ENV, "").strip().lower() in ("1", "true", "yes")


def parse_epoch(epoch: str | None) -> tuple[str, int | None] | None:
    """Parse v1 epoch into (state, secret_version); None means no epoch row yet."""
    if epoch is None:
        return None
    if not isinstance(epoch, str):
        raise ValueError("invalid connector secret epoch format")
    parts = epoch.split(":")
    if parts[0] == EPOCH_PREFIX and len(parts) in (3, 4) and parts[-1]:
        if len(parts) == 3 and parts[1] == STATE_REVOKED:
            return STATE_REVOKED, None
        if (
            len(parts) == 4
            and parts[1] == STATE_ACTIVE
            and parts[2].isascii()
            and parts[2].isdigit()
        ):
            version = int(parts[2])
            if version > 0 and str(version) == parts[2]:
                return STATE_ACTIVE, version
    raise ValueError("invalid connector secret epoch format")


def make_revoked_epoch() -> str:
    return f"{EPOCH_PREFIX}:{STATE_REVOKED}:{secrets.token_hex(16)}"


def make_active_epoch(version: int) -> str:
    if type(version) is not int or version <= 0:
        raise ValueError("invalid connector secret version")
    return f"{EPOCH_PREFIX}:{STATE_ACTIVE}:{version}:{secrets.token_hex(16)}"


def _read_protected_bytes(path: str, max_bytes: int) -> bytes:
    if not path or "\x00" in path:
        raise ConnectorSecretStoreError("protected credential file is unavailable")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise ConnectorSecretStoreError("protected credential file is unavailable") from None
    try:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid not in {0, os.geteuid()}
            or stat.S_IMODE(before.st_mode) & 0o022
            or not stat.S_IMODE(before.st_mode) & 0o444
            or not 1 <= before.st_size <= max_bytes
        ):
            raise ConnectorSecretStoreError("protected credential file metadata is unsafe")
        raw = os.read(descriptor, max_bytes + 1)
        after = os.fstat(descriptor)
        identity_before = (
            before.st_dev, before.st_ino, before.st_size,
            before.st_mtime_ns, before.st_ctime_ns,
        )
        identity_after = (
            after.st_dev, after.st_ino, after.st_size,
            after.st_mtime_ns, after.st_ctime_ns,
        )
        if len(raw) != before.st_size or identity_before != identity_after:
            raise ConnectorSecretStoreError("protected credential file changed during read")
        return raw
    except OSError:
        raise ConnectorSecretStoreError("protected credential file is unavailable") from None
    finally:
        os.close(descriptor)


def load_kek_file(path: str) -> bytes:
    """Load a 32-byte AES-256 KEK encoded as base64 or 64-char hex (fail-closed)."""
    raw = _read_protected_bytes(path, _KEK_MAX_FILE_BYTES)
    try:
        text = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        raise ConnectorSecretStoreError("credential KEK encoding is invalid") from None
    try:
        if _HEX_KEK_RE.fullmatch(text):
            kek = bytes.fromhex(text)
        else:
            kek = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise ConnectorSecretStoreError("credential KEK encoding is invalid") from None
    if len(kek) != _KEK_BYTES:
        raise ConnectorSecretStoreError("credential KEK length is invalid")
    return kek


def load_kek_from_env() -> bytes:
    return load_kek_file(os.getenv(KEK_FILE_ENV, "").strip())


def _aad(provider: str, secret_version: int) -> bytes:
    if not _PROVIDER_RE.fullmatch(provider):
        raise ConnectorSecretStoreError("invalid connector provider")
    if type(secret_version) is not int or secret_version <= 0:
        raise ConnectorSecretStoreError("invalid connector secret version")
    return f"{_AAD_PREFIX}:{provider}:{secret_version}".encode("ascii")


def encrypt_secret(
    kek: bytes,
    plaintext: str,
    *,
    provider: str,
    secret_version: int,
) -> tuple[bytes, bytes]:
    """Encrypt with AES-256-GCM; returns (ciphertext_with_tag, 12-byte nonce)."""
    if not isinstance(kek, bytes) or len(kek) != _KEK_BYTES:
        raise ConnectorSecretStoreError("credential KEK length is invalid")
    if not isinstance(plaintext, str):
        raise ValueError("API key must be a string")
    encoded = plaintext.encode("utf-8")
    if not 1 <= len(encoded) <= _MAX_PLAINTEXT_BYTES:
        raise ValueError("API key format is invalid")
    aad = _aad(provider, secret_version)
    nonce = secrets.token_bytes(_NONCE_BYTES)
    ciphertext = AESGCM(kek).encrypt(nonce, encoded, aad)
    return ciphertext, nonce


def decrypt_secret(
    kek: bytes,
    ciphertext: bytes | bytearray | memoryview,
    nonce: bytes | bytearray | memoryview,
    *,
    provider: str,
    secret_version: int,
) -> str:
    """Decrypt and authenticate AES-256-GCM envelope; any tamper fails closed."""
    if not isinstance(kek, bytes) or len(kek) != _KEK_BYTES:
        raise ConnectorSecretStoreError("credential KEK length is invalid")
    if not isinstance(ciphertext, (bytes, bytearray, memoryview)) or not isinstance(
        nonce, (bytes, bytearray, memoryview)
    ):
        raise ConnectorSecretStoreError("connector secret decryption failed")
    ciphertext_bytes = bytes(ciphertext)
    nonce_bytes = bytes(nonce)
    if (
        len(nonce_bytes) != _NONCE_BYTES
        or not 17 <= len(ciphertext_bytes) <= _MAX_CIPHERTEXT_BYTES
    ):
        raise ConnectorSecretStoreError("connector secret decryption failed")
    aad = _aad(provider, secret_version)
    try:
        plaintext = AESGCM(kek).decrypt(nonce_bytes, ciphertext_bytes, aad)
        return validate_secret(plaintext.decode("utf-8"))
    except (InvalidTag, UnicodeDecodeError, ValueError, TypeError):
        raise ConnectorSecretStoreError("connector secret decryption failed") from None


class PostgresConnectorSecretStore:
    """DML-only PostgreSQL store with shared revocation epoch and bounded cache.

    One row per ``provider`` in ``trustforge.connector_secrets``. Table creation
    is owned exclusively by ``docs/db-steps/gcp-connector-credentials/``.
    """

    def __init__(
        self,
        provider: str,
        *,
        connect: Callable | None = None,
        kek_loader: Callable[[], bytes] | None = None,
        local_fallback: Callable[[], tuple[str | None, str]] | None = None,
        cache_ttl_seconds: float = _MAX_CACHE_TTL_SECONDS,
    ) -> None:
        if not _PROVIDER_RE.fullmatch(provider):
            raise ValueError("invalid connector provider")
        self._provider = provider
        self._connect = connect
        self._kek_loader = kek_loader or load_kek_from_env
        self._local_fallback = local_fallback
        self._cache_ttl_seconds = min(
            max(float(cache_ttl_seconds), 0.0), _MAX_CACHE_TTL_SECONDS
        )
        self._lock = threading.Lock()
        # Serializes put()/clear() in this process; lock order is always
        # _write_lock -> _lock, and _lock never performs DB I/O.
        self._write_lock = threading.Lock()
        self._cached_value: str | None = None
        self._cached_epoch: str | None = None
        self._cached_at = 0.0
        self._cache_generation = 0

    @property
    def provider(self) -> str:
        return self._provider

    def _open_connection(self):
        if self._connect is not None:
            return self._connect()
        from .pg_connect import connect_from_env

        return connect_from_env()

    def invalidate_cache(self) -> None:
        with self._lock:
            self._cached_value = None
            self._cached_epoch = None
            self._cached_at = 0.0
            self._cache_generation += 1

    def _evict_cached(self, expected_generation: int | None = None) -> None:
        """Evict only a populated cache unchanged since expected_generation."""
        with self._lock:
            if (
                expected_generation is not None
                and self._cache_generation != expected_generation
            ):
                return
            if self._cached_value is not None or self._cached_epoch is not None:
                self._cached_value = None
                self._cached_epoch = None
                self._cached_at = 0.0
                self._cache_generation += 1

    def _read_epoch(self, conn) -> str | None:
        row = conn.execute(_READ_EPOCH_SQL, (self._provider,)).fetchone()
        if row is None:
            return None
        epoch = row[0]
        if epoch is not None and (not isinstance(epoch, str) or not epoch.strip()):
            raise ConnectorSecretStoreError("invalid connector secret epoch")
        return epoch

    def _read_row(self, conn) -> tuple:
        row = conn.execute(_READ_ROW_SQL, (self._provider,)).fetchone()
        if row is None:
            return None, None, None, None
        if not isinstance(row, (tuple, list)) or len(row) != 4:
            raise ConnectorSecretStoreError("invalid connector secret row")
        secret_version, ciphertext, nonce, epoch = row
        if epoch is not None and (not isinstance(epoch, str) or not epoch.strip()):
            raise ConnectorSecretStoreError("invalid connector secret epoch")
        return secret_version, ciphertext, nonce, epoch

    def _write_tombstone(self, conn) -> tuple[int, str]:
        epoch = make_revoked_epoch()
        row = conn.execute(_TOMBSTONE_SQL, (self._provider, epoch)).fetchone()
        version = row[0] if row is not None else None
        if type(version) is not int or version <= 0:
            raise ConnectorSecretStoreError("connector secret store write failed")
        return version, epoch

    def _missing_or_revoked(
        self, generation: int, allow_env_fallback: bool
    ) -> tuple[str | None, str]:
        self._evict_cached(generation)
        if (
            allow_env_fallback
            and env_fallback_allowed()
            and self._local_fallback is not None
        ):
            return self._local_fallback()
        return None, "unconfigured"

    def resolve(
        self,
        *,
        force_refresh: bool = False,
        allow_env_fallback: bool = True,
    ) -> tuple[str | None, str]:
        """Resolve from DB only (unless explicitly opted into env fallback)."""
        now = time.monotonic()
        with self._lock:
            generation = self._cache_generation
            cached_value = self._cached_value
            cached_epoch = self._cached_epoch
            cache_hit = (
                not force_refresh
                and cached_value is not None
                and cached_epoch is not None
                and now - self._cached_at < self._cache_ttl_seconds
            )

        try:
            kek = self._kek_loader()
            with self._open_connection() as conn:
                secret_version, ciphertext, nonce, epoch = self._read_row(conn)
                # Parse epoch FIRST: revoked / missing rows never decrypt or
                # trust ciphertext, even if a corrupted row still carries bytes.
                parsed = parse_epoch(epoch)

                if cache_hit:
                    with self._lock:
                        still_current = (
                            generation == self._cache_generation
                            and self._cached_value == cached_value
                            and self._cached_epoch == cached_epoch
                        )
                    if not still_current:
                        return None, "unavailable"
                    if (
                        parsed is not None
                        and parsed[0] == STATE_ACTIVE
                        and epoch == cached_epoch
                    ):
                        return cached_value, "postgres"
                    self._evict_cached(generation)
                    return None, "unavailable"

                if parsed is None or parsed[0] == STATE_REVOKED:
                    return self._missing_or_revoked(generation, allow_env_fallback)

                if type(secret_version) is not int or secret_version != parsed[1]:
                    self._evict_cached(generation)
                    return None, "unavailable"
                clean = decrypt_secret(
                    kek,
                    ciphertext,
                    nonce,
                    provider=self._provider,
                    secret_version=secret_version,
                )
                after_epoch = self._read_epoch(conn)
                if after_epoch != epoch:
                    # Revoked/rotated while reading: never return or cache it.
                    self._evict_cached(generation)
                    return None, "unavailable"
        except Exception as exc:
            self._log_read_failure(exc)
            self._evict_cached(generation)
            return None, "unavailable"

        with self._lock:
            if generation != self._cache_generation:
                return None, "unavailable"
            self._cached_value = clean
            self._cached_epoch = epoch
            self._cached_at = now
        return clean, "postgres"

    def put(self, value: str) -> SecretStatus:
        clean = validate_secret(value)
        with self._write_lock:
            self.invalidate_cache()
            kek = self._kek_loader()
            try:
                # 1) Commit a revoked tombstone in its own transaction BEFORE
                #    overwriting: concurrent readers immediately fail closed, and
                #    any crash/conflict below leaves the provider revoked.
                with self._open_connection() as conn:
                    tombstone_version, tombstone_epoch = self._write_tombstone(conn)
                next_version = tombstone_version + 1
                ciphertext, nonce = encrypt_secret(
                    kek,
                    clean,
                    provider=self._provider,
                    secret_version=next_version,
                )
                # 2) CAS-publish v1:active bound to the exact tombstone we wrote.
                with self._open_connection() as conn:
                    cursor = conn.execute(
                        _ACTIVATE_SQL,
                        (
                            next_version,
                            ciphertext,
                            nonce,
                            make_active_epoch(next_version),
                            self._provider,
                            tombstone_version,
                            tombstone_epoch,
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise ConnectorSecretStoreError(
                            "connector secret activation failed"
                        )
            except ConnectorSecretStoreError:
                self.invalidate_cache()
                raise
            except Exception as exc:
                self.invalidate_cache()
                self._log_write_failure("put", exc)
                raise ConnectorSecretStoreError(
                    "connector secret store write failed"
                ) from None

            self.invalidate_cache()
            resolved, source = self.resolve(
                force_refresh=True, allow_env_fallback=False
            )
            if source != "postgres" or resolved != clean:
                self.invalidate_cache()
                raise ConnectorSecretStoreError(
                    "connector secret activation verification failed"
                )
            return SecretStatus(True, "postgres", None)

    def clear(self) -> SecretStatus:
        with self._write_lock:
            self.invalidate_cache()
            # Revocation writes only a tombstone and wipes ciphertext; it must NOT
            # require the KEK, so a lost/corrupted KEK never blocks emergency revoke.
            try:
                with self._open_connection() as conn:
                    # Atomic tombstone + ciphertext wipe in a single committed UPSERT.
                    self._write_tombstone(conn)
            except Exception as exc:
                self.invalidate_cache()
                self._log_write_failure("clear", exc)
                raise ConnectorSecretStoreError(
                    "connector secret store write failed"
                ) from None
            self.invalidate_cache()
            if env_fallback_allowed() and self._local_fallback is not None:
                value, source = self._local_fallback()
                return SecretStatus(bool(value), source, None)
            return SecretStatus(False, "unconfigured", None)

    def _log_read_failure(self, exc: Exception) -> None:
        sqlstate = getattr(exc, "sqlstate", None)
        safe_sqlstate = (
            sqlstate if isinstance(sqlstate, str) and sqlstate.isalnum() else "-"
        )
        # Sanitized single-line diagnostic only: never str(exc), paths, or key material.
        logger.error(
            "Connector secret store read failed "
            "provider=%s error_type=%s sqlstate=%s",
            self._provider,
            type(exc).__name__,
            safe_sqlstate,
        )

    def _log_write_failure(self, action: str, exc: Exception) -> None:
        sqlstate = getattr(exc, "sqlstate", None)
        if isinstance(sqlstate, str) and sqlstate.isalnum():
            logger.error(
                "Connector secret store PostgreSQL write failed "
                "provider=%s action=%s sqlstate=%s",
                self._provider,
                action,
                sqlstate,
            )
        else:
            logger.error(
                "Connector secret store PostgreSQL write failed "
                "provider=%s action=%s",
                self._provider,
                action,
            )
