"""Cross-platform file lock and no-``fcntl`` import contracts (#865)."""
from __future__ import annotations

import errno
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import portalocker
import pytest

from trustforge import file_locks

ROOT = Path(__file__).resolve().parents[1]

_CHILD_ENV = {
    **os.environ,
    "PYTHONPATH": str(ROOT / "src"),
    "PYTHONDONTWRITEBYTECODE": "1",
}
for _key in (
    "TRUSTFORGE_TOKEN_SSM_PREFIX",
    "AWS_LAMBDA_FUNCTION_NAME",
    "TRUSTFORGE_BEDROCK_RPS_BACKEND",
    "TRUSTFORGE_BUDGET_GUARD_BACKEND",
):
    _CHILD_ENV.pop(_key, None)


class _Win32LockViolation(OSError):
    winerror = 33


def _wrapped_oserror(errno_value: int) -> portalocker.LockException:
    try:
        raise OSError(errno_value, os.strerror(errno_value))
    except OSError as exc:
        try:
            raise portalocker.LockException("wrapped msvcrt error") from exc
        except portalocker.LockException as wrapped:
            return wrapped


def _run_child(script: str, *args: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    env = {**_CHILD_ENV, "TRUSTFORGE_HOME": str(tmp_path)}
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script), *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        cwd=str(ROOT),
    )


_NO_FCNTL_PRELUDE = """
        import importlib.abc
        import sys

        # On native Windows, portalocker binds msvcrt/Win32 instead of fcntl.
        # Initialize its POSIX backend first so hiding fcntl below simulates a
        # host where TrustForge modules must never import fcntl themselves.
        import portalocker
        import portalocker.constants
        import portalocker.portalocker

        sys.modules.pop("fcntl", None)

        class NoFcntlFinder(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname == "fcntl" or fullname.startswith("fcntl."):
                    raise ModuleNotFoundError("No module named 'fcntl'", name="fcntl")
                return None

        sys.meta_path.insert(0, NoFcntlFinder())

        try:
            import fcntl
        except ModuleNotFoundError:
            pass
        else:
            raise AssertionError("fcntl mask was not installed")
"""


def test_imports_succeed_without_fcntl(tmp_path):
    script = _NO_FCNTL_PRELUDE + """
        modules = (
            "trustforge.file_locks",
            "trustforge.web",
            "trustforge.scheduler_log",
            "trustforge.analysis_flow",
            "trustforge.ingestion.cache",
            "trustforge.idempotency_lease",
            "trustforge.authenticated_ledger",
            "trustforge.dual_asset_idempotency",
            "trustforge.evidence_transaction_store",
            "trustforge.signed_event_ledger",
            "trustforge.upgrade_adapters",
            "trustforge.agent.shadow_evidence_store",
            "trustforge.skill_changes",
            "trustforge.activation_lock",
            "trustforge.bedrock",
        )
        for name in modules:
            __import__(name)
        print("imported", len(modules))

        import tempfile
        from pathlib import Path
        from trustforge.bedrock import BedrockRpsLimiter

        with tempfile.TemporaryDirectory() as tmp:
            BedrockRpsLimiter(lock_path=Path(tmp) / "rps.lock").acquire()
        print("bedrock-limit-ok")
        """
    completed = _run_child(script, tmp_path=tmp_path)

    assert completed.returncode == 0, completed.stderr
    assert "imported 15" in completed.stdout
    assert "bedrock-limit-ok" in completed.stdout


@pytest.mark.parametrize(
    ("script_name", "flag", "expected"),
    [
        ("scripts/fetch_scheduler.py", "--list-sources", "coindesk"),
        ("scripts/run_analysis_flow.py", "--help", "--workers-per-stage"),
    ],
)
def test_scheduler_cli_entrypoints_succeed_without_fcntl(
    tmp_path, script_name, flag, expected
):
    script = _NO_FCNTL_PRELUDE + f"""
        import runpy

        sys.argv = [{script_name!r}, {flag!r}]
        try:
            runpy.run_path({script_name!r}, run_name="__main__")
        except SystemExit as exc:
            if exc.code not in (0, None):
                raise
        print("cli-ok")
        """
    completed = _run_child(script, tmp_path=tmp_path)

    assert completed.returncode == 0, completed.stderr
    assert expected in completed.stdout
    assert "cli-ok" in completed.stdout


def test_cross_process_exclusive_lock_contention_and_release(tmp_path):
    lock_path = tmp_path / "exclusive.lock"
    child_script = """
        import sys
        from trustforge import file_locks

        path = sys.argv[1]
        with open(path, "a+", encoding="utf-8") as handle:
            try:
                file_locks.lock(handle, exclusive=True, blocking=False)
            except BlockingIOError:
                print("contended", flush=True)
                sys.exit(0)
            print("acquired", flush=True)
            file_locks.unlock(handle)
            print("released", flush=True)
        """
    with open(lock_path, "a+", encoding="utf-8") as parent_handle:
        file_locks.lock(parent_handle, exclusive=True)
        try:
            blocked = _run_child(child_script, str(lock_path), tmp_path=tmp_path)
            assert blocked.returncode == 0, blocked.stderr
            assert blocked.stdout.strip() == "contended"
        finally:
            file_locks.unlock(parent_handle)

        # After release, another process can acquire the exclusive lock; while
        # that child holds it, the parent must observe non-blocking contention.
        holder_script = """
            import sys
            from trustforge import file_locks

            with open(sys.argv[1], "a+", encoding="utf-8") as handle:
                file_locks.lock(handle, exclusive=True, blocking=False)
                print("held", flush=True)
                sys.stdin.readline()
                file_locks.unlock(handle)
            print("done", flush=True)
            """
        env = {**_CHILD_ENV, "TRUSTFORGE_HOME": str(tmp_path)}
        holder = subprocess.Popen(
            [sys.executable, "-c", textwrap.dedent(holder_script), str(lock_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            cwd=str(ROOT),
        )
        try:
            assert holder.stdout is not None
            assert holder.stdout.readline().strip() == "held"
            with open(lock_path, "a+", encoding="utf-8") as contender:
                with pytest.raises(BlockingIOError):
                    file_locks.lock(contender, exclusive=True, blocking=False)
            assert holder.stdin is not None
            holder.stdin.write("release\n")
            holder.stdin.flush()
            stdout, stderr = holder.communicate(timeout=15)
            assert holder.returncode == 0, stderr
            assert "done" in stdout
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.wait(timeout=5)

        with open(lock_path, "a+", encoding="utf-8") as reacquired:
            file_locks.lock(reacquired, exclusive=True, blocking=False)
            file_locks.unlock(reacquired)


def test_cross_process_shared_locks_coexist_and_exclude_exclusive(tmp_path):
    lock_path = tmp_path / "shared.lock"
    shared_script = """
        import sys
        from trustforge import file_locks

        with open(sys.argv[1], "a+", encoding="utf-8") as handle:
            file_locks.lock(handle, exclusive=False, blocking=False)
            print("shared-held", flush=True)
            sys.stdin.readline()
            file_locks.unlock(handle)
        """
    env = {**_CHILD_ENV, "TRUSTFORGE_HOME": str(tmp_path)}

    def spawn_reader() -> subprocess.Popen[str]:
        return subprocess.Popen(
            [sys.executable, "-c", textwrap.dedent(shared_script), str(lock_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            cwd=str(ROOT),
        )

    first = spawn_reader()
    second = spawn_reader()
    try:
        assert first.stdout is not None and second.stdout is not None
        assert first.stdout.readline().strip() == "shared-held"
        # A second child process holds a shared lock concurrently.
        assert second.stdout.readline().strip() == "shared-held"

        # An exclusive writer cannot proceed while any shared lock is held.
        with open(lock_path, "a+", encoding="utf-8") as writer:
            with pytest.raises(BlockingIOError):
                file_locks.lock(writer, exclusive=True, blocking=False)

        for reader in (first, second):
            assert reader.stdin is not None
            reader.stdin.write("release\n")
            reader.stdin.flush()
        for reader in (first, second):
            _, stderr = reader.communicate(timeout=15)
            assert reader.returncode == 0, stderr
    finally:
        for reader in (first, second):
            if reader.poll() is None:
                reader.kill()
                reader.wait(timeout=5)

    # Once all shared readers release, an exclusive lock succeeds immediately.
    with open(lock_path, "a+", encoding="utf-8") as writer:
        file_locks.lock(writer, exclusive=True, blocking=False)
        file_locks.unlock(writer)


@pytest.mark.parametrize("exclusive", [True, False])
@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: portalocker.AlreadyLocked("locked"),
        lambda: PermissionError(errno.EACCES, "Permission denied"),
        lambda: OSError(errno.EAGAIN, "Resource temporarily unavailable"),
        lambda: _wrapped_oserror(errno.EAGAIN),
        lambda: _Win32LockViolation("Lock violation"),
    ],
)
def test_nonblocking_contention_maps_windows_and_posix_errors(
    monkeypatch, tmp_path, exclusive, error_factory
):
    def raise_contention(_file_obj, _flags):
        raise error_factory()

    monkeypatch.setattr(portalocker, "lock", raise_contention)
    with open(tmp_path / "contention.lock", "w", encoding="utf-8") as handle:
        with pytest.raises(BlockingIOError):
            file_locks.lock(handle, exclusive=exclusive, blocking=False)


def test_lock_exception_with_permission_cause_is_contention(monkeypatch, tmp_path):
    def raise_wrapped(_file_obj, _flags):
        try:
            raise PermissionError(errno.EACCES, "Permission denied")
        except PermissionError as exc:
            raise portalocker.LockException("wrapped") from exc

    monkeypatch.setattr(portalocker, "lock", raise_wrapped)
    with open(tmp_path / "wrapped.lock", "w", encoding="utf-8") as handle:
        with pytest.raises(BlockingIOError):
            file_locks.lock(handle, exclusive=True, blocking=False)


def test_non_contention_lock_errors_fail_closed(monkeypatch, tmp_path):
    def raise_bad_fd(_file_obj, _flags):
        try:
            raise OSError(errno.EBADF, "Bad file descriptor")
        except OSError as exc:
            raise portalocker.LockException("bad fd") from exc

    monkeypatch.setattr(portalocker, "lock", raise_bad_fd)
    with open(tmp_path / "bad-fd.lock", "w", encoding="utf-8") as handle:
        with pytest.raises(OSError) as exc_info:
            file_locks.lock(handle, exclusive=True, blocking=False)
        assert not isinstance(exc_info.value, BlockingIOError)
        assert exc_info.value.errno == errno.EBADF


def test_blocking_lock_retries_transient_contention(monkeypatch, tmp_path):
    calls = []
    sleeps = []
    real_lock = portalocker.lock

    def flaky_lock(file_obj, flags):
        calls.append(flags)
        if len(calls) == 1:
            raise portalocker.AlreadyLocked("msvcrt LK_LOCK retry budget exhausted")
        return real_lock(file_obj, flags)

    monkeypatch.setattr(portalocker, "lock", flaky_lock)
    monkeypatch.setattr(file_locks.time, "sleep", sleeps.append)
    with open(tmp_path / "blocking.lock", "w", encoding="utf-8") as handle:
        file_locks.lock(handle, exclusive=True, blocking=True)
        assert len(calls) == 2
        assert all(flags & portalocker.LockFlags.NON_BLOCKING for flags in calls)
        assert sleeps == [file_locks._BLOCKING_RETRY_SECONDS]
        file_locks.unlock(handle)


def test_locked_context_manager_releases_after_exception(tmp_path):
    lock_path = tmp_path / "context.lock"
    with open(lock_path, "a+", encoding="utf-8") as first, open(
        lock_path, "a+", encoding="utf-8"
    ) as second:
        with pytest.raises(RuntimeError, match="boom"):
            with file_locks.locked(first, exclusive=True):
                with pytest.raises(BlockingIOError):
                    file_locks.lock(second, exclusive=True, blocking=False)
                raise RuntimeError("boom")

        file_locks.lock(second, exclusive=True, blocking=False)
        file_locks.unlock(second)


def test_closed_file_raises_value_error(tmp_path):
    handle = open(tmp_path / "closed.lock", "w", encoding="utf-8")
    handle.close()
    with pytest.raises(ValueError):
        file_locks.lock(handle)
    with pytest.raises(ValueError):
        file_locks.unlock(handle)


def test_raw_oserror_and_unwrapped_lock_failure_propagate(monkeypatch, tmp_path):
    def raise_io_error(_file_obj, _flags):
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(portalocker, "lock", raise_io_error)
    with open(tmp_path / "io-error.lock", "w", encoding="utf-8") as handle:
        with pytest.raises(OSError) as exc_info:
            file_locks.lock(handle, blocking=False)
        assert exc_info.value.errno == errno.EIO

    def raise_nfs_eof(_file_obj, _flags):
        try:
            raise EOFError("NFS lock lost")
        except EOFError as exc:
            raise portalocker.LockException("NFS") from exc

    monkeypatch.setattr(portalocker, "lock", raise_nfs_eof)
    with open(tmp_path / "nfs-error.lock", "w", encoding="utf-8") as handle:
        with pytest.raises(OSError) as exc_info:
            file_locks.lock(handle, blocking=False)
        assert exc_info.value.errno == errno.EIO


def test_nested_lock_exception_is_contention(monkeypatch, tmp_path):
    def raise_nested(_file_obj, _flags):
        try:
            raise portalocker.AlreadyLocked("locked")
        except portalocker.AlreadyLocked as exc:
            try:
                raise portalocker.LockException("inner") from exc
            except portalocker.LockException as inner:
                raise portalocker.LockException("outer") from inner

    monkeypatch.setattr(portalocker, "lock", raise_nested)
    with open(tmp_path / "nested.lock", "w", encoding="utf-8") as handle:
        with pytest.raises(BlockingIOError):
            file_locks.lock(handle, blocking=False)


def test_unlock_errors_map_to_oserror(monkeypatch, tmp_path):
    def raise_lock_exception(_file_obj):
        raise portalocker.LockException("unlock failed")

    monkeypatch.setattr(portalocker, "unlock", raise_lock_exception)
    with open(tmp_path / "unlock.lock", "w", encoding="utf-8") as handle:
        with pytest.raises(OSError) as exc_info:
            file_locks.unlock(handle)
        assert exc_info.value.errno == errno.EIO

    def raise_oserror(_file_obj):
        raise OSError(errno.EBADF, "Bad file descriptor")

    monkeypatch.setattr(portalocker, "unlock", raise_oserror)
    with open(tmp_path / "unlock-oserror.lock", "w", encoding="utf-8") as handle:
        with pytest.raises(OSError) as exc_info:
            file_locks.unlock(handle)
        assert exc_info.value.errno == errno.EBADF


@pytest.mark.parametrize("blocking", [True, False])
@pytest.mark.parametrize("wrapped", [False, True])
def test_eperm_fails_closed_immediately_in_blocking_and_nonblocking(
    monkeypatch, tmp_path, blocking, wrapped
):
    calls = []
    sleeps = []

    def raise_eperm(_file_obj, _flags):
        calls.append(1)
        try:
            raise PermissionError(errno.EPERM, "Operation not permitted")
        except PermissionError as exc:
            if wrapped:
                raise portalocker.LockException("wrapped EPERM") from exc
            raise

    monkeypatch.setattr(portalocker, "lock", raise_eperm)
    monkeypatch.setattr(file_locks.time, "sleep", sleeps.append)
    with open(tmp_path / "eperm.lock", "w", encoding="utf-8") as handle:
        with pytest.raises(PermissionError) as exc_info:
            file_locks.lock(handle, blocking=blocking)
        assert exc_info.value.errno == errno.EPERM
    assert calls == [1]
    assert sleeps == []


@pytest.mark.parametrize("blocking", [True, False])
def test_uncause_lock_exception_fails_closed_without_retry(
    monkeypatch, tmp_path, blocking
):
    calls = []
    sleeps = []

    def raise_uncause(_file_obj, _flags):
        calls.append(1)
        raise portalocker.LockException("no root cause")

    monkeypatch.setattr(portalocker, "lock", raise_uncause)
    monkeypatch.setattr(file_locks.time, "sleep", sleeps.append)
    with open(tmp_path / "uncause.lock", "w", encoding="utf-8") as handle:
        with pytest.raises(OSError) as exc_info:
            file_locks.lock(handle, blocking=blocking)
        assert not isinstance(exc_info.value, BlockingIOError)
        assert exc_info.value.errno == errno.EIO
    assert calls == [1]
    assert sleeps == []


@pytest.mark.parametrize("blocking", [True, False])
def test_windows_blocking_always_uses_nonblocking_portalocker_flag(
    monkeypatch, tmp_path, blocking
):
    monkeypatch.setattr(file_locks, "_IS_WINDOWS", True)
    flags_seen = []
    sleeps = []

    def flaky_lock(_file_obj, flags):
        flags_seen.append(flags)
        if len(flags_seen) == 1:
            raise portalocker.AlreadyLocked("contended")

    monkeypatch.setattr(portalocker, "lock", flaky_lock)
    monkeypatch.setattr(file_locks.time, "sleep", sleeps.append)
    with open(tmp_path / "nt-flags.lock", "w", encoding="utf-8") as handle:
        if blocking:
            file_locks.lock(handle, exclusive=True, blocking=True)
            assert len(flags_seen) == 2
            assert sleeps == [file_locks._BLOCKING_RETRY_SECONDS]
        else:
            with pytest.raises(BlockingIOError):
                file_locks.lock(handle, exclusive=True, blocking=False)
            assert len(flags_seen) == 1
            assert sleeps == []
    assert all(flags & portalocker.LockFlags.NON_BLOCKING for flags in flags_seen)


@pytest.mark.parametrize("use_fd", [True, False])
@pytest.mark.parametrize("windows", [True, False])
def test_lock_and_unlock_rewind_offset_only_on_windows(
    monkeypatch, tmp_path, use_fd, windows
):
    monkeypatch.setattr(file_locks, "_IS_WINDOWS", windows)
    observed = []

    def record_offset(file_obj, *_args):
        fd = file_obj if isinstance(file_obj, int) else file_obj.fileno()
        observed.append(os.lseek(fd, 0, os.SEEK_CUR))

    monkeypatch.setattr(portalocker, "lock", record_offset)
    monkeypatch.setattr(portalocker, "unlock", record_offset)
    path = tmp_path / "offset.lock"
    path.write_bytes(b"x" * 128)
    with open(path, "r+b") as handle:
        handle.seek(40)
        target = handle.fileno() if use_fd else handle
        file_locks.lock(target, exclusive=True)
        handle.seek(90)
        file_locks.unlock(target)

    if windows:
        assert observed == [0, 0]
    else:
        # POSIX flock locks the whole open file description and must not move
        # the caller's file offset (e.g. O_APPEND / in-progress reads).
        assert observed == [40, 90]


def test_unlock_unwraps_oserror_cause(monkeypatch, tmp_path):
    def raise_wrapped_bad_fd(_file_obj):
        raise _wrapped_oserror(errno.EBADF)

    monkeypatch.setattr(portalocker, "unlock", raise_wrapped_bad_fd)
    with open(tmp_path / "unlock-cause.lock", "w", encoding="utf-8") as handle:
        with pytest.raises(OSError) as exc_info:
            file_locks.unlock(handle)
        assert exc_info.value.errno == errno.EBADF


def test_locked_preserves_body_exception_when_unlock_fails(monkeypatch, tmp_path):
    def fail_unlock(_file_obj):
        raise portalocker.LockException("unlock failed")

    monkeypatch.setattr(portalocker, "unlock", fail_unlock)
    with open(tmp_path / "preserve.lock", "w", encoding="utf-8") as handle:
        with pytest.raises(PermissionError, match="unsafe-ledger-state") as exc_info:
            with file_locks.locked(handle, exclusive=True):
                raise PermissionError("unsafe-ledger-state")
        assert any("unlock failed" in note for note in getattr(exc_info.value, "__notes__", []))

        with pytest.raises(OSError) as unlock_exc:
            with file_locks.locked(handle, exclusive=True):
                pass
        assert unlock_exc.value.errno == errno.EIO


def test_windows_manual_lock_rejects_reparse_points_and_toctou_swap(
    monkeypatch, tmp_path
):
    from trustforge import analysis_flow

    home = tmp_path / "profile"
    lock_dir = home / ".manual-locks"
    lock_dir.mkdir(parents=True)
    digest = "a" * 64

    fd = analysis_flow._open_windows_manual_lock(lock_dir, digest)
    os.close(fd)

    # Python 3.12+ os.path.isjunction detects directory junctions on ancestors.
    monkeypatch.setattr(
        os.path, "isjunction", lambda p: Path(p) == home, raising=False
    )
    with pytest.raises(PermissionError, match="reparse point"):
        analysis_flow._open_windows_manual_lock(lock_dir, digest)
    monkeypatch.undo()

    # Python 3.11 fallback: FILE_ATTRIBUTE_REPARSE_POINT in st_file_attributes.
    real_lstat = os.lstat

    class _ReparseStat:
        def __init__(self, wrapped):
            self._wrapped = wrapped
            self.st_mode = wrapped.st_mode
            self.st_file_attributes = file_locks._FILE_ATTRIBUTE_REPARSE_POINT

        def __getattr__(self, name):
            return getattr(self._wrapped, name)

    def fake_lstat(path, *args, **kwargs):
        info = real_lstat(path, *args, **kwargs)
        if Path(path) == lock_dir:
            return _ReparseStat(info)
        return info

    monkeypatch.setattr(analysis_flow.os, "lstat", fake_lstat)
    with pytest.raises(PermissionError, match="reparse point"):
        analysis_flow._open_windows_manual_lock(lock_dir, digest)
    monkeypatch.undo()

    # Post-open TOCTOU: the path now resolves to a different inode than the fd.
    opened_fds = []
    real_open = analysis_flow.os.open
    real_stat = analysis_flow.os.stat

    def tracking_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened_fds.append(fd)
        return fd

    def swapped_stat(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        if kwargs.get("follow_symlinks") is False:
            values = list(info)
            values[1] = info.st_ino + 1  # st_ino
            return os.stat_result(values)
        return info

    monkeypatch.setattr(analysis_flow.os, "open", tracking_open)
    monkeypatch.setattr(analysis_flow.os, "stat", swapped_stat)
    with pytest.raises(PermissionError, match="changed during open"):
        analysis_flow._open_windows_manual_lock(lock_dir, digest)
    assert len(opened_fds) == 1
    with pytest.raises(OSError) as closed_exc:
        os.fstat(opened_fds[0])
    assert closed_exc.value.errno == errno.EBADF


def test_is_reparse_point_lstat_permission_error_fails_closed(monkeypatch, tmp_path):
    def deny_lstat(_path, *args, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(file_locks.os, "lstat", deny_lstat)
    with pytest.raises(PermissionError, match="cannot inspect lock path attributes"):
        file_locks.is_reparse_point(tmp_path / "locked-down")


def test_bedrock_windows_lock_dir_uses_private_profile_and_rejects_reparse(
    monkeypatch, tmp_path
):
    from trustforge import bedrock

    home = tmp_path / "profile"
    home.mkdir()
    lock_dir = bedrock._windows_host_lock_dir(home)
    assert lock_dir == home / ".trustforge"
    assert lock_dir.parent == home

    lock_dir.mkdir()
    # Pre-open validation must accept a not-yet-created leaf lock file.
    assert not (lock_dir / "rps.lock").exists()
    bedrock._validate_windows_lock_path(lock_dir / "rps.lock")

    monkeypatch.setattr(
        os.path,
        "isjunction",
        lambda p: Path(p) == home / ".trustforge",
        raising=False,
    )
    with pytest.raises(RuntimeError, match="reparse point"):
        bedrock._windows_host_lock_dir(home)
    with pytest.raises(RuntimeError, match="reparse point"):
        bedrock._validate_windows_lock_path(lock_dir / "rps.lock")


def test_coordination_stores_do_not_unlock_unacquired_locks(monkeypatch, tmp_path):
    from contextlib import contextmanager

    from trustforge import evidence_transaction_store, upgrade_adapters

    unlocks = []

    def deny_lock(_file_obj, *, exclusive=True, blocking=True):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    def record_unlock(file_obj):
        unlocks.append(file_obj)

    monkeypatch.setattr(file_locks, "lock", deny_lock)
    monkeypatch.setattr(file_locks, "unlock", record_unlock)

    directory_fd = os.open(tmp_path, os.O_RDONLY)
    store = evidence_transaction_store.EvidenceTransactionStore(tmp_path)
    monkeypatch.setattr(store, "_open_directory", lambda: directory_fd)
    with pytest.raises(PermissionError):
        store.eligibility()
    assert unlocks == []

    @contextmanager
    def fake_pinned_directory(_path, *, create=False):
        pinned_fd = os.open(tmp_path, os.O_RDONLY)
        try:
            yield pinned_fd
        finally:
            os.close(pinned_fd)

    monkeypatch.setattr(upgrade_adapters, "pinned_directory", fake_pinned_directory)
    authority = upgrade_adapters.SandboxAttestationAuthority(tmp_path / "journal.jsonl")
    with pytest.raises(PermissionError):
        with authority._locked():
            pass
    assert unlocks == []


class _WindowsOsProxy:
    """Simulate ``os.name == 'nt'`` inside bedrock without mutating global os."""

    name = "nt"

    def __init__(self, *, swap_inode_on_nofollow_stat: bool = False):
        self._swap = swap_inode_on_nofollow_stat

    def __getattr__(self, name):
        if name == "stat" and self._swap:
            def swapped_stat(path, *args, **kwargs):
                info = os.stat(path, *args, **kwargs)
                if kwargs.get("follow_symlinks") is False:
                    values = list(info)
                    values[1] = info.st_ino + 1
                    return os.stat_result(values)
                return info

            return swapped_stat
        return getattr(os, name)


def test_bedrock_windows_first_acquire_creates_missing_lock_file(
    monkeypatch, tmp_path
):
    from trustforge import bedrock

    home = tmp_path / "fresh-profile"
    home.mkdir()
    monkeypatch.setattr(bedrock, "os", _WindowsOsProxy())
    monkeypatch.setattr(bedrock.Path, "home", classmethod(lambda cls: home))

    # 1. Fresh Windows profile: default lock file does not exist before acquire().
    default_limiter = bedrock.BedrockRpsLimiter()
    default_lock = home / ".trustforge" / "trustforge-bedrock-rps.lock"
    assert not default_lock.exists()
    default_limiter.acquire()
    assert float(default_lock.read_text(encoding="utf-8").strip()) > 0

    # 2. injected_clock=True with lock_path=None unlinks in __init__, then acquire()
    #    must still create the per-instance test lock file on first use.
    mono = [100.0]
    injected_limiter = bedrock.BedrockRpsLimiter(
        monotonic=lambda: mono[0],
        sleep=lambda seconds: mono.__setitem__(0, mono[0] + seconds),
    )
    injected_lock = home / ".trustforge" / f"trustforge-bedrock-rps-test-{id(injected_limiter)}.lock"
    assert not injected_lock.exists()
    injected_limiter.acquire()
    assert float(injected_lock.read_text(encoding="utf-8").strip()) == 100.0

    # 3. Post-open identity mismatch fails closed instead of truncating.
    monkeypatch.setattr(
        bedrock, "os", _WindowsOsProxy(swap_inode_on_nofollow_stat=True)
    )
    swapped_limiter = bedrock.BedrockRpsLimiter(
        lock_path=home / ".trustforge" / "swapped.lock"
    )
    with pytest.raises(RuntimeError, match="changed during open"):
        swapped_limiter.acquire()
