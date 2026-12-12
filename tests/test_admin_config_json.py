"""Local JSON config contract; synthetic data only, no DB/AWS/real credentials."""
from __future__ import annotations

import json
import multiprocessing
import os
import stat
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from trustforge import admin_config as ac


@pytest.fixture
def json_path(tmp_path):
    private = tmp_path.resolve() / "private"
    private.mkdir(mode=0o700)
    return private / "admin.json"


def _put(path, cap, version=0, **changes):
    return ac.put_config({"daily_cap_usd": cap, **changes}, version, "synthetic-admin",
                         store=ac.JsonAdminConfigStore(str(path)))


def test_isolated_cloud_store_reproduces_read_empty_then_write_failure():
    from botocore.exceptions import NoCredentialsError

    class NoCredentialTable:
        def get_item(self, **kwargs):
            raise NoCredentialsError()

        def put_item(self, **kwargs):
            raise NoCredentialsError()

    store = ac.AdminConfigStore()
    store._table = NoCredentialTable()
    assert ac.get_config(store).exists is False
    with pytest.raises(ac.AdminConfigWriteError):
        ac.put_config({"daily_cap_usd": 1}, 0, "synthetic", store=store)


def test_explicit_selection_only_and_no_fallback(json_path, monkeypatch):
    monkeypatch.setattr(ac, "_default_store_instance", None)
    monkeypatch.delenv("TRUSTFORGE_ADMIN_CONFIG_BACKEND", raising=False)
    monkeypatch.setenv("TRUSTFORGE_ADMIN_CONFIG_JSON_PATH", str(json_path))
    assert type(ac._default_store()) is ac.AdminConfigStore
    monkeypatch.setattr(ac, "_default_store_instance", None)
    monkeypatch.setenv("TRUSTFORGE_ADMIN_CONFIG_BACKEND", "json")
    assert isinstance(ac._default_store(), ac.JsonAdminConfigStore)
    monkeypatch.setattr(ac, "_default_store_instance", None)
    monkeypatch.delenv("TRUSTFORGE_ADMIN_CONFIG_JSON_PATH")
    with pytest.raises(ValueError, match="absolute"):
        ac._default_store()
    assert ac._default_store_instance is None


def test_roundtrip_restart_audit_masking_and_stale_cas(json_path):
    token = "synthetic-live-value-only-for-this-test-0987654321"
    result = _put(json_path, 1, live_token=token, disabled_sources=["coindesk"])
    assert result.config.version == 1 and result.audit_warning is None
    fresh = ac.JsonAdminConfigStore(str(json_path))
    assert ac.get_config(fresh).daily_cap_usd == 1
    assert ac.get_config(fresh).disabled_sources == frozenset({"coindesk"})
    assert ac.verify_live_token(token, ac.get_config(fresh).live_token_hash)
    audit = ac.list_audit(store=fresh)
    assert audit[0]["version_from"] == 0 and audit[0]["version_to"] == 1
    assert audit[0]["changes"][1]["field"] == "live_token"
    assert token not in json_path.read_text()
    assert "live_token_hash" not in json.dumps(audit)
    assert stat.S_IMODE(json_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(json_path.with_name("admin.json.lock").stat().st_mode) == 0o600
    before = json_path.read_bytes()
    for cap in (1, 2):  # stale same-value requests must also conflict.
        with pytest.raises(ac.VersionConflictError):
            _put(json_path, cap, 0)
    assert json_path.read_bytes() == before
    same = _put(json_path, 1, 1)
    assert same.config.version == 1 and len(ac.list_audit(store=fresh)) == 1
    assert _put(json_path, 2, 1).config.version == 2
    assert ac.get_config(ac.JsonAdminConfigStore(str(json_path))).daily_cap_usd == 2
    assert [r["version_to"] for r in ac.list_audit(store=fresh)] == [2, 1]


@pytest.mark.parametrize("raw", ["", "relative.json", "/one/../two/admin.json"])
def test_requires_normalized_absolute_path(raw):
    with pytest.raises(ValueError):
        ac.JsonAdminConfigStore(raw)


@pytest.mark.parametrize("kind", ["parent-mode", "file-mode", "file-symlink",
                                  "file-hardlink", "lock-symlink", "lock-hardlink",
                                  "parent-symlink", "fifo"])
def test_rejects_unsafe_storage_without_touching_existing_bytes(json_path, kind):
    _put(json_path, 1)
    before = json_path.read_bytes()
    store_path = json_path
    if kind == "parent-mode":
        json_path.parent.chmod(0o755)
    elif kind == "file-mode":
        json_path.chmod(0o644)
    elif kind in {"file-symlink", "file-hardlink"}:
        other = json_path.with_name("existing.json")
        json_path.rename(other)
        if kind == "file-symlink":
            json_path.symlink_to(other)
        else:
            os.link(other, json_path)
    elif kind in {"lock-symlink", "lock-hardlink"}:
        lock = json_path.with_name("admin.json.lock")
        lock.unlink()  # synthetic fixture only
        if kind == "lock-symlink":
            lock.symlink_to(json_path)
        else:
            os.link(json_path, lock)
    elif kind == "parent-symlink":
        alias = json_path.parent.with_name("alias")
        alias.symlink_to(json_path.parent, target_is_directory=True)
        store_path = alias / json_path.name
    else:
        json_path.rename(json_path.with_name("existing.json"))
        os.mkfifo(json_path, 0o600)
    store = ac.JsonAdminConfigStore(str(store_path))
    with pytest.raises(ac.AdminConfigReadError):
        ac.get_config(store)
    with pytest.raises(ac.AdminConfigReadError):
        ac.put_config({"daily_cap_usd": 2}, 1, "synthetic", store=store)
    actual = json_path.with_name("existing.json") if kind in {"file-symlink", "file-hardlink", "fifo"} else json_path
    assert actual.read_bytes() == before


@pytest.mark.parametrize("raw", [b"{", b"{}", b'{"format":1,"format":1,"config":null,"audit":[]}',
                                  b'{"format":1,"config":{"version":1},"audit":[]}',
                                  b'{"format":1,"config":null,"audit":[{}]}'])
def test_corrupt_file_fails_closed_and_preserves_evidence(json_path, raw):
    json_path.write_bytes(raw)
    json_path.chmod(0o600)
    store = ac.JsonAdminConfigStore(str(json_path))
    with pytest.raises(ac.AdminConfigReadError):
        ac.get_config(store)
    with pytest.raises(ac.AdminConfigReadError):
        ac.list_audit(store=store)
    with pytest.raises(ac.AdminConfigReadError):
        _put(json_path, 1)
    assert json_path.read_bytes() == raw


def test_failed_replace_keeps_config_and_audit_together(json_path, monkeypatch):
    _put(json_path, 1)
    before = json_path.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("synthetic replace failure")

    monkeypatch.setattr(ac.os, "replace", fail)
    with pytest.raises(ac.AdminConfigWriteError):
        _put(json_path, 2, 1)
    assert json_path.read_bytes() == before
    assert not list(json_path.parent.glob("*.new"))


def test_fsync_order_and_size_limit_preserve_history(json_path, monkeypatch):
    real_fsync, real_replace = ac.os.fsync, ac.os.replace
    events = []

    def fsync(fd):
        events.append("directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "data")
        real_fsync(fd)

    def replace(*args, **kwargs):
        events.append("replace")
        return real_replace(*args, **kwargs)

    monkeypatch.setattr(ac.os, "fsync", fsync)
    monkeypatch.setattr(ac.os, "replace", replace)
    _put(json_path, 1)
    assert events == ["data", "replace", "directory"]
    before = json_path.read_bytes()
    monkeypatch.setattr(ac.JsonAdminConfigStore, "MAX_BYTES", len(before))
    with pytest.raises(ac.AdminConfigWriteError):
        _put(json_path, 2, 1)
    assert json_path.read_bytes() == before


def test_foreign_owner_is_rejected(json_path, monkeypatch):
    _put(json_path, 1)
    monkeypatch.setattr(ac.os, "getuid", lambda: json_path.stat().st_uid + 1)
    with pytest.raises(ac.AdminConfigReadError):
        ac.get_config(ac.JsonAdminConfigStore(str(json_path)))


def _cas_worker(path, barrier, result):
    store = ac.JsonAdminConfigStore(path)
    original = store.read_config_item

    def read(*, consistent):
        item = original(consistent=consistent)
        barrier.wait(timeout=15)  # both readers see version 0 before either CAS.
        return item

    store.read_config_item = read
    try:
        ac.put_config({"daily_cap_usd": 1}, 0, "synthetic-worker", store=store)
        result.put("written")
    except ac.VersionConflictError:
        result.put("conflict")


def test_cross_process_cas_has_exactly_one_winner_and_one_audit(json_path):
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    result = context.Queue()
    workers = [context.Process(target=_cas_worker, args=(str(json_path), barrier, result)) for _ in range(2)]
    for worker in workers:
        worker.start()
    try:
        assert sorted(result.get(timeout=20) for _ in workers) == ["conflict", "written"]
        for worker in workers:
            worker.join(timeout=10)
            assert worker.exitcode == 0
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=5)
        result.close()
    assert ac.get_config(ac.JsonAdminConfigStore(str(json_path))).version == 1
    assert len(ac.list_audit(store=ac.JsonAdminConfigStore(str(json_path)))) == 1


def test_real_local_http_config_audit_stale_and_recreated_store(json_path, monkeypatch):
    from trustforge import web

    synthetic_token = "synthetic-http-admin-token-not-a-real-credential"
    monkeypatch.setattr(web, "ADMIN_TOKEN", synthetic_token)
    monkeypatch.setenv("TRUSTFORGE_ADMIN_CONFIG_BACKEND", "json")
    monkeypatch.setenv("TRUSTFORGE_ADMIN_CONFIG_JSON_PATH", str(json_path))
    monkeypatch.setattr(ac, "_default_store_instance", None)
    server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def request(path, body=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}{path}",
            data=json.dumps(body).encode() if body is not None else None,
            method="PUT" if body is not None else "GET",
            headers={"X-Admin-Token": synthetic_token, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as response:
            return response.code, json.load(response)

    try:
        assert request("/api/admin/config")[0] == 200
        status, body = request("/api/admin/config", {"daily_cap_usd": 1, "expected_version": 0})
        assert status == 200 and body["data"]["version"] == 1
        monkeypatch.setattr(ac, "_default_store_instance", None)  # runtime restart/store reconstruction.
        ac._reset_admin_config_cache_for_tests()
        status, body = request("/api/admin/config")
        assert status == 200 and body["data"]["daily_cap_usd"]["config"] == 1
        status, body = request("/api/admin/audit")
        assert status == 200 and len(body["data"]["records"]) == 1
        assert request("/api/admin/config", {"daily_cap_usd": 2, "expected_version": 0})[0] == 409
        assert synthetic_token not in json_path.read_text()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
