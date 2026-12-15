from __future__ import annotations

import base64
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from trustforge.analysis_flow import AnalysisFlow
from trustforge.formal_run_coordinator import (
    FormalBudgetReservation,
    FormalRunCoordinator,
    FormalRunSecrets,
)
from trustforge.formal_run_idempotency import IdempotencyUnavailable
from trustforge.formal_run_idempotency_sqlite import SqliteFormalRunIdempotencyStore

NOW = datetime(2026, 7, 30, 8, tzinfo=timezone.utc)


def _key(byte: int) -> str:
    encoded = base64.urlsafe_b64encode(bytes([byte]) * 16).decode().rstrip("=")
    return f"tf1.202607.{encoded}"


def _secrets() -> FormalRunSecrets:
    return FormalRunSecrets(
        caller_secret=b"c" * 32,
        caller_key_id="caller-v1",
        idempotency_secret=b"k" * 32,
        idempotency_key_id="key-v1",
        retention_locator_secret=b"l" * 32,
        fingerprint_secret=b"f" * 32,
        fingerprint_key_id="fingerprint-v1",
        content_secret=b"n" * 32,
        content_key_id="content-v1",
        retention_key_id="retention-v1",
    )


def _coordinator(store, flow, secrets, released):
    def reserve(operation_id: str):
        return FormalBudgetReservation("res-" + operation_id, "0.05")

    return FormalRunCoordinator(
        store=store,
        flow=flow,
        secrets=secrets,
        reserve_budget=reserve,
        release_budget=released.append,
        now=lambda: NOW,
    )


def _submit(coordinator, idempotency_key, *, question="Assess risk"):
    return coordinator.submit(
        idempotency_keys=idempotency_key,
        caller_scope="tenant-a",
        coin="BTC",
        mode="risk",
        question=question,
        locale="zh-Hant",
        fresh=False,
    )


def _assert_replay(first, second):
    assert first.status == 202
    assert second.status == 202
    assert second.replayed is True
    assert second.body["job_id"] == first.body["job_id"]
    assert second.body["result_id"] == first.body["result_id"]


@pytest.mark.parametrize(
    ("active_updates", "previous_field", "previous_value"),
    [
        (
            {"caller_key_id": "caller-v2", "caller_secret": b"d" * 32},
            "caller_previous",
            ("caller-v1", b"c" * 32),
        ),
        (
            {"idempotency_key_id": "key-v2", "idempotency_secret": b"j" * 32},
            "idempotency_previous",
            ("key-v1", b"k" * 32),
        ),
        (
            {"fingerprint_key_id": "fingerprint-v2", "fingerprint_secret": b"g" * 32},
            "fingerprint_previous",
            ("fingerprint-v1", b"f" * 32),
        ),
        (
            {
                "retention_key_id": "retention-v2",
                "retention_locator_secret": b"m" * 32,
            },
            "retention_previous",
            ("retention-v1", b"l" * 32),
        ),
    ],
)
def test_coordinator_replays_after_caller_idempotency_fingerprint_or_retention_rotation(
    tmp_path, active_updates, previous_field, previous_value
):
    store = SqliteFormalRunIdempotencyStore(tmp_path / "authority.db", environment="test")
    released = []
    with AnalysisFlow(tmp_path / "flow.db") as flow:
        first = _submit(_coordinator(store, flow, _secrets(), released), _key(1))
        rotated = replace(
            _secrets(),
            **{previous_field: (previous_value,)},
            **active_updates,
        )
        second = _submit(_coordinator(store, flow, rotated, released), _key(1))
    _assert_replay(first, second)


def test_coordinator_replays_after_content_rotation_with_a_new_idempotency_key(tmp_path):
    store = SqliteFormalRunIdempotencyStore(tmp_path / "authority.db", environment="test")
    released = []
    with AnalysisFlow(tmp_path / "flow.db") as flow:
        first = _submit(
            _coordinator(store, flow, _secrets(), released), _key(1), question="Same content"
        )
        assert first.body["disposition"] == "created"
        rotated = replace(
            _secrets(),
            content_key_id="content-v2",
            content_secret=b"o" * 32,
            content_previous=(("content-v1", b"n" * 32),),
        )
        second = _submit(
            _coordinator(store, flow, rotated, released), _key(2), question="Same content"
        )
    assert second.status == 202
    assert second.body["disposition"] == "reused"
    assert second.body["job_id"] == first.body["job_id"]
    assert second.body["result_id"] == first.body["result_id"]


def test_coordinator_reuses_content_guard_across_retention_rotation(tmp_path):
    store = SqliteFormalRunIdempotencyStore(tmp_path / "authority.db", environment="test")
    released = []
    with AnalysisFlow(tmp_path / "flow.db") as flow:
        first = _submit(
            _coordinator(store, flow, _secrets(), released), _key(10), question="Cross-scope content"
        )
        rotated = replace(
            _secrets(),
            retention_key_id="retention-v2",
            retention_locator_secret=b"m" * 32,
            retention_previous=(("retention-v1", b"l" * 32),),
        )
        second = _submit(
            _coordinator(store, flow, rotated, released), _key(11), question="Cross-scope content"
        )
    assert second.status == 202
    assert second.body["disposition"] == "reused"
    assert second.body["job_id"] == first.body["job_id"]


def test_coordinator_can_roll_back_active_key_while_retaining_previous(tmp_path):
    store = SqliteFormalRunIdempotencyStore(tmp_path / "authority.db", environment="test")
    released = []
    with AnalysisFlow(tmp_path / "flow.db") as flow:
        first = _submit(_coordinator(store, flow, _secrets(), released), _key(20))
        rotated = replace(
            _secrets(),
            caller_key_id="caller-v2",
            caller_secret=b"d" * 32,
            caller_previous=(("caller-v1", b"c" * 32),),
        )
        second = _submit(
            _coordinator(store, flow, rotated, released),
            _key(21),
            question="Second content",
        )
        rolled_back = replace(
            _secrets(),
            caller_previous=(("caller-v2", b"d" * 32),),
        )
        replay_old = _submit(
            _coordinator(store, flow, rolled_back, released), _key(20)
        )
        replay_new = _submit(
            _coordinator(store, flow, rolled_back, released),
            _key(21),
            question="Second content",
        )
    _assert_replay(first, replay_old)
    _assert_replay(second, replay_new)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"caller_key_id": "bad key"},
        {"caller_secret": b"short"},
        {"caller_previous": (("caller-v1", b"z" * 32),)},
        {"caller_previous": (("caller-v2", b"c" * 32),)},
        {"caller_previous": [("caller-v2", b"z" * 32)]},
    ],
)
def test_formal_run_secrets_rejects_invalid_overlap_configuration(kwargs):
    with pytest.raises(IdempotencyUnavailable):
        replace(_secrets(), **kwargs)
