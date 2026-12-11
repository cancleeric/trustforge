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
    first = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(shared_script), str(lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd=str(ROOT),
    )
    try:
        assert first.stdout is not None
        assert first.stdout.readline().strip() == "shared-held"

        # A second process can hold a shared lock concurrently.
        with open(lock_path, "a+", encoding="utf-8") as second:
            file_locks.lock(second, exclusive=False, blocking=False)
            try:
                # An exclusive writer cannot proceed while any shared lock is held.
                with open(lock_path, "a+", encoding="utf-8") as writer:
                    with pytest.raises(BlockingIOError):
                        file_locks.lock(writer, exclusive=True, blocking=False)
            finally:
                file_locks.unlock(second)

        assert first.stdin is not None
        first.stdin.write("release\n")
        first.stdin.flush()
        _, stderr = first.communicate(timeout=15)
        assert first.returncode == 0, stderr
    finally:
        if first.poll() is None:
            first.kill()
            first.wait(timeout=5)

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
        lambda: portalocker.LockException("msvcrt EAGAIN wrapped as LockException"),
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
            raise portalocker.LockException("inner")
        except portalocker.LockException as exc:
            raise portalocker.LockException("outer") from exc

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
