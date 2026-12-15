import io
import json
import logging
from datetime import datetime, timezone
from email.message import Message

import pytest

from trustforge import web
from trustforge.analysis_flow import AnalysisFlow
from trustforge.formal_run_coordinator import (
    FormalRunCoordinator,
    FormalRunOutcome,
    FormalRunSecrets,
)
from trustforge.formal_run_idempotency import parse_idempotency_key
from trustforge.formal_run_idempotency_sqlite import SqliteFormalRunIdempotencyStore


@pytest.fixture(autouse=True)
def _stable_browser_scope(monkeypatch):
    monkeypatch.setattr(
        web,
        "_formal_scope_cookie",
        lambda _headers: ("browser:scope-v1:stable", None),
    )


class Coordinator:
    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = []

    def submit(self, **kwargs):
        self.calls.append(kwargs)
        parse_idempotency_key(kwargs["idempotency_keys"])
        return self.outcome


def headers(*keys):
    value = Message()
    body = json.dumps(
        {
            "coin": "BTC",
            "mode": "risk",
            "question": "Assess risk",
            "locale": "zh-Hant",
            "fresh": False,
        }
    ).encode()
    value["Content-Length"] = str(len(body))
    value["Content-Type"] = "application/json"
    for key in keys:
        value["Idempotency-Key"] = key
    return value, body


def test_formal_route_rejects_duplicate_idempotency_header(monkeypatch):
    coordinator = Coordinator(FormalRunOutcome(202, {}))
    monkeypatch.setattr(
        "trustforge.formal_run_runtime.formal_run_coordinator",
        lambda: coordinator,
    )
    request_headers, body = headers("one", "two")
    code, text, response_headers = web._handle_api_formal_analysis_question(
        request_headers, io.BytesIO(body), "127.0.0.1"
    )
    assert code == 400
    assert json.loads(text)["error"]["code"] == "bad_request"
    assert response_headers == {}
    assert len(coordinator.calls) == 1


def test_formal_route_uses_trusted_scope_and_replay_header(monkeypatch):
    coordinator = Coordinator(
        FormalRunOutcome(
            202,
            {
                "receipt_id": "frc_1",
                "question_id": "q_1",
                "job_id": "job_1",
            },
            replayed=True,
        )
    )
    monkeypatch.setattr(
        "trustforge.formal_run_runtime.formal_run_coordinator",
        lambda: coordinator,
    )
    request_headers, body = headers("tf1.202607.CQkJCQkJCQkJCQkJCQkJCQ")
    code, text, response_headers = web._handle_api_formal_analysis_question(
        request_headers, io.BytesIO(body), "127.0.0.1"
    )
    assert code == 202
    assert json.loads(text)["ok"] is True
    assert response_headers == {"Idempotency-Replayed": "true"}
    assert coordinator.calls[0]["caller_scope"] == "browser:scope-v1:stable"


def test_nonreplay_conflict_does_not_emit_replay_header(monkeypatch):
    coordinator = Coordinator(
        FormalRunOutcome(
            409,
            {
                "ok": False,
                "data": None,
                "error": {"code": "idempotency_conflict"},
            },
        )
    )
    monkeypatch.setattr(
        "trustforge.formal_run_runtime.formal_run_coordinator",
        lambda: coordinator,
    )
    request_headers, body = headers("tf1.202607.CQkJCQkJCQkJCQkJCQkJCQ")
    code, _text, response_headers = web._handle_api_formal_analysis_question(
        request_headers, io.BytesIO(body), "127.0.0.1"
    )
    assert code == 409
    assert response_headers == {}


def test_http_formal_rate_limit_is_429_with_json_error(monkeypatch, tmp_path):
    store = SqliteFormalRunIdempotencyStore(
        tmp_path / "authority.db", environment="test"
    )
    now = datetime(2026, 7, 30, 8, tzinfo=timezone.utc)
    formal_secrets = FormalRunSecrets(
        caller_secret=b"c" * 32,
        caller_key_id="caller-v1",
        idempotency_secret=b"k" * 32,
        idempotency_key_id="key-v1",
        retention_locator_secret=b"l" * 32,
        fingerprint_secret=b"f" * 32,
        fingerprint_key_id="fingerprint-v1",
        content_secret=b"n" * 32,
        content_key_id="content-v1",
    )
    monkeypatch.setattr(
        web,
        "_check_status_rate_limit",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("limited")),
    )
    with AnalysisFlow(tmp_path / "flow.db") as flow:
        coordinator = FormalRunCoordinator(
            store=store,
            flow=flow,
            secrets=formal_secrets,
            reserve_budget=lambda _operation: (_ for _ in ()).throw(
                AssertionError("rate-limited owner must not reserve")
            ),
            release_budget=lambda _reservation: None,
            now=lambda: now,
        )
        monkeypatch.setattr(
            "trustforge.formal_run_runtime.formal_run_coordinator",
            lambda: coordinator,
        )
        request_headers, body = headers("tf1.202607.CQkJCQkJCQkJCQkJCQkJCQ")
        code, text, response_headers = web._handle_api_formal_analysis_question(
            request_headers, io.BytesIO(body), "127.0.0.1"
        )
    assert code == 429
    assert response_headers == {"Retry-After": "60"}
    assert json.loads(text)["error"]["code"] == "analysis_rate_limited"


def test_formal_route_redacts_unexpected_exception_in_logs(monkeypatch, caplog):
    class Broken:
        def submit(self, **kwargs):
            raise RuntimeError(
                "postgresql://secret-user:secret-pass@db.internal/trustforge"
            )

    monkeypatch.setattr(
        "trustforge.formal_run_runtime.formal_run_coordinator", lambda: Broken()
    )
    request_headers, body = headers("tf1.202607.CQkJCQkJCQkJCQkJCQkJCQ")
    with caplog.at_level(logging.ERROR):
        code, text, response_headers = web._handle_api_formal_analysis_question(
            request_headers, io.BytesIO(body), "127.0.0.1"
        )
    assert code == 503
    assert json.loads(text)["error"]["code"] == "idempotency_unavailable"
    assert response_headers == {}
    assert "secret-pass" not in caplog.text
    assert "postgresql://" not in caplog.text
    assert "RuntimeError" in caplog.text


def test_formal_transport_limit_denies_before_coordinator(monkeypatch):
    monkeypatch.setenv("TRUSTFORGE_ENV", "production")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_BACKEND", "postgres")
    calls = []

    class Limiter:
        def try_increment(self, bucket, key, window_seconds, max_requests):
            calls.append((bucket, key, window_seconds, max_requests))
            return False

    monkeypatch.setattr(
        "trustforge.formal_run_runtime.formal_run_rate_limit_store",
        lambda: Limiter(),
    )
    monkeypatch.setattr(
        "trustforge.formal_run_runtime.formal_run_coordinator",
        lambda: (_ for _ in ()).throw(
            AssertionError("transport-limited request must not reach authority")
        ),
    )
    request_headers, body = headers("tf1.202607.CQkJCQkJCQkJCQkJCQkJCQ")
    code, text, response_headers = web._handle_api_formal_analysis_question(
        request_headers, io.BytesIO(body), "198.51.100.7"
    )
    assert code == 429
    assert json.loads(text)["error"]["code"] == "rate_limited"
    assert response_headers == {"Retry-After": "30"}
    assert calls == [(
        "analysis-transport",
        "198.51.100.7",
        web._STATUS_RATE_WINDOW,
        web._FORMAL_TRANSPORT_RATE_MAX,
    )]


def test_formal_shared_rate_limit_requires_shared_backend(monkeypatch):
    monkeypatch.setenv("TRUSTFORGE_ENV", "production")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_BACKEND", "postgres")
    calls = []

    class Limiter:
        def try_increment(self, bucket, key, window_seconds, max_requests):
            calls.append((bucket, key, window_seconds, max_requests))
            return True

    monkeypatch.setattr(
        "trustforge.formal_run_runtime.formal_run_rate_limit_store",
        lambda: Limiter(),
    )
    monkeypatch.setattr(
        web,
        "_check_status_rate_limit",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("production must use the shared limiter")
        ),
    )
    web._check_formal_analysis_rate_limit("203.0.113.9")
    assert calls == [
        (
            "analysis-write",
            "203.0.113.9",
            web._STATUS_RATE_WINDOW,
            web._STATUS_RATE_MAX,
        )
    ]


def test_formal_shared_rate_limit_denial_is_429(monkeypatch):
    monkeypatch.setenv("TRUSTFORGE_ENV", "production")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_BACKEND", "postgres")

    class Limiter:
        def try_increment(self, *args, **kwargs):
            return False

    monkeypatch.setattr(
        "trustforge.formal_run_runtime.formal_run_rate_limit_store",
        lambda: Limiter(),
    )
    with pytest.raises(web.TooManyRequests):
        web._check_formal_analysis_rate_limit("203.0.113.9")


def test_formal_shared_rate_limit_backend_failure_redacts_details(
    monkeypatch, caplog
):
    monkeypatch.setenv("TRUSTFORGE_ENV", "production")
    monkeypatch.setenv("TRUSTFORGE_FORMAL_RUN_BACKEND", "postgres")

    class Limiter:
        def try_increment(self, *args, **kwargs):
            raise RuntimeError("postgresql://secret-pass@db.internal")

    monkeypatch.setattr(
        "trustforge.formal_run_runtime.formal_run_rate_limit_store",
        lambda: Limiter(),
    )
    with caplog.at_level(logging.ERROR):
        with pytest.raises(web.TooManyRequests):
            web._check_formal_analysis_rate_limit("203.0.113.9")
    assert "secret-pass" not in caplog.text
    assert "postgresql://" not in caplog.text
