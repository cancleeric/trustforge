"""Cross-platform advisory file locks built on :mod:`portalocker`.

Provides blocking/non-blocking exclusive and shared locks with POSIX ``flock``
semantics without importing ``fcntl`` in TrustForge modules, so ``trustforge.web``
and the scheduler entry points can be imported and run on native Windows CPython.

Lock contention — Windows ``msvcrt``/Win32 ``AlreadyLocked``, ``EACCES`` /
``EAGAIN`` / ``EBUSY`` / ``EDEADLK`` ``OSError`` (including ``PermissionError``
with one of those errnos), or ``portalocker.LockException`` chained from one of
those causes — is normalized to ``BlockingIOError`` for non-blocking callers,
matching existing POSIX ``fcntl.flock(..., LOCK_NB)`` retry/abort paths.
Permission/IO errors such as ``EPERM`` or a ``LockException`` without a
``__cause__`` fail closed immediately, never an infinite retry or a silent shim.
"""
from __future__ import annotations

import errno
import os
import stat
import time
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Iterator

import portalocker
from portalocker.exceptions import AlreadyLocked, LockException

FileArgument = int | IO

_IS_WINDOWS = os.name == "nt"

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
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _is_contention(exc: BaseException) -> bool:
    if isinstance(exc, (AlreadyLocked, BlockingIOError)):
        return True
    if isinstance(exc, OSError):
        return (
            exc.errno in _CONTENTION_ERRNOS
            or getattr(exc, "winerror", None) in _CONTENTION_WINERRORS
        )
    if isinstance(exc, LockException):
        cause = exc.__cause__
        if cause is None or cause is exc:
            return False
        return _is_contention(cause)
    return getattr(exc, "winerror", None) in _CONTENTION_WINERRORS


def is_reparse_point(path: Path) -> bool:
    """Return whether *path* is a symlink, Windows junction, or reparse point.

    Uses ``os.path.isjunction`` on Python 3.12+ and falls back to
    ``st_file_attributes & FILE_ATTRIBUTE_REPARSE_POINT`` on Python 3.11.
    """
    is_junction = getattr(os.path, "isjunction", None)
    if is_junction is not None and is_junction(path):
        return True
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise PermissionError(f"cannot inspect lock path attributes: {path}") from exc
    return bool(
        getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    ) or stat.S_ISLNK(info.st_mode)


def has_reparse_ancestor(path: Path) -> bool:
    """Return whether *path* or any ancestor is a symlink/junction/reparse point."""
    current = path
    while True:
        if is_reparse_point(current):
            return True
        parent = current.parent
        if parent == current:
            return False
        current = parent


def _rewind_for_windows_lock(file_obj: FileArgument) -> None:
    """Rewind to offset 0 on Windows so msvcrt locks/unlocks the same range.

    ``msvcrt.locking`` operates on 64 KiB from the current file position rather
    than the whole open file description; POSIX ``flock`` is left untouched.
    """
    if not _IS_WINDOWS:
        return
    if isinstance(file_obj, int):
        os.lseek(file_obj, 0, os.SEEK_SET)
    else:
        file_obj.seek(0)


def lock(
    file_obj: FileArgument,
    *,
    exclusive: bool = True,
    blocking: bool = True,
) -> None:
    """Acquire an advisory lock on an open file object or file descriptor.

    The underlying ``portalocker`` call is always non-blocking so Windows
    ``msvcrt.LK_LOCK`` cannot hold the GIL for its internal ~10s CRT retry loop.
    With ``blocking=True``, contention retries in Python with ``time.sleep``
    (releasing the GIL and remaining interruptible).  With ``blocking=False``,
    raises ``BlockingIOError`` on contention, matching non-blocking ``flock``.
    """
    flags = (
        portalocker.LockFlags.EXCLUSIVE
        if exclusive
        else portalocker.LockFlags.SHARED
    ) | portalocker.LockFlags.NON_BLOCKING
    while True:
        _rewind_for_windows_lock(file_obj)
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
    _rewind_for_windows_lock(file_obj)
    try:
        portalocker.unlock(file_obj)
    except (ValueError, TypeError):
        raise
    except Exception as exc:
        if isinstance(exc, OSError):
            raise
        if isinstance(exc.__cause__, OSError):
            raise exc.__cause__
        raise OSError(errno.EIO, f"cannot release file lock: {exc}") from exc


@contextmanager
def locked(
    file_obj: FileArgument,
    *,
    exclusive: bool = True,
    blocking: bool = True,
) -> Iterator[None]:
    """Hold a file lock for the duration of the ``with`` block.

    If the body raises, an ``unlock`` failure is attached as a note rather than
    replacing the original exception; otherwise ``unlock`` errors propagate.
    """
    lock(file_obj, exclusive=exclusive, blocking=blocking)
    try:
        yield
    except BaseException as body_exc:
        try:
            unlock(file_obj)
        except Exception as unlock_exc:
            body_exc.add_note(f"additionally failed to release file lock: {unlock_exc!r}")
        raise
    else:
        unlock(file_obj)
