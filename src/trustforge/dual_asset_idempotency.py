"""Cross-process / restart-safe idempotency stores for dual-asset comparison (#1406).

``JsonDualAssetIdempotencyStore`` is the default durable single-host authority:
- Canonical ``realpath`` lock file opened with ``O_CREAT|O_RDWR|O_NOFOLLOW`` (0600)
  inside a 0700 state directory.
- Fail-closed reads: only a missing file yields an empty store; corrupted JSON,
  symlinks, or I/O errors raise ``DualAssetIdempotencyUnavailable`` and are never
  overwritten.
- Atomic durable writes (temp file + file fsync + ``os.replace`` + directory fsync
  via :mod:`trustforge.safe_fs`).
- Fencing tokens, owner identity, lease TTL, heartbeat (``renew``), and a fresh
  ``attempt_id`` per execution attempt so ``run_scope_id``/``claim_id`` are never
  reused across runs.  Once ``mark_dispatched`` is recorded, ``abort`` cannot erase
  the record.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Literal, Protocol, runtime_checkable

from .safe_fs import SafePathError, read_regular_file, write_atomic


class DualAssetIdempotencyError(ValueError):
    """Base class for dual-asset idempotency failures."""


class DualAssetIdempotencyUnavailable(DualAssetIdempotencyError):
    """The durable idempotency authority is unreadable, corrupt, or unwritable."""


class DualAssetIdempotencyConflict(DualAssetIdempotencyError):
    """The same idempotency key was reused with a different request payload."""


class DualAssetInProgressError(DualAssetIdempotencyError):
    """The same idempotency intent is already executing; do not duplicate work."""


class DualAssetStaleFencingError(DualAssetIdempotencyError):
    """A stale owner attempted to mutate a record now owned by a newer attempt."""


@dataclass(frozen=True)
class DualAssetIdentity:
    scope_key: str
    parent_job_id: str
    child_job_ids: tuple[str, str]
    request_digest: str
    attempt_id: str
    fencing_token: int
    owner_id: str


@dataclass(frozen=True)
class IdempotencyDecision:
    kind: Literal["owner", "replay", "in_progress", "conflict"]
    identity: DualAssetIdentity
    result: Any | None = None


@runtime_checkable
class DualAssetIdempotencyStore(Protocol):
    """Durable idempotency authority for dual-asset comparison intents."""

    def acquire(
        self,
        *,
        scope: str,
        idempotency_key: str,
        request_digest: str,
        lease_seconds: float = 300.0,
        now: float | None = None,
    ) -> IdempotencyDecision:
        """Atomically acquire single ownership, or return replay/in-progress/conflict."""

    def mark_dispatched(
        self, *, identity: DualAssetIdentity, now: float | None = None
    ) -> None:
        """Record that paid child execution is starting (abort can no longer erase)."""

    def renew(
        self, *, identity: DualAssetIdentity, lease_seconds: float = 300.0, now: float | None = None
    ) -> None:
        """Heartbeat the owner lease while fenced work continues."""

    def complete(
        self, *, identity: DualAssetIdentity, result: Any, now: float | None = None
    ) -> None:
        """Durably persist the terminal result for exact replay."""

    def abort(self, *, identity: DualAssetIdentity) -> None:
        """Release an undispatched owner reservation after a pre-execution failure."""


def _scope_key(scope: str, idempotency_key: str) -> str:
    return hashlib.sha256(f"{scope}\0{idempotency_key}".encode()).hexdigest()


def _derive_identity(
    scope: str, idempotency_key: str, request_digest: str, *, owner_id: str, fencing_token: int
) -> DualAssetIdentity:
    seed = f"trustforge/dual-asset/v1\0{scope}\0{idempotency_key}"
    parent_digest = hashlib.sha256(seed.encode()).hexdigest()
    parent_job_id = f"daj_{parent_digest[:24]}"
    child_a = f"daj_{hashlib.sha256(f'{seed}\0a'.encode()).hexdigest()[:24]}"
    child_b = f"daj_{hashlib.sha256(f'{seed}\0b'.encode()).hexdigest()[:24]}"
    return DualAssetIdentity(
        scope_key=_scope_key(scope, idempotency_key),
        parent_job_id=parent_job_id,
        child_job_ids=(child_a, child_b),
        request_digest=request_digest,
        attempt_id=uuid.uuid4().hex,
        fencing_token=fencing_token,
        owner_id=owner_id,
    )


MIN_LEASE_SECONDS = 0.1


def _validate_lease(lease_seconds: float) -> float:
    if (
        isinstance(lease_seconds, bool)
        or not isinstance(lease_seconds, (int, float))
        or not math.isfinite(lease_seconds)
        or lease_seconds < MIN_LEASE_SECONDS
    ):
        raise ValueError(f"lease_seconds must be a finite number >= {MIN_LEASE_SECONDS}")
    return float(lease_seconds)


class InMemoryDualAssetIdempotencyStore:
    """Thread-safe single-process store (tests / explicitly single-process callers).

    Uses the same fencing, TTL, ``attempt_id``, and dispatch semantics as the JSON
    store, but does not survive process restarts or coordinate across processes.
    """

    def __init__(self, *, owner_id: str | None = None, clock: Callable[[], float] = time.time) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._owner_id = owner_id or f"mem-{uuid.uuid4().hex}"
        self._clock = clock

    def acquire(
        self, *, scope: str, idempotency_key: str, request_digest: str,
        lease_seconds: float = 300.0, now: float | None = None,
    ) -> IdempotencyDecision:
        ttl = _validate_lease(lease_seconds)
        now_ts = self._clock() if now is None else now
        key = _scope_key(scope, idempotency_key)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                identity = _derive_identity(scope, idempotency_key, request_digest, owner_id=self._owner_id, fencing_token=1)
                self._entries[key] = _new_entry(identity, now_ts, ttl)
                return IdempotencyDecision("owner", identity)
            identity = _identity_from_entry(key, entry)
            if identity.request_digest != request_digest:
                return IdempotencyDecision("conflict", identity)
            if entry["state"] == "completed" and entry.get("result") is not None:
                from .dual_asset_orchestration import DualAssetComparisonResult

                return IdempotencyDecision("replay", identity, DualAssetComparisonResult.from_dict(entry["result"]))
            if float(entry["lease_expires_at"]) > now_ts:
                return IdempotencyDecision("in_progress", identity)
            identity = _derive_identity(
                scope, idempotency_key, request_digest,
                owner_id=self._owner_id, fencing_token=identity.fencing_token + 1,
            )
            self._entries[key] = _new_entry(identity, now_ts, ttl)
            return IdempotencyDecision("owner", identity)

    def _mutate(self, identity: DualAssetIdentity, fn: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            entry = self._entries.get(identity.scope_key)
            if entry is None or not _matches_owner(entry, identity):
                raise DualAssetStaleFencingError("stale or non-owning dual-asset attempt")
            fn(entry)

    def mark_dispatched(self, *, identity: DualAssetIdentity, now: float | None = None) -> None:
        self._mutate(identity, lambda entry: entry.update(dispatched=True))

    def renew(
        self, *, identity: DualAssetIdentity, lease_seconds: float = 300.0, now: float | None = None
    ) -> None:
        ttl = _validate_lease(lease_seconds)
        now_ts = self._clock() if now is None else now
        self._mutate(identity, lambda entry: entry.update(lease_expires_at=now_ts + ttl, updated_at=now_ts))

    def complete(
        self, *, identity: DualAssetIdentity, result: Any, now: float | None = None
    ) -> None:
        now_ts = self._clock() if now is None else now
        payload = result.to_dict()

        def _finish(entry: dict[str, Any]) -> None:
            entry.update(state="completed", result=payload, updated_at=now_ts, lease_expires_at=None)

        self._mutate(identity, _finish)

    def abort(self, *, identity: DualAssetIdentity) -> None:
        with self._lock:
            entry = self._entries.get(identity.scope_key)
            if (
                entry is not None
                and _matches_owner(entry, identity)
                and not entry.get("dispatched", False)
                and entry["state"] == "in_progress"
            ):
                del self._entries[identity.scope_key]


def _new_entry(identity: DualAssetIdentity, now_ts: float, ttl: float) -> dict[str, Any]:
    return {
        "parent_job_id": identity.parent_job_id,
        "child_job_ids": list(identity.child_job_ids),
        "request_digest": identity.request_digest,
        "state": "in_progress",
        "owner_id": identity.owner_id,
        "fencing_token": identity.fencing_token,
        "attempt_id": identity.attempt_id,
        "dispatched": False,
        "started_at": now_ts,
        "updated_at": now_ts,
        "lease_expires_at": now_ts + ttl,
        "result": None,
    }


def _identity_from_entry(key: str, entry: dict[str, Any]) -> DualAssetIdentity:
    try:
        token = entry["fencing_token"]
        if type(token) is not int or token < 1:
            raise ValueError("invalid fencing token")
        return DualAssetIdentity(
            scope_key=key,
            parent_job_id=str(entry["parent_job_id"]),
            child_job_ids=tuple(str(v) for v in entry["child_job_ids"]),
            request_digest=str(entry["request_digest"]),
            attempt_id=str(entry["attempt_id"]),
            fencing_token=token,
            owner_id=str(entry["owner_id"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise DualAssetIdempotencyUnavailable("stored dual-asset identity is invalid") from exc


def _matches_owner(entry: dict[str, Any], identity: DualAssetIdentity) -> bool:
    return (
        entry.get("fencing_token") == identity.fencing_token
        and entry.get("attempt_id") == identity.attempt_id
        and entry.get("state") == "in_progress"
    )


class JsonDualAssetIdempotencyStore:
    """Durable single-host JSON idempotency authority safe across processes/restarts."""

    def __init__(
        self,
        path: str | Path,
        *,
        owner_id: str | None = None,
        clock: Callable[[], float] = time.time,
        max_bytes: int = 16 * 1024 * 1024,
    ) -> None:
        if type(max_bytes) is not int or max_bytes < 1024:
            raise ValueError("max_bytes must be an int >= 1024")
        self._max_bytes = max_bytes
        try:
            raw = Path(path)
            raw.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if raw.parent.is_symlink():
                raise DualAssetIdempotencyUnavailable("idempotency directory must not be a symlink")
            self._path = Path(os.path.realpath(raw))
            self._lock_path = self._path.with_name(self._path.name + ".lock")
        except OSError as exc:
            raise DualAssetIdempotencyUnavailable("cannot initialize idempotency store path") from exc
        self._owner_id = owner_id or f"pid-{os.getpid()}-{uuid.uuid4().hex[:12]}"
        self._clock = clock

    @contextmanager
    def _locked(self) -> Iterator[None]:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(
                self._lock_path,
                os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
        except OSError as exc:
            raise DualAssetIdempotencyUnavailable("cannot open idempotency lock") from exc
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _load(self) -> dict[str, Any]:
        try:
            raw, _ = read_regular_file(self._path, maximum_bytes=self._max_bytes)
        except FileNotFoundError:
            return {"version": 1, "entries": {}}
        except (OSError, SafePathError) as exc:
            raise DualAssetIdempotencyUnavailable("cannot read idempotency store safely") from exc
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DualAssetIdempotencyUnavailable("idempotency store is corrupted") from exc
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("entries"), dict):
            raise DualAssetIdempotencyUnavailable("idempotency store schema is invalid")
        return data

    def _write(self, data: dict[str, Any]) -> None:
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > self._max_bytes:
            raise DualAssetIdempotencyUnavailable("idempotency store exceeds maximum byte size")
        try:
            write_atomic(self._path, encoded, immutable=False)
        except (OSError, SafePathError) as exc:
            raise DualAssetIdempotencyUnavailable("cannot durably write idempotency store") from exc

    def acquire(
        self, *, scope: str, idempotency_key: str, request_digest: str,
        lease_seconds: float = 300.0, now: float | None = None,
    ) -> IdempotencyDecision:
        ttl = _validate_lease(lease_seconds)
        now_ts = self._clock() if now is None else now
        key = _scope_key(scope, idempotency_key)
        with self._locked():
            data = self._load()
            entries = data["entries"]
            entry = entries.get(key)
            if entry is None:
                identity = _derive_identity(scope, idempotency_key, request_digest, owner_id=self._owner_id, fencing_token=1)
                entries[key] = _new_entry(identity, now_ts, ttl)
                self._write(data)
                return IdempotencyDecision("owner", identity)
            if not isinstance(entry, dict):
                raise DualAssetIdempotencyUnavailable("stored dual-asset entry is invalid")
            identity = _identity_from_entry(key, entry)
            if identity.request_digest != request_digest:
                return IdempotencyDecision("conflict", identity)
            if entry.get("state") == "completed" and entry.get("result") is not None:
                from .dual_asset_orchestration import DualAssetComparisonResult

                try:
                    result = DualAssetComparisonResult.from_dict(entry["result"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise DualAssetIdempotencyUnavailable("stored replay result failed validation") from exc
                return IdempotencyDecision("replay", identity, result)
            expires_at = entry.get("lease_expires_at")
            if entry.get("state") != "in_progress" or not isinstance(expires_at, (int, float)):
                raise DualAssetIdempotencyUnavailable("stored dual-asset state is invalid")
            if expires_at > now_ts:
                return IdempotencyDecision("in_progress", identity)
            identity = _derive_identity(
                scope, idempotency_key, request_digest,
                owner_id=self._owner_id, fencing_token=identity.fencing_token + 1,
            )
            entries[key] = _new_entry(identity, now_ts, ttl)
            self._write(data)
            return IdempotencyDecision("owner", identity)

    def _mutate(self, identity: DualAssetIdentity, fn: Callable[[dict[str, Any]], None]) -> None:
        with self._locked():
            data = self._load()
            entry = data["entries"].get(identity.scope_key)
            if not isinstance(entry, dict) or not _matches_owner(entry, identity):
                raise DualAssetStaleFencingError("stale or non-owning dual-asset attempt")
            fn(entry)
            self._write(data)

    def mark_dispatched(self, *, identity: DualAssetIdentity, now: float | None = None) -> None:
        self._mutate(identity, lambda entry: entry.update(dispatched=True))

    def renew(
        self, *, identity: DualAssetIdentity, lease_seconds: float = 300.0, now: float | None = None
    ) -> None:
        ttl = _validate_lease(lease_seconds)
        now_ts = self._clock() if now is None else now
        self._mutate(identity, lambda entry: entry.update(lease_expires_at=now_ts + ttl, updated_at=now_ts))

    def complete(
        self, *, identity: DualAssetIdentity, result: Any, now: float | None = None
    ) -> None:
        now_ts = self._clock() if now is None else now
        payload = result.to_dict()

        def _finish(entry: dict[str, Any]) -> None:
            entry.update(state="completed", result=payload, updated_at=now_ts, lease_expires_at=None)

        self._mutate(identity, _finish)

    def abort(self, *, identity: DualAssetIdentity) -> None:
        with self._locked():
            data = self._load()
            entry = data["entries"].get(identity.scope_key)
            if (
                isinstance(entry, dict)
                and _matches_owner(entry, identity)
                and not entry.get("dispatched", False)
            ):
                del data["entries"][identity.scope_key]
                self._write(data)
