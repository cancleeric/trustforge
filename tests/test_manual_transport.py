"""Real loopback HTTP tests with an explicitly injected non-production store."""
from __future__ import annotations

from copy import deepcopy
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import uuid

import pytest

from trustforge.manual_client import main as client_main, request_json, validate_base_url
from trustforge.manual_service import score_run
from trustforge.manual_web import MAX_BODY_BYTES, main as web_main, make_server


class InjectedStore:
    """Transport double only; these tests make no claim about PostgreSQL readiness."""
    def __init__(self):
        self.rows = {}
        self.available = True
        self.fail_commit = False

    def check_ready(self):
        if not self.available:
            raise RuntimeError("private DSN must never reach HTTP")
        return True

    def save_run(self, record):
        self.check_ready()
        if self.fail_commit:
            raise RuntimeError("private DSN and user evidence")
        saved = deepcopy(record)
        saved["persisted"] = True
        self.rows[saved["run_id"]] = saved
        return saved

    def get_run(self, run_id):
        self.check_ready()
        return self.rows.get(run_id)


@pytest.fixture
def runtime():
    store = InjectedStore()
    server = make_server(("127.0.0.1", 0), store, score_run, public_origin="https://manual.example")
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    worker.start()
    yield store, server, f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()
    worker.join(timeout=2)


def payload():
    return {"coin": "BTC", "query": "人工評分", "claims": [{
        "text": "BTC 測試證據", "document": {
            "kind": "news", "source": "human", "text": "人工提供的來源原文",
            "timestamp": "2026-01-01T00:00:00Z", "url": "https://example.com/source",
        }, "independent_sources": [],
    }]}


def raw_request(runtime, method, path, body=None, headers=None):
    _, server, _ = runtime
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
    connection.request(method, path, body=body, headers=headers or {})
    response = connection.getresponse()
    status, decoded = response.status, json.loads(response.read())
    connection.close()
    return status, decoded


def test_http_submit_readback_and_cli_share_one_api(runtime, tmp_path, capsys):
    store, _, base = runtime
    result = request_json(base, "/api/manual/runs", payload())
    assert result["persisted"] is True
    assert result["llm_used"] is False
    assert result["mode"] == "manual_rules"
    assert request_json(base, "/api/manual/runs/result", run_id=result["run_id"]) == result
    assert len(store.rows) == 1
    input_file = tmp_path / "manual.json"
    input_file.write_text(json.dumps(payload()))
    assert client_main(["--url", base, "submit", str(input_file)]) == 0
    assert json.loads(capsys.readouterr().out)["persisted"] is True
    assert client_main(["--url", base, "get", result["run_id"]]) == 0
    assert json.loads(capsys.readouterr().out) == result


def test_db_failure_has_no_fake_success_or_private_error(runtime):
    store, _, _ = runtime
    store.fail_commit = True
    status, body = raw_request(runtime, "POST", "/api/manual/runs", json.dumps(payload()), {"Content-Type": "application/json"})
    assert (status, body) == (503, {"error": "persistence_unavailable"})
    assert store.rows == {}
    store.available = False
    status, body = raw_request(runtime, "GET", "/health")
    assert status == 503 and body["status"] == "not_ready"
    assert "private" not in json.dumps(body)
    status, body = raw_request(runtime, "GET", "/api/capabilities")
    assert status == 200 and body["llm"] is False and body["background_work"] is False


def test_server_refuses_to_start_without_ready_repository():
    store = InjectedStore()
    store.available = False
    with pytest.raises(RuntimeError):
        make_server(("127.0.0.1", 0), store, score_run)


@pytest.mark.parametrize("origin", ["https://evil.example", "null", "http://manual.example"])
def test_cross_origin_post_rejected_before_store(runtime, origin):
    status, body = raw_request(runtime, "POST", "/api/manual/runs", json.dumps(payload()), {"Content-Type": "application/json", "Origin": origin})
    assert (status, body) == (403, {"error": "origin_not_allowed"})
    assert runtime[0].rows == {}


def test_same_origin_submit_and_unknown_legacy_routes(runtime):
    status, body = raw_request(runtime, "POST", "/api/manual/runs", json.dumps(payload()), {"Content-Type": "application/json", "Origin": "https://manual.example"})
    assert status == 201 and body["persisted"] is True
    for route in ["/", "/api/analyze", "/api/admin/config", "/api/manual/runs", "/api/capabilities?legacy=1"]:
        assert raw_request(runtime, "GET", route)[0] == 404


@pytest.mark.parametrize("body,headers,expected", [
    ("{}", {"Content-Type": "text/plain"}, 415),
    ("{" , {"Content-Type": "application/json"}, 400),
    ("NaN", {"Content-Type": "application/json"}, 400),
    ("[]", {"Content-Type": "application/json"}, 400),
    ("{}", {"Content-Type": "application/json", "Transfer-Encoding": "chunked"}, 400),
    ("x" * (MAX_BODY_BYTES + 1), {"Content-Type": "application/json"}, 413),
])
def test_bad_requests_never_persist(runtime, body, headers, expected):
    status, _ = raw_request(runtime, "POST", "/api/manual/runs", body, headers)
    assert status == expected and runtime[0].rows == {}


def test_opaque_read_validation_and_missing_result(runtime):
    path = "/api/manual/runs/result"
    run_id = str(uuid.uuid4())
    assert raw_request(runtime, "GET", path)[0] == 400
    assert raw_request(runtime, "GET", path, headers={"X-TrustForge-Run-Id": "not-a-uuid"})[0] == 400
    assert raw_request(runtime, "GET", path, headers={"X-TrustForge-Run-Id": run_id})[0] == 404
    assert raw_request(runtime, "GET", "/api/manual/runs/" + run_id)[0] == 404
    assert raw_request(runtime, "GET", path + "?run_id=" + run_id)[0] == 404


@pytest.mark.parametrize("origin", ["", "https://manual.example:invalid", "https://manual.example:443",
                                     "https://manual.example/", "https://manual.example?", "http://manual.example"])
def test_production_entry_rejects_missing_or_noncanonical_origin_before_connecting(monkeypatch, origin):
    monkeypatch.setenv("TRUSTFORGE_PUBLIC_ORIGIN", origin)
    def must_not_connect(*args, **kwargs):
        raise AssertionError("API must reject invalid Origin configuration before opening the repository")
    monkeypatch.setattr("trustforge.manual_web.make_server", must_not_connect)
    with pytest.raises(SystemExit, match="exact HTTPS origin"):
        web_main()


@pytest.mark.parametrize("url", ["http://example.com", "https://user:pass@example.com", "file:///tmp/file", "https://example.com/private", "https://example.com?token=x", "https://example.com#fragment"])
def test_client_refuses_unsafe_destination(url):
    with pytest.raises(ValueError):
        validate_base_url(url)


def test_transport_import_is_provider_and_legacy_free():
    script = "import sys; import trustforge.manual_web, trustforge.manual_client; assert not any(n.startswith(('trustforge.web','trustforge.pipeline','boto3','sqlite3','trustforge.analysis_flow')) for n in sys.modules)"
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    subprocess.run([sys.executable, "-c", script], check=True, env=env, timeout=20)
