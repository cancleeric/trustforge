"""Write-only Whale Alert credential control backed by AWS SSM SecureString."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import stat
import threading
import time
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlencode

from .ingestion.safe_fetch import fetch_url

logger = logging.getLogger(__name__)

_PARAMETER_ENV = "TRUSTFORGE_WHALE_ALERT_SSM_PARAMETER"
_LOCAL_KEY_ENV = "WHALE_ALERT_API_KEY"
_LOCAL_KEY_FILE_ENV = "TRUSTFORGE_WHALE_ALERT_API_KEY_FILE"
_DEFAULT_PARAMETER = "/trustforge/production/whale-alert-api-key"
_PARAMETER_RE = re.compile(r"^/[A-Za-z0-9_.\-/]{1,255}$")
_EPOCH_SUFFIX = "-epoch"
# Shared revocation epoch (#1170): the admin and ingestion services are separate
# processes, so an in-process invalidate_cache() cannot evict the scheduler's
# copy. The sibling String parameter carries an explicit v1 state:
#   v1:revoked:<nonce>           — tombstone written BEFORE delete/overwrite;
#                                  readers never read the SSM secret in this state.
#   v1:active:<Version>:<nonce>  — published AFTER put_parameter returns Version;
#                                  readers reject any secret whose Version differs.
# Legacy installs without an epoch parameter (ParameterNotFound) are read
# through to SSM on every call (never warm-cached) until the first put/clear
# creates an epoch. _CACHE_TTL_SECONDS only bounds v1:active warm-cache bursts.
_CACHE_TTL_SECONDS = 15.0
_EPOCH_PREFIX = "v1"
_STATE_REVOKED = "revoked"
_STATE_ACTIVE = "active"
_USER_AGENT = "TrustForge/1.0 (WhaleAlert credential verification)"
_VERIFY_URL = "https://api.whale-alert.io/v1/transactions"

_lock = threading.Lock()
# Serializes put_api_key()/clear_api_key() within this process. Lock order is
# always _write_lock -> _lock; _lock never acquires _write_lock or calls AWS.
_write_lock = threading.Lock()
_cached_value: str | None = None
_cached_epoch: str | None = None
_cached_at = 0.0
_cache_generation = 0
_last_verified_at: str | None = None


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


def _parameter_name() -> str:
    name = os.getenv(_PARAMETER_ENV, _DEFAULT_PARAMETER).strip()
    if not _PARAMETER_RE.fullmatch(name) or ".." in name.split("/"):
        raise ValueError("invalid Whale Alert SSM parameter name")
    return name


def _epoch_parameter_name(parameter: str) -> str:
    """Derive the deterministic sibling epoch parameter within SSM's 255-char limit."""
    candidate = f"{parameter}{_EPOCH_SUFFIX}"
    if len(candidate) <= 255:
        return candidate
    digest = hashlib.sha256(parameter.encode("utf-8")).hexdigest()[:16]
    prefix = parameter.rsplit("/", 1)[0][: 255 - len("/epoch-") - len(digest)].rstrip("/")
    return f"{prefix}/epoch-{digest}"


def _ssm_client():
    import boto3
    from botocore.config import Config

    return boto3.client(
        "ssm",
        config=Config(
            connect_timeout=2,
            read_timeout=3,
            retries={"max_attempts": 2, "mode": "standard"},
        ),
    )


def _validate_secret(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("API key must be a string")
    clean = value.strip()
    if len(clean) < 16 or len(clean) > 512 or any(ch.isspace() for ch in clean):
        raise ValueError("API key format is invalid")
    return clean


def invalidate_cache() -> None:
    global _cached_value, _cached_epoch, _cached_at, _cache_generation
    with _lock:
        _cached_value = None
        _cached_epoch = None
        _cached_at = 0.0
        _cache_generation += 1


def _evict_cached(expected_generation: int | None = None) -> None:
    """Evict only a populated cache unchanged since expected_generation.

    Unlike public invalidate_cache() (which always bumps the generation to abort
    in-flight cold reads), a failing reader must not advance the generation when
    the cache is already empty or was replaced since its snapshot — otherwise it
    would abort a concurrent put_api_key() round-trip verification (R3-1).
    """
    global _cached_value, _cached_epoch, _cached_at, _cache_generation
    with _lock:
        if (
            expected_generation is not None
            and _cache_generation != expected_generation
        ):
            return
        if _cached_value is not None or _cached_epoch is not None:
            _cached_value = None
            _cached_epoch = None
            _cached_at = 0.0
            _cache_generation += 1


def _error_code(exc: Exception) -> str | None:
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return None
    error = response.get("Error")
    return error.get("Code") if isinstance(error, dict) else None


def _log_epoch_access_denied(epoch_parameter: str, code: str) -> None:
    """Single-line sanitized IAM diagnostic; never logs keys, URLs, or exc chains."""
    logger.error(
        "Whale Alert epoch IAM denied parameter=%s code=%s; "
        "run deploy/setup_whale_alert_ssm.sh to update IAM",
        epoch_parameter,
        code,
    )


def _response_parameter(response: object) -> dict | None:
    if not isinstance(response, dict):
        return None
    param = response.get("Parameter")
    return param if isinstance(param, dict) else None


def _read_shared_epoch(client, epoch_parameter: str) -> str | None:
    """Read the shared epoch without decryption; None means pre-epoch legacy install."""
    try:
        response = client.get_parameter(Name=epoch_parameter, WithDecryption=False)
    except Exception as exc:
        code = _error_code(exc)
        if code == "ParameterNotFound":
            return None
        if code in ("AccessDenied", "AccessDeniedException"):
            _log_epoch_access_denied(epoch_parameter, code)
        raise
    param = _response_parameter(response)
    if param is None:
        raise ValueError("invalid Whale Alert epoch response")
    value = param.get("Value")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("invalid Whale Alert epoch parameter")
    return value.strip()


def _parse_epoch(epoch: str | None) -> tuple[str, int | None] | None:
    """Parse v1 epoch into (state, secret_version); None means legacy no-epoch."""
    if epoch is None:
        return None
    parts = epoch.split(":")
    if parts[0] == _EPOCH_PREFIX and len(parts) in (3, 4) and parts[-1]:
        if len(parts) == 3 and parts[1] == _STATE_REVOKED:
            return _STATE_REVOKED, None
        if (
            len(parts) == 4
            and parts[1] == _STATE_ACTIVE
            and parts[2].isascii()
            and parts[2].isdigit()
        ):
            version = int(parts[2])
            if version > 0 and str(version) == parts[2]:
                return _STATE_ACTIVE, version
    raise ValueError("invalid Whale Alert epoch format")


def _write_shared_epoch(client, parameter: str, epoch: str) -> None:
    epoch_parameter = _epoch_parameter_name(parameter)
    try:
        client.put_parameter(
            Name=epoch_parameter,
            Value=epoch,
            Type="String",
            Overwrite=True,
        )
    except Exception as exc:
        code = _error_code(exc)
        if code in ("AccessDenied", "AccessDeniedException"):
            _log_epoch_access_denied(epoch_parameter, code)
        raise


def _write_revoked_epoch(client, parameter: str) -> None:
    _write_shared_epoch(
        client, parameter, f"{_EPOCH_PREFIX}:{_STATE_REVOKED}:{secrets.token_hex(16)}"
    )


def _fallback_local_or_env() -> tuple[str | None, str]:
    """本機檔案 / 環境變數 fallback（SSM 未啟用或參數尚未建立時使用）。

    抽自 `resolve_api_key`，讓「SSM ParameterNotFound = 遷移中」的回落與
    「SSM 未啟用」的回落共用同一份邏輯（保既有安裝升級後不靜默斷料）。
    """
    key_file = os.getenv(_LOCAL_KEY_FILE_ENV, "").strip()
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
            return _validate_secret(local_file_value), "file"
        except (OSError, ValueError):
            return None, "unavailable"
    local = os.getenv(_LOCAL_KEY_ENV, "").strip()
    return (local or None), ("environment" if local else "unconfigured")


def resolve_api_key(
    *,
    force_refresh: bool = False,
    allow_env_fallback_on_missing_ssm: bool = True,
) -> tuple[str | None, str]:
    """Resolve the secret without ever logging or returning it through Admin APIs."""
    global _cached_value, _cached_epoch, _cached_at
    parameter = os.getenv(_PARAMETER_ENV, "").strip()
    if not parameter:
        return _fallback_local_or_env()

    try:
        parameter = _parameter_name()
    except ValueError:
        invalidate_cache()
        return None, "unavailable"
    epoch_parameter = _epoch_parameter_name(parameter)

    now = time.monotonic()
    with _lock:
        generation = _cache_generation
        cached_value = _cached_value
        cached_epoch = _cached_epoch
        cache_hit = (
            not force_refresh
            and cached_value is not None
            and cached_epoch is not None
            and now - _cached_at < _CACHE_TTL_SECONDS
        )

    try:
        client = _ssm_client()
    except Exception:
        _evict_cached(generation)
        return None, "unavailable"

    if cache_hit:
        try:
            shared_epoch = _read_shared_epoch(client, epoch_parameter)
            parsed = _parse_epoch(shared_epoch)
        except Exception:
            _evict_cached(generation)
            return None, "unavailable"
        with _lock:
            still_current = (
                generation == _cache_generation
                and _cached_value == cached_value
                and _cached_epoch == cached_epoch
            )
        if not still_current:
            # A concurrent local writer/invalidation already advanced the cache
            # generation (and may be mid-verification); do NOT bump it again.
            return None, "unavailable"
        if (
            parsed is not None
            and parsed[0] == _STATE_ACTIVE
            and shared_epoch == cached_epoch
        ):
            return cached_value, "ssm"
        # Revoked, rotated, or legacy/unversioned epoch: evict immediately and
        # fail closed for this call rather than serving or re-reading a secret
        # that SSM propagation may still return from before the transition.
        _evict_cached(generation)
        return None, "unavailable"

    try:
        before_epoch = _read_shared_epoch(client, epoch_parameter)
        before_parsed = _parse_epoch(before_epoch)
    except Exception:
        _evict_cached(generation)
        return None, "unavailable"

    if before_parsed is not None and before_parsed[0] == _STATE_REVOKED:
        # Tombstone (#1170 Adv-F1/F2): once revoked, NEVER read the SSM secret
        # (which may still be visible during delete/overwrite propagation).
        _evict_cached(generation)
        if allow_env_fallback_on_missing_ssm:
            return _fallback_local_or_env()
        return None, "unavailable"

    try:
        response = client.get_parameter(
            Name=parameter,
            WithDecryption=True,
        )
    except Exception as exc:
        _evict_cached(generation)
        # ParameterNotFound = SSM 參數尚未建立（部署升級遷移中）→ 回落
        # env/file 保既有安裝不停料；其他錯誤（含 epoch 讀取的網路/權限/解密失敗）
        # = 真故障 → fail-closed unavailable，絕不退回舊快取。
        # allow_env_fallback_on_missing_ssm=False 時（put 驗證）即使是
        # ParameterNotFound 也 fail-closed unavailable——避免把 env 值誤判成
        # 啟用成功，也讓 clear 後的 status 如實反映 SSM 已不存在。
        if (
            _error_code(exc) == "ParameterNotFound"
            and allow_env_fallback_on_missing_ssm
        ):
            return _fallback_local_or_env()
        return None, "unavailable"
    param = _response_parameter(response)
    if param is None:
        _evict_cached(generation)
        return None, "unavailable"
    value = param.get("Value")
    if not isinstance(value, str) or not value.strip():
        _evict_cached(generation)
        return None, "unconfigured"
    clean = value.strip()

    if before_parsed is not None:
        # Active v1 epoch is bound to the exact SSM Version returned by
        # put_parameter(); an older Version means overwrite propagation lags.
        version = param.get("Version")
        if type(version) is not int or version != before_parsed[1]:
            _evict_cached(generation)
            return None, "unavailable"

    try:
        after_epoch = _read_shared_epoch(client, epoch_parameter)
        after_parsed = _parse_epoch(after_epoch)
    except Exception:
        _evict_cached(generation)
        return None, "unavailable"
    if after_epoch != before_epoch or after_parsed != before_parsed:
        # clear/put happened while reading the secret: never cache or return a
        # value read across a revocation boundary.
        _evict_cached(generation)
        return None, "unavailable"

    with _lock:
        if generation != _cache_generation:
            return None, "unavailable"
        if before_epoch is not None:
            _cached_value = clean
            _cached_epoch = before_epoch
            _cached_at = now
        else:
            # Legacy installs without an epoch parameter are never warm-cached,
            # so a concurrent clear/epoch creation cannot be masked by None==None.
            _cached_value = None
            _cached_epoch = None
            _cached_at = 0.0
    return clean, "ssm"


def status() -> SecretStatus:
    value, source = resolve_api_key()
    verified_at = _last_verified_at
    if value and source == "ssm":
        try:
            tags = _ssm_client().list_tags_for_resource(
                ResourceType="Parameter",
                ResourceId=_parameter_name(),
            ).get("TagList", [])
            verified_at = next(
                (
                    tag.get("Value")
                    for tag in tags
                    if tag.get("Key") == "TrustForgeLastVerifiedAt"
                ),
                verified_at,
            )
        except Exception:
            pass
    return SecretStatus(bool(value), source, verified_at)


def put_api_key(value: str) -> SecretStatus:
    global _last_verified_at
    clean = _validate_secret(value)
    with _write_lock:
        invalidate_cache()
        client = _ssm_client()
        parameter = _parameter_name()
        # 1) Publish a revoked tombstone first so concurrent readers fail closed
        #    instead of reading/caching the previous secret during overwrite.
        _write_revoked_epoch(client, parameter)
        put_response = client.put_parameter(
            Name=parameter,
            Value=clean,
            Type="SecureString",
            Overwrite=True,
            Tier="Standard",
        )
        version = (
            put_response.get("Version")
            if isinstance(put_response, dict)
            else None
        )
        if type(version) is not int or version <= 0:
            invalidate_cache()
            raise RuntimeError("Whale Alert API key activation verification failed")
        # 2) Publish the active epoch bound to the exact SSM Version written.
        _write_shared_epoch(
            client,
            parameter,
            f"{_EPOCH_PREFIX}:{_STATE_ACTIVE}:{version}:{secrets.token_hex(16)}",
        )
        client.remove_tags_from_resource(
            ResourceType="Parameter",
            ResourceId=parameter,
            TagKeys=["TrustForgeLastVerifiedAt"],
        )
        invalidate_cache()
        resolved, source = resolve_api_key(
            force_refresh=True, allow_env_fallback_on_missing_ssm=False
        )
        # 只有 SSM 真的回傳寫入值（source=="ssm" 且值一致）才算啟用成功；
        # 否則（值/Version drift、或回落到 env 把同值當成功）一律 RuntimeError。
        if source != "ssm" or resolved != clean:
            invalidate_cache()
            raise RuntimeError("Whale Alert API key activation verification failed")
        _last_verified_at = None
        return SecretStatus(True, source, _last_verified_at)


def clear_api_key() -> SecretStatus:
    global _last_verified_at
    with _write_lock:
        invalidate_cache()
        client = _ssm_client()
        parameter = _parameter_name()
        # Publish a revoked tombstone BEFORE deleting the secret: every process
        # (warm, cold, or force_refresh) stops reading SSM immediately even
        # while delete propagation still serves the old secret.
        _write_revoked_epoch(client, parameter)
        try:
            client.delete_parameter(Name=parameter)
        except Exception as exc:
            if _error_code(exc) != "ParameterNotFound":
                raise
        invalidate_cache()
        _last_verified_at = None
        # 不 reread SSM：epoch 已是 v1:revoked tombstone，直接由 env/file
        # fallback 決定 post-clear 真實狀態：only-SSM→(None,"unconfigured")=
        # 撤銷成功；env/file 並存→如實揭露仍在現役，操作員須另行移除才完整撤銷。
        value, source = _fallback_local_or_env()
        return SecretStatus(bool(value), source, _last_verified_at)


def verify_connection(
    *,
    fetcher: Callable[..., bytes] = fetch_url,
) -> SecretStatus:
    global _last_verified_at
    key, source = resolve_api_key(force_refresh=True)
    if not key:
        raise RuntimeError("Whale Alert API key is not configured")
    query = urlencode(
        {
            "api_key": key,
            "min_value": 500000,
            "start": int(time.time()) - 300,
        }
    )
    payload = fetcher(
        f"{_VERIFY_URL}?{query}",
        user_agent=_USER_AGENT,
        timeout=5,
        max_bytes=64 * 1024,
        max_redirects=0,
    )
    document = json.loads(payload)
    if not isinstance(document, dict) or document.get("result") != "success":
        raise RuntimeError("Whale Alert rejected the configured credential")
    _last_verified_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if source == "ssm":
        _ssm_client().add_tags_to_resource(
            ResourceType="Parameter",
            ResourceId=_parameter_name(),
            Tags=[{"Key": "TrustForgeLastVerifiedAt", "Value": _last_verified_at}],
        )
    return SecretStatus(True, source, _last_verified_at)
