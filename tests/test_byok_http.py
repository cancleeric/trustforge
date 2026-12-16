import io
import json
import threading
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen

import pytest

from trustforge import byok, byok_http

KEY = "synthetic-canary-credential-1234567890"
ORIGIN = "http://127.0.0.1:4174"


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    monkeypatch.setenv("TRUSTFORGE_BYOK_ENABLED", "1")
    monkeypatch.setenv("TRUSTFORGE_BYOK_ALLOWED_ORIGINS", ORIGIN)
    monkeypatch.setattr(byok, "execute", lambda *a, **kw: {"models": [{"id": "mock-model", "label": "mock-model"}]})


def handler(path="/api/byok/models", raw=b'{"provider":"deepseek"}', headers=None, command="POST"):
    message = Message()
    for name, value in (headers if headers is not None else [("Origin", ORIGIN), ("Content-Type", "application/json"), ("Content-Length", str(len(raw))), (byok_http.KEY_HEADER, KEY)]):
        message[name] = value
    return type("Handler", (), {"path": path, "headers": message, "rfile": io.BytesIO(raw), "command": command,
                               "client_address": ("127.0.0.1", 1234),
                               "connection": type("Connection", (), {"shutdown": lambda *a: None})()})()


@pytest.mark.parametrize("header,value", [("Origin", None), ("Origin", "null"), ("Origin", "http://evil.test"), ("Content-Type", "text/plain"), ("Content-Length", "65537"), ("Content-Length", "-1"), ("Content-Length", "true"), ("Content-Length", "0"), (byok_http.KEY_HEADER, ""), (byok_http.KEY_HEADER, "a b"), (byok_http.KEY_HEADER, "a\r\nb"), (byok_http.KEY_HEADER, "a\x00b"), (byok_http.KEY_HEADER, "a" * 4097)])
def test_boundary_invalid_input_zero_dispatch(monkeypatch, header, value):
    h = handler()
    del h.headers[header]
    if value is not None: h.headers[header] = value
    monkeypatch.setattr(byok, "execute", lambda *a, **kw: pytest.fail("egress"))
    status, body = byok_http.handle(h)
    assert status == 400 and KEY not in body


@pytest.mark.parametrize("header", ["Origin", "Content-Length", "Content-Type", byok_http.KEY_HEADER])
def test_duplicate_headers_rejected(header):
    h = handler(); h.headers[header] = h.headers[header]
    assert byok_http.handle(h)[0] == 400


@pytest.mark.parametrize("path,command", [("/api/byok/models?key=x", "POST"), ("/api/byok/providers?", "GET"), ("/api/byok/narrative/", "POST"), ("/api/byok/providers", "POST"), ("/api/byok/test", "GET")])
def test_exact_routes(path, command):
    assert byok_http.handle(handler(path=path, command=command))[0] == 400


def test_disabled_does_not_read_body_or_construct_client(monkeypatch):
    monkeypatch.delenv("TRUSTFORGE_BYOK_ENABLED")
    h = handler(); h.rfile = None
    assert byok_http.handle(h)[0] == 503


def test_busy_rejected_and_slots_released():
    assert byok.SLOTS.acquire(False) and byok.SLOTS.acquire(False)
    try:
        assert byok_http.handle(handler())[0] == 429
    finally:
        byok.SLOTS.release(); byok.SLOTS.release()
    assert byok_http.handle(handler())[0] == 200


def test_exception_is_sanitized(monkeypatch, capsys):
    def fail(*a, **kw): raise RuntimeError(KEY)
    monkeypatch.setattr(byok, "execute", fail)
    status, body = byok_http.handle(handler())
    assert status == 502 and KEY not in body
    assert KEY not in str(capsys.readouterr())


@pytest.mark.parametrize("peer,origin,flags,xfp,allowed", [
    ("127.0.0.1", ORIGIN, (), [], True),
    ("203.0.113.9", ORIGIN, (), ["https"], False),
    ("203.0.113.9", "https://app.example", (), ["https"], False),
    ("203.0.113.9", "https://app.example", ("TRUSTFORGE_TRUST_PROXY",), ["https"], False),
    ("203.0.113.9", "https://app.example", ("TRUSTFORGE_CLOUD_RUN_MANAGED_INGRESS",), ["https"], False),
    ("203.0.113.9", "https://app.example", ("TRUSTFORGE_TRUST_PROXY", "TRUSTFORGE_CLOUD_RUN_MANAGED_INGRESS"), ["https"], True),
    ("203.0.113.9", "https://app.example", ("TRUSTFORGE_TRUST_PROXY", "TRUSTFORGE_CLOUD_RUN_MANAGED_INGRESS"), ["https", "https"], False),
    ("203.0.113.9", "https://app.example", ("TRUSTFORGE_TRUST_PROXY", "TRUSTFORGE_CLOUD_RUN_MANAGED_INGRESS"), ["http,https"], False),
    ("203.0.113.9", "https://app.example", ("TRUSTFORGE_TRUST_PROXY", "TRUSTFORGE_CLOUD_RUN_MANAGED_INGRESS"), ["https,http"], False),
    ("203.0.113.9", "https://app.example", ("TRUSTFORGE_TRUST_PROXY", "TRUSTFORGE_CLOUD_RUN_MANAGED_INGRESS"), [], False),
])
def test_https_and_loopback_transport_gate(monkeypatch, peer, origin, flags, xfp, allowed):
    for name in ("TRUSTFORGE_TRUST_PROXY", "TRUSTFORGE_CLOUD_RUN_MANAGED_INGRESS"):
        monkeypatch.delenv(name, raising=False)
    for name in flags: monkeypatch.setenv(name, "1")
    monkeypatch.setenv("TRUSTFORGE_BYOK_ALLOWED_ORIGINS", origin)
    h = handler(); h.client_address = (peer, 1234)
    h.headers.replace_header("Origin", origin)
    for value in xfp: h.headers["X-Forwarded-Proto"] = value
    calls = []
    monkeypatch.setattr(byok, "execute", lambda *a, **kw: calls.append(True) or {})
    assert (byok_http.handle(h)[0] == 200) == allowed
    assert len(calls) == int(allowed)


def test_http_total_deadline_bounds_wait_and_keeps_busy_worker_permit(monkeypatch):
    import time
    entered, release, exited = threading.Event(), threading.Event(), threading.Event()
    def delayed(*args, **kwargs):
        entered.set()
        try:
            assert kwargs["deadline"] <= time.monotonic() + .05
            release.wait(1)
            return {}
        finally:
            exited.set()
    monkeypatch.setattr(byok, "TOTAL_SECONDS", .03)
    monkeypatch.setattr(byok, "execute", delayed)
    try:
        start = time.monotonic()
        assert byok_http.handle(handler())[0] == 502
        assert entered.is_set() and time.monotonic()-start < .3
        # A misbehaving injected transport must not create unbounded background requests.
        # Real DNS is separately isolated in a keyless resolver stage.
        assert byok.SLOTS.acquire(False)
        try:
            assert not byok.SLOTS.acquire(False)
        finally:
            byok.SLOTS.release()
    finally:
        release.set(); assert exited.wait(1)


def test_http_request_roundtrip_synthetic_only():
    class LocalHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            code, body = byok_http.handle(self)
            self.send_response(code); self.end_headers(); self.wfile.write(body.encode())
        def log_message(self, *args): pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), LocalHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True); worker.start()
    try:
        req = Request(f"http://127.0.0.1:{server.server_port}/api/byok/models", data=b'{"provider":"deepseek"}',
                      headers={"Origin": ORIGIN, "Content-Type": "application/json", byok_http.KEY_HEADER: KEY})
        with urlopen(req, timeout=2) as response:
            assert json.load(response)["data"]["models"][0]["id"] == "mock-model"
    finally:
        server.shutdown(); server.server_close(); worker.join(timeout=2)


def test_actual_web_dispatch_and_no_store_do_not_enter_formal_handlers(monkeypatch):
    from trustforge import web
    from types import MethodType
    monkeypatch.setattr(web, "_handle_api_formal_analysis_question", lambda *a: pytest.fail("formal path entered"))
    for path, command, raw in [("/api/byok/providers", "GET", b""),
                               ("/api/byok/models", "POST", b'{"provider":"deepseek"}')]:
        source = handler(path=path, command=command, raw=raw)
        if command == "GET": del source.headers[byok_http.KEY_HEADER]
        target = web.Handler.__new__(web.Handler)
        target.path, target.command, target.headers = path, command, source.headers
        target.rfile, target.connection, target.client_address = source.rfile, source.connection, source.client_address
        target.wfile = io.BytesIO()
        headers = {}
        target.send_response = lambda status: headers.update(status=status)
        target.send_header = lambda name, value: headers.update({name: value})
        target.end_headers = lambda: None
        target._send = MethodType(web.Handler._send, target)
        getattr(target, "do_" + command)()
        assert headers["status"] == 200 and headers["Cache-Control"] == "no-store"
        assert "Access-Control-Allow-Origin" not in headers
        assert KEY not in target.wfile.getvalue().decode()


@pytest.mark.parametrize("key", ["", "synthetic"])
def test_providers_refuses_any_credential_header(key):
    h = handler(path="/api/byok/providers", command="GET")
    h.headers.replace_header(byok_http.KEY_HEADER, key)
    assert byok_http.handle(h)[0] == 400


def installer_fixture(tmp_path):
    path = tmp_path / "installer-key.json"
    path.write_text(json.dumps({"key": KEY}), encoding="utf-8")
    path.chmod(0o600)
    return path


def test_installer_key_is_used_when_browser_supplies_no_key(monkeypatch, tmp_path):
    monkeypatch.setenv("TRUSTFORGE_ENV", "development")
    monkeypatch.setenv(byok.INSTALLER_PROVIDER_ENV, "deepseek")
    monkeypatch.setenv(byok.INSTALLER_KEY_FILE_ENV, str(installer_fixture(tmp_path)))
    seen = []
    monkeypatch.setattr(
        byok,
        "execute",
        lambda action, payload, key, **kwargs: seen.append(key) or {
            "models": [{"id": "mock-model", "label": "mock-model"}]
        },
    )
    h = handler()
    del h.headers[byok_http.KEY_HEADER]
    status, body = byok_http.handle(h)
    assert status == 200
    assert seen == [KEY]
    assert KEY not in body


def test_browser_key_wins_over_installer_key(monkeypatch, tmp_path):
    monkeypatch.setenv("TRUSTFORGE_ENV", "development")
    monkeypatch.setenv(byok.INSTALLER_PROVIDER_ENV, "deepseek")
    monkeypatch.setenv(byok.INSTALLER_KEY_FILE_ENV, str(installer_fixture(tmp_path)))
    browser_key = KEY + "-browser"
    seen = []
    monkeypatch.setattr(
        byok,
        "execute",
        lambda action, payload, key, **kwargs: seen.append(key) or {
            "models": [{"id": "mock-model", "label": "mock-model"}]
        },
    )
    h = handler()
    h.headers.replace_header(byok_http.KEY_HEADER, browser_key)
    status, body = byok_http.handle(h)
    assert status == 200
    assert seen == [browser_key]
    assert browser_key not in body


def test_installer_key_requires_matching_provider(monkeypatch, tmp_path):
    monkeypatch.setenv("TRUSTFORGE_ENV", "development")
    monkeypatch.setenv(byok.INSTALLER_PROVIDER_ENV, "deepseek")
    monkeypatch.setenv(byok.INSTALLER_KEY_FILE_ENV, str(installer_fixture(tmp_path)))
    h = handler(raw=b'{"provider":"openai"}')
    del h.headers[byok_http.KEY_HEADER]
    assert byok_http.handle(h)[0] == 400


def test_missing_key_without_installer_fails_closed(monkeypatch):
    monkeypatch.delenv("TRUSTFORGE_ENV", raising=False)
    monkeypatch.delenv(byok.INSTALLER_PROVIDER_ENV, raising=False)
    monkeypatch.delenv(byok.INSTALLER_KEY_FILE_ENV, raising=False)
    h = handler()
    del h.headers[byok_http.KEY_HEADER]
    status, body = byok_http.handle(h)
    assert status == 400 and KEY not in body


@pytest.mark.parametrize("round_number", range(3))
def test_concurrent_callers_remain_isolated_under_saturation(monkeypatch, round_number):
    from concurrent.futures import ThreadPoolExecutor
    both_entered, release = threading.Event(), threading.Event()
    barrier = threading.Barrier(2)
    def execute(action, payload, key, **kwargs):
        barrier.wait(timeout=2); both_entered.set()
        assert release.wait(2)
        return {"model": "model-A" if key.endswith("A") else "model-B"}
    monkeypatch.setattr(byok, "execute", execute)
    def call(suffix):
        h = handler(); h.headers.replace_header(byok_http.KEY_HEADER, KEY + suffix)
        return byok_http.handle(h)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(call, suffix) for suffix in "AB"]
        try:
            assert both_entered.wait(2)
            assert [call(str(round_number) + str(n))[0] for n in range(8)] == [429] * 8
        finally:
            release.set()
        responses = [future.result(timeout=2) for future in futures]
    assert [status for status, _ in responses] == [200, 200]
    assert [json.loads(body)["data"]["model"] for _, body in responses] == ["model-A", "model-B"]
    assert all(KEY not in body for _, body in responses)
