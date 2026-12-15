"""Synthetic transport only: never contact a provider or read real credentials."""
import base64
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import pytest

from trustforge import byok

KEY = "synthetic-canary-credential-1234567890"
REAL_RESOLVE = byok.resolve
REAL_CONNECT = byok.connect_resolved


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setenv("TRUSTFORGE_BYOK_ENABLED", "1")
    monkeypatch.setenv("TRUSTFORGE_BYOK_ALLOWED_ORIGINS", "http://127.0.0.1:4174")
    monkeypatch.setattr(byok.http.client.HTTPSConnection, "connect", lambda _: pytest.fail("external network forbidden"))
    monkeypatch.setattr(byok, "resolve", lambda *a: (2, 1, 6, "", ("192.0.2.1", 443)))
    monkeypatch.setattr(byok, "connect_resolved", lambda connection, *a: connection.connect())


def fake_catalog(provider, key, method, path, body, limit, deadline):
    assert key == KEY and method == "GET" and body is None
    if path == "/api/v1/key":
        return {"data": {"label": "must-not-return-account-metadata"}}
    return {"data": [{"id": "current-chat-model"}]}


@pytest.mark.parametrize("provider", byok.PROVIDERS)
@pytest.mark.parametrize("action", ["models", "test"])
def test_metadata_never_generates_or_claims_model_access(provider, action):
    payload = {"provider": provider, **({"model": "current-chat-model"} if action == "test" else {})}
    result = byok.execute(action, payload, KEY, fake_catalog)
    assert result["credential_status"] == "accepted"
    assert result["model_access"] == "not_tested"
    assert "account" not in json.dumps(result)


@pytest.mark.parametrize("provider", byok.PROVIDERS)
def test_narrative_one_bounded_generation_and_no_formal_receipt(provider):
    calls = []
    def send(p, key, method, path, body, limit, deadline):
        calls.append((p, key, method, path))
        request = json.loads(body)
        assert request["model"] == "current-chat-model"
        assert request.get("max_completion_tokens", request.get("max_tokens")) == 1024
        assert request["stream"] is False and "tools" not in request
        assert limit == 262144 and 0 < deadline-time.monotonic() <= 30
        if p == "openrouter":
            assert request["provider"] == {"allow_fallbacks": False}
        if p == "deepseek":
            assert request["thinking"] == {"type": "disabled"}
        return {"choices": [{"message": {"content": "<script>untrusted plain text</script>"}}],
                "model": "current-chat-model", "usage": {"completion_tokens": 12}}
    result = byok.execute("narrative", {"provider": provider, "model": "current-chat-model",
                          "question": "Explain risk", "confirm_paid": True}, KEY, send)
    assert len(calls) == 1
    assert result["formal_run"] is False and result["persisted"] is False
    assert not {"job_id", "receipt", "trust_score", "disposition"} & result.keys()
    assert result["context_origin"] == "general_question"


@pytest.mark.parametrize("raw", ['{"provider":"deepseek","provider":"openai"}', '{"x":NaN}', '{"x":Infinity}', '{"x":-Infinity}', '{', '[' * 1100])
def test_strict_json_rejects_duplicates_constants_and_recursion(raw):
    with pytest.raises(byok.ByokError):
        byok.strict_json(raw)


@pytest.mark.parametrize("extra", ["api_key", "base_url", "headers", "proxy", "endpoint", "fallback", "locale", "model"])
def test_unknown_model_request_fields_rejected(extra):
    with pytest.raises(byok.ByokError):
        byok.execute("models", {"provider": "deepseek", extra: "injected"}, KEY, lambda *a: pytest.fail("egress"))


@pytest.mark.parametrize("consent", [None, False, 1, "true", [], {}])
def test_explicit_boolean_consent_required(consent):
    with pytest.raises(byok.ByokError):
        byok.execute("narrative", {"provider": "openai", "model": "test", "question": "q", "confirm_paid": consent}, KEY,
                     lambda *a: pytest.fail("egress"))


@pytest.mark.parametrize("provider", [None, True, [], {}, "other", "DEEPSEEK"])
def test_invalid_provider(provider):
    with pytest.raises(byok.ByokError):
        byok.validate("models", {"provider": provider})


@pytest.mark.parametrize("model", [True, "", "x\r\ny", "https://attacker.test/a?key=x", "a" * 201, "openrouter/auto", "openrouter/free", "x:online", "x:nitro", "x:floor"])
def test_invalid_or_auto_routing_model(model):
    with pytest.raises(byok.ByokError):
        byok.validate("test", {"provider": "openrouter", "model": model})


@pytest.mark.parametrize("origins", ["", "*", "null", "https://*.example", "http://192.168.0.2:4174", "https://u:p@example.test", "https://@example.test", "https://example.test/", "https://example.test?q=x", "https://example.test#x", "https://example.test:99999", "http://localhost:0", "https://example.test,", " https://example.test", "file://example.test", "https://example .test", "https://example..test", "https://example\\test", "https://-invalid.test", "https://invalid-.test"])
def test_invalid_allowlist_disables_all_egress(monkeypatch, origins):
    monkeypatch.setenv("TRUSTFORGE_BYOK_ALLOWED_ORIGINS", origins)
    assert byok.metadata()["enabled"] is False
    with pytest.raises(byok.ByokError, match="byok_disabled"):
        byok.execute("models", {"provider": "deepseek"}, KEY, lambda *a: pytest.fail("egress"))


@pytest.mark.parametrize("flag", ["", "0", "false", "true", "yes", "2"])
def test_policy_default_off(monkeypatch, flag):
    monkeypatch.setenv("TRUSTFORGE_BYOK_ENABLED", flag)
    assert not byok.metadata()["enabled"]


def installer_key_file(tmp_path, key=KEY, mode=0o600):
    path = tmp_path / "installer-key.json"
    path.write_text(json.dumps({"name": "local", "key": key}), encoding="utf-8")
    path.chmod(mode)
    return path


def test_installer_key_is_metadata_only_in_development(monkeypatch, tmp_path):
    monkeypatch.setenv("TRUSTFORGE_ENV", "development")
    monkeypatch.setenv(byok.INSTALLER_PROVIDER_ENV, "deepseek")
    monkeypatch.setenv(byok.INSTALLER_KEY_FILE_ENV, str(installer_key_file(tmp_path)))
    metadata = byok.metadata()
    assert metadata["installer_key"] == {"available": True, "provider": "deepseek"}
    assert KEY not in json.dumps(metadata)
    assert byok.installer_key_for("deepseek") == KEY
    assert byok.installer_key_for("openai") is None


def test_installer_key_rejects_production_unsafe_file_and_other_providers(monkeypatch, tmp_path):
    path = installer_key_file(tmp_path)
    monkeypatch.setenv(byok.INSTALLER_PROVIDER_ENV, "deepseek")
    monkeypatch.setenv(byok.INSTALLER_KEY_FILE_ENV, str(path))
    monkeypatch.setenv("TRUSTFORGE_ENV", "production")
    assert byok.metadata()["installer_key"]["available"] is False
    assert byok.installer_key_for("deepseek") is None
    monkeypatch.setenv("TRUSTFORGE_ENV", "development")
    path.chmod(0o644)
    assert byok.metadata()["installer_key"]["available"] is False
    path.chmod(0o600)
    monkeypatch.setenv(byok.INSTALLER_PROVIDER_ENV, "openai")
    assert byok.installer_key_for("deepseek") is None


def test_openrouter_auth_denied_prevents_public_models():
    calls = []
    def send(*args):
        calls.append(args[3])
        raise byok.ByokError("invalid_key", 401)
    with pytest.raises(byok.ByokError, match="invalid_key"):
        byok.execute("models", {"provider": "openrouter"}, KEY, send)
    assert calls == ["/api/v1/key"]


@pytest.mark.parametrize("encode", [lambda x: x, lambda x: quote(x, safe=""), lambda x: base64.b64encode(x.encode()).decode(), lambda x: json.dumps(x)[1:-1]])
def test_echo_rejected_in_any_success_field(encode):
    key = KEY + ":/+"
    with pytest.raises(byok.ByokError, match="invalid_provider_response"):
        byok.execute("models", {"provider": "deepseek"}, key,
                     lambda *a: {"data": [{"id": "normal"}], "ignored": encode(key)})


@pytest.mark.parametrize("suffix", ['"', '\\', '"\\', 'Alnum'], ids=["quote", "backslash", "both", "alnum"])
@pytest.mark.parametrize("encode", [lambda x: x, lambda x: quote(x, safe=""),
                         lambda x: base64.b64encode(x.encode()).decode(),
                         lambda x: json.dumps(x)[1:-1], json.dumps],
                         ids=["raw", "url", "base64", "json_inner", "json_full"])
@pytest.mark.parametrize("entry", ["clean", "execute"])
def test_defined_echo_encodings_rejected_for_every_allowed_key_shape(suffix, encode, entry):
    key = KEY + suffix + "-tail"
    echoed = encode(key)
    assert all(33 <= ord(c) <= 126 for c in key)
    with pytest.raises(byok.ByokError, match="invalid_provider_response"):
        if entry == "clean":
            byok.clean({"nested": [{"text": echoed}]}, key)
        else:
            byok.execute("narrative", {"provider": "openai", "model": "model-A",
                         "question": "Explain uncertainty", "confirm_paid": True}, key,
                         lambda *a: {"choices": [{"message": {"content": echoed}}], "model": "model-A"})


@pytest.mark.parametrize("suffix", ['"', '\\', '"\\', 'Alnum'], ids=["quote", "backslash", "both", "alnum"])
def test_safe_text_control_remains_accepted_for_every_key_shape(suffix):
    key = KEY + suffix + "-tail"
    value = {"nested": [{"text": "An ordinary synthetic answer."}]}
    assert byok.clean(value, key) is value
    result = byok.execute("narrative", {"provider": "deepseek", "model": "model-A",
                          "question": "Explain uncertainty", "confirm_paid": True}, key,
                          lambda *a: {"choices": [{"message": {"content": value["nested"][0]["text"]}}], "model": "model-A"})
    assert result["text"] == value["nested"][0]["text"]


@pytest.mark.parametrize("catalog", [{}, {"data": {}}, {"data": [None]}, {"data": [{"id": "x\r\ny"}]}, {"data": [{"id": "a"}] * 501}])
def test_invalid_provider_catalog(catalog):
    with pytest.raises(byok.ByokError, match="invalid_provider_response"):
        byok.execute("models", {"provider": "openai"}, KEY, lambda *a: catalog)


def test_unverified_evidence_is_bounded_and_not_looked_up():
    payload = {"provider": "deepseek", "model": "model", "question": "q", "confirm_paid": True,
               "evidence_context": {"coin": "BTC", "generated_at": "2026-12-13", "excerpts": [{"source": "public", "claim": "unverified"}]}}
    byok.validate("narrative", payload)
    for invalid in [{"job_id": "other-tenant"}, {"coin": "BTC", "generated_at": "x", "excerpts": [{"source": "p", "claim": "x" * 1001}]}]:
        with pytest.raises(byok.ByokError):
            byok.validate("narrative", {**payload, "evidence_context": invalid})


def test_policy_rechecked_at_each_openrouter_dispatch(monkeypatch):
    calls = []
    def send(*args):
        calls.append(args[3]); monkeypatch.setenv("TRUSTFORGE_BYOK_ENABLED", "0")
        return {"data": {}}
    with pytest.raises(byok.ByokError, match="byok_disabled"):
        byok.execute("models", {"provider": "openrouter"}, KEY, send)
    assert calls == ["/api/v1/key"]


def test_concurrent_keys_are_request_scoped_and_never_deduplicated():
    barrier = threading.Barrier(2)
    def send(provider, key, *args):
        barrier.wait(timeout=2)
        return {"data": [{"id": "model-A" if key.endswith("A") else "model-B"}]}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(byok.execute, "models", {"provider": "deepseek"}, KEY + suffix, send) for suffix in "AB"]
        assert [future.result()["models"][0]["id"] for future in futures] == ["model-A", "model-B"]


@pytest.mark.parametrize("status,code", [(301, "provider_unavailable"), (302, "provider_unavailable"), (303, "provider_unavailable"), (307, "provider_unavailable"), (308, "provider_unavailable"), (401, "invalid_key"), (403, "invalid_key"), (429, "provider_rate_limited"), (500, "provider_unavailable")])
def test_transport_statuses_never_read_raw_errors_or_retry(monkeypatch, status, code):
    calls = []
    class Connection:
        sock = type("Sock", (), {"settimeout": lambda *a: None, "shutdown": lambda *a: None, "close": lambda *a: None})()
        def __init__(self, host, **kwargs):
            assert host == "api.openai.com" and kwargs["context"].verify_mode == 2
        def connect(self): pass
        def request(self, *args, **kwargs): calls.append(args)
        def getresponse(self): return type("Response", (), {"status": status, "close": lambda *a: None})()
        def close(self): pass
    monkeypatch.setattr(byok.http.client, "HTTPSConnection", Connection)
    with pytest.raises(byok.ByokError, match=code):
        byok.transport("openai", KEY, "GET", "/v1/models", None, 100, time.monotonic() + 1)
    assert len(calls) == 1


def test_transport_oversized_response_is_bounded(monkeypatch):
    class Response:
        status = 200
        def close(self): pass
        def read(self, size):
            assert size == 101
            return b"a" * size
    class Connection:
        sock = type("Sock", (), {"settimeout": lambda *a: None, "shutdown": lambda *a: None, "close": lambda *a: None})()
        def __init__(self, *a, **kw): pass
        def connect(self): pass
        def request(self, *a, **kw): pass
        def getresponse(self): return Response()
        def close(self): pass
    monkeypatch.setattr(byok.http.client, "HTTPSConnection", Connection)
    with pytest.raises(byok.ByokError, match="invalid_provider_response"):
        byok.transport("openai", KEY, "GET", "/v1/models", None, 100, time.monotonic() + 1)


@pytest.mark.parametrize("phase", ["headers", "body"])
def test_watchdog_closes_owned_socket_even_when_connection_detaches_it(monkeypatch, phase):
    import socket
    client, peer = socket.socketpair()
    closed = threading.Event()
    class Connection:
        sock = None
        def __init__(self, *args, **kwargs): pass
        def connect(self): self.sock = client
        def request(self, *args, **kwargs): assert self.auto_open == 0
        def getresponse(self):
            response = byok.http.client.HTTPResponse(client)
            response.begin()
            self.sock = None  # HTTP/1.0 connection-close: response now owns the active socket.
            return response
        def close(self):
            if self.sock: self.sock.close()
    def trickle():
        try:
            if phase == "body": peer.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 10000\r\n\r\n")
            for _ in range(100):
                peer.sendall(b"a"); time.sleep(.015)
        except OSError:
            closed.set()
        finally:
            peer.close()
    worker = threading.Thread(target=trickle, daemon=True); worker.start()
    monkeypatch.setattr(byok.http.client, "HTTPSConnection", Connection)
    start = time.monotonic()
    try:
        with pytest.raises(byok.ByokError, match="provider_timeout_unknown"):
            byok.transport("openai", KEY, "GET", "/v1/models", None, 20000, start + .1)
        assert time.monotonic()-start < .5
        assert closed.wait(.5)
        assert client.fileno() == -1
    finally:
        client.close(); peer.close(); worker.join(timeout=1)


def test_late_dns_contains_no_key_and_never_connects_or_sends(monkeypatch):
    import inspect
    entered, release, resolved = threading.Event(), threading.Event(), threading.Event()
    workers, connections = [], []
    original_thread = threading.Thread
    def thread_factory(*args, **kwargs):
        workers.append(kwargs)
        return original_thread(*args, **kwargs)
    def slow_dns(host, port, **kwargs):
        assert host == "api.openai.com" and port == 443
        entered.set(); release.wait(1); resolved.set()
        return [(2, 1, 6, "", ("192.0.2.1", 443))]
    monkeypatch.setattr(byok, "resolve", REAL_RESOLVE)
    monkeypatch.setattr(byok.socket, "getaddrinfo", slow_dns)
    monkeypatch.setattr(byok.threading, "Thread", thread_factory)
    monkeypatch.setattr(byok.http.client, "HTTPSConnection", lambda *a, **kw: connections.append(True))
    try:
        with pytest.raises(byok.ByokError, match="provider_timeout_unknown"):
            byok.transport("openai", KEY, "GET", "/v1/models", None, 100, time.monotonic() + .03)
        assert entered.is_set() and connections == []
        assert tuple(inspect.signature(byok._resolve_worker).parameters) == ("host", "result")
        assert byok._resolve_worker.__code__.co_freevars == ()
        assert len(workers) == 1 and workers[0]["target"] is byok._resolve_worker
        assert workers[0]["args"][0] == "api.openai.com" and KEY not in repr(workers[0]["args"])
    finally:
        release.set(); assert resolved.wait(1)
    assert connections == []


def test_resolved_connect_checks_deadline_before_creating_socket(monkeypatch):
    monkeypatch.setattr(byok.socket, "socket", lambda *a: pytest.fail("late socket connect"))
    with pytest.raises(TimeoutError):
        REAL_CONNECT(object(), (2, 1, 6, "", ("192.0.2.1", 443)), time.monotonic() - 1, object())


def test_disable_during_connect_closes_socket_without_sending(monkeypatch):
    closed, sent = [], []
    class Sock:
        def settimeout(self, value): pass
        def shutdown(self, value): closed.append(True)
        def close(self): pass
    class Connection:
        sock = Sock()
        def __init__(self, *a, **kw): pass
        def connect(self): monkeypatch.setenv("TRUSTFORGE_BYOK_ENABLED", "0")
        def request(self, *a, **kw): sent.append(True)
        def close(self): pass
    monkeypatch.setattr(byok.http.client, "HTTPSConnection", Connection)
    with pytest.raises(byok.ByokError, match="byok_disabled"):
        byok.transport("openai", KEY, "GET", "/v1/models", None, 100, time.monotonic() + 1)
    assert sent == [] and closed == [True]
