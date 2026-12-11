"""Cross-platform advisory file locks built on :mod:`portalocker`.

Provides blocking/non-blocking exclusive and shared locks with POSIX ``flock``
semantics without importing ``fcntl`` in TrustForge modules, so ``trustforge.web``
and the scheduler entry points can be imported and run on native Windows CPython.

Lock contention — including Windows ``msvcrt``/Win32 ``PermissionError``,
``OSError`` and ``portalocker.LockException`` variants — is normalized to
``BlockingIOError`` for non-blocking callers, matching existing POSIX
``fcntl.flock(..., LOCK_NB)`` retry/abort paths.  Unsupported lock modes and I/O
failures raise ``OSError`` (fail-closed), never a silent no-op shim.
"""
from __future__ import annotations

import errno
import time
from contextlib import contextmanager
from typing import IO, Iterator

import portalocker
from portalocker.exceptions import AlreadyLocked, LockException

FileArgument = int | IO

# Windows ``msvcrt.locking`` reports contention as EACCES (13) / EBUSY (16) /
# EDEADLK (36); POSIX ``flock`` uses EACCES / EAGAIN.  Win32 ``LockFileEx``
# reports ERROR_LOCK_VIOLATION (33) when another handle holds the byte range.
_CONTENTION_ERRNOS = frozenset(
    {
        errno.EACCES,
        errno.EAGAIN,
        errno.EBUSY,
        errno.EDEADLK,
    }
)
_CONTENTION_WINERRORS = frozenset({33})
_BLOCKING_RETRY_SECONDS = 0.05


def _is_contention(exc: BaseException) -> bool:
    if isinstance(exc, (AlreadyLocked, BlockingIOError, PermissionError)):
        return True
    if isinstance(exc, OSError):
        return (
            exc.errno in _CONTENTION_ERRNOS
            or getattr(exc, "winerror", None) in _CONTENTION_WINERRORS
        )
    if isinstance(exc, LockException):
        cause = exc.__cause__
        if cause is None or cause is exc:
            return True
        return _is_contention(cause)
    return getattr(exc, "winerror", None) in _CONTENTION_WINERRORS


def _flags(*, exclusive: bool, blocking: bool) -> portalocker.LockFlags:
    flags = (
        portalocker.LockFlags.EXCLUSIVE
        if exclusive
        else portalocker.LockFlags.SHARED
    )
    if not blocking:
        flags |= portalocker.LockFlags.NON_BLOCKING
    return flags


def lock(
    file_obj: FileArgument,
    *,
    exclusive: bool = True,
    blocking: bool = True,
) -> None:
    """Acquire an advisory lock on an open file object or file descriptor.

    With ``blocking=False``, raises ``BlockingIOError`` if the lock is held by
    another process/thread (matching non-blocking ``flock``).  With
    ``blocking=True``, waits until the lock is acquired, including when
    Windows ``msvcrt.LK_LOCK`` exhausts its internal ~10s retry budget.
    """
    flags = _flags(exclusive=exclusive, blocking=blocking)
    while True:
        try:
            portalocker.lock(file_obj, flags)
            return
        except (ValueError, TypeError):
            raise
        except Exception as exc:
            if not _is_contention(exc):
                if isinstance(exc, OSError):
                    raise
                if isinstance(exc.__cause__, OSError):
                    raise exc.__cause__
                raise OSError(errno.EIO, f"cannot acquire file lock: {exc}") from exc
            if not blocking:
                raise BlockingIOError(
                    errno.EAGAIN, "file lock is held by another process"
                ) from exc
            time.sleep(_BLOCKING_RETRY_SECONDS)


def unlock(file_obj: FileArgument) -> None:
    """Release a lock previously acquired with :func:`lock`."""
    try:
        portalocker.unlock(file_obj)
    except (ValueError, TypeError):
        raise
    except Exception as exc:
        if isinstance(exc, OSError):
            raise
        raise OSError(errno.EIO, f"cannot release file lock: {exc}") from exc


@contextmanager
def locked(
    file_obj: FileArgument,
    *,
    exclusive: bool = True,
    blocking: bool = True,
) -> Iterator[None]:
    """Hold a file lock for the duration of the ``with`` block."""
    lock(file_obj, exclusive=exclusive, blocking=blocking)
    try:
        yield
    finally:
        unlock(file_obj)
