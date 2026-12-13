from __future__ import annotations

import errno
import hashlib
import json
import os
import threading
import time
from queue import SimpleQueue
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from trustforge.activation_lock import (
    ActivationLockRecord,
    _set_backend_for_tests,
)
from trustforge.agent.shadow_contracts import canonical_json
from trustforge.authenticated_ledger import LedgerError
from trustforge.canary_cost_budget import (
    BUDGET_DOMAIN,
    BUDGET_VERSION,
    CanaryCostBudget,
)
from trustforge.deployment_control import (
    ActivationCompletionReceipt,
    DeploymentAuthorization,
    DeploymentControlError,
    DeploymentControlLedger,
)
from trustforge.release_router import ReleaseEndpoint, RoutingPolicy
from trustforge.signed_event_ledger import SignedEventLedger

NOW = datetime(2026, 7, 28, tzinfo=timezone.utc)
AUTH_KEY = b"a" * 32
COMPLETE_KEY = b"c" * 32
CONTROL_KEY = b"l" * 32
OUTCOME_KEY = b"o" * 32
BUDGET_KEY = b"b" * 32


def _public(seed):
    return (
        Ed25519PrivateKey.from_private_bytes(seed)
        .public_key()
        .public_bytes(Encoding.Raw, PublicFormat.Raw)
    )


class _LockBackend:
    def __init__(self):
        self.records = {}

    def acquire(self, target, owner_id, ttl):
        if target in self.records:
            return False
        self.records[target] = ActivationLockRecord(
            target, owner_id, NOW.timestamp(), NOW.timestamp() + ttl
        )
        return True

    def release(self, target, owner_id):
        if self.records.get(target) and self.records[target].owner_id == owner_id:
            self.records.pop(target)
            return True
        return False

    def get(self, target):
        return self.records.get(target)


def _digest(letter):
    return "sha256:" + letter * 64


def _policy():
    payload = {
        "ratio_basis_points": 500,
        "request_cap": 100,
        "timeout_ms": 500,
        "routing_key_id": "route-1",
        "ramp_id": "ramp-1",
    }
    digest = (
        "sha256:"
        + hashlib.sha256(
            b"trustforge.routing-policy.v1\x00" + canonical_json(payload)
        ).hexdigest()
    )
    return RoutingPolicy(**payload, policy_digest=digest)


def _control(tmp_path, *, clock=lambda: NOW):
    active = ReleaseEndpoint(_digest("a"), "http://127.0.0.1:18081", "manifest-1")
    candidate = ReleaseEndpoint(_digest("b"), "http://127.0.0.1:18082", "manifest-1")
    target = "trustforge-production"
    confirmation = (
        f"PRODUCTION:{target}:{active.release_digest}:{candidate.release_digest}"
    )
    ledger = SignedEventLedger(
        directory=tmp_path / "ledger-root" / "control",
        verification_keys={"control-1": _public(CONTROL_KEY)},
        event_permissions={
            "release-control": frozenset(
                {
                    "deployment_initialized",
                    "operator_stop",
                    "activation_prepared",
                    "activation_completed",
                    "activation_failed",
                }
            )
        },
        domain_keys={"release-control": frozenset({"control-1"})},
        signing_key_id="control-1",
        signing_private_key=CONTROL_KEY,
        signing_domain="release-control",
        ledger_role="release-control",
        bootstrap=True,
        coordination_root=tmp_path / "ledger-root",
    )
    outcome_ledger = SignedEventLedger(
        directory=tmp_path / "ledger-root" / "router-outcomes",
        verification_keys={"outcome-1": _public(OUTCOME_KEY)},
        event_permissions={
            "release-router-outcome": frozenset(
                {
            "candidate_reservation",
            "candidate_result",
            "candidate_cost_reconciliation",
            "router_emergency_stop",
                }
            )
        },
        domain_keys={"release-router-outcome": frozenset({"outcome-1"})},
        signing_key_id="outcome-1",
        signing_private_key=OUTCOME_KEY,
        signing_domain="release-router-outcome",
        ledger_role="release-router-outcomes",
        bootstrap=True,
        coordination_root=tmp_path / "ledger-root",
    )
    control = DeploymentControlLedger(
        ledger,
        outcome_ledger=outcome_ledger,
        authorization_keys={"auth-1": _public(AUTH_KEY)},
        completion_keys={"complete-1": _public(COMPLETE_KEY)},
        target=target,
        target_confirmation=confirmation,
        active=active,
        candidate=candidate,
        policy=_policy(),
        evidence_bundle_digest=_digest("e"),
        stop_after_errors=2,
        cost_budget_keys={"budget-1": _public(BUDGET_KEY)},
        require_distributed_lock=False,
        clock=clock,
    )
    control.initialize()
    return control


def _cost_budget(
    control,
    *,
    request_digest=_digest("a"),
    calls=2,
    cost=100,
    **binding_overrides,
):
    snapshot = control.routing_snapshot()
    unsigned = {
        "deployment_ledger_id": snapshot.ledger_id,
        "canary_epoch": snapshot.canary_epoch,
        "active_artifact_digest": control.active.release_digest,
        "candidate_artifact_digest": control.candidate.release_digest,
        "ramp_id": control.policy.ramp_id,
        "routing_policy_digest": control.policy.policy_digest,
        "ramp_budget_id": _digest("f"),
        "request_binding_digest": request_digest,
        "model_call_cap": 4,
        "monetary_cap_microusd": 200,
        "per_request_model_calls": calls,
        "per_request_cost_microusd": cost,
        "issued_at": (NOW - timedelta(minutes=1)).isoformat(),
        "expires_at": (NOW + timedelta(minutes=5)).isoformat(),
        "nonce": f"budget-{request_digest[-4:]}",
        "key_id": "budget-1",
        "receipt_version": BUDGET_VERSION,
    }
    unsigned.update(binding_overrides)
    signature = (
        Ed25519PrivateKey.from_private_bytes(BUDGET_KEY)
        .sign(BUDGET_DOMAIN + canonical_json(unsigned))
        .hex()
    )
    return CanaryCostBudget(**unsigned, signature=signature)


def _authorization(control, action, nonce):
    snapshot = control.routing_snapshot()
    unsigned = {
        "action": action,
        "target": control.target,
        "target_confirmation": control.target_confirmation,
        "ledger_id": snapshot.ledger_id,
        "active_artifact_digest": control.active.release_digest,
        "candidate_artifact_digest": control.candidate.release_digest,
        "evidence_bundle_digest": control.evidence_bundle_digest,
        "routing_policy_digest": control.policy.policy_digest,
        "routing_key_id": control.policy.routing_key_id,
        "expected_control_head": control._records()[-1]["event_hash"],
        "expected_sequence": len(control._records()) + 1,
        "actor": "ceo",
        "issued_at": (NOW - timedelta(minutes=1)).isoformat(),
        "expires_at": (NOW + timedelta(minutes=5)).isoformat(),
        "nonce": nonce,
        "key_id": "auth-1",
        "receipt_version": "trustforge.deployment-authorization/v3",
    }
    signature = (
        Ed25519PrivateKey.from_private_bytes(AUTH_KEY)
        .sign(
            b"trustforge.deployment-authorization.v3\x00" + canonical_json(unsigned),
        )
        .hex()
    )
    return DeploymentAuthorization(**unsigned, signature=signature)


def _completion(control, prepared, action, nonce, *, pointer=None, status="completed"):
    unsigned = {
        "transaction_id": prepared["event"]["transaction_id"],
        "action": action,
        "target": control.target,
        "prepared_event_hash": prepared["event_hash"],
        "active_artifact_digest": control.active.release_digest,
        "candidate_artifact_digest": control.candidate.release_digest,
        "pointer_active_digest": pointer
        or (
            control.candidate.release_digest
            if action == "promote"
            else control.active.release_digest
        ),
        "observed_manifest_digest": pointer
        or (
            control.candidate.release_digest
            if action == "promote"
            else control.active.release_digest
        ),
        "status": status,
        "verified_at": NOW.isoformat(),
        "actor": "release-operator",
        "nonce": nonce,
        "key_id": "complete-1",
        "receipt_version": "trustforge.activation-completion/v1",
    }
    signature = (
        Ed25519PrivateKey.from_private_bytes(COMPLETE_KEY)
        .sign(
            b"trustforge.activation-completion.v1\x00" + canonical_json(unsigned),
        )
        .hex()
    )
    return ActivationCompletionReceipt(**unsigned, signature=signature)


@pytest.fixture(autouse=True)
def activation_backend():
    backend = _LockBackend()
    _set_backend_for_tests(backend)
    yield
    _set_backend_for_tests(None)


def test_prepared_is_not_active_and_completed_receipt_reconciles_pointer(tmp_path):
    control = _control(tmp_path)
    prepared = control.prepare(
        "start", _authorization(control, "start", "auth-start"), now=NOW
    )
    state = control.routing_snapshot()
    assert state.phase == "disabled"
    assert state.desired_phase == "canary"
    assert state.activation_status == "prepared"
    restarted = _control(tmp_path)
    assert restarted.routing_snapshot().phase == "disabled"
    restarted.complete(
        _completion(restarted, prepared, "start", "complete-start"), now=NOW
    )
    assert restarted.routing_snapshot().phase == "canary"


def test_forged_pointer_completion_is_rejected_and_lock_remains_for_retry(tmp_path):
    control = _control(tmp_path)
    prepared = control.prepare(
        "start", _authorization(control, "start", "auth-start"), now=NOW
    )
    forged = _completion(
        control,
        prepared,
        "start",
        "complete-start",
        pointer=control.candidate.release_digest,
    )
    with pytest.raises(DeploymentControlError, match="binding"):
        control.complete(forged, now=NOW)
    assert control.routing_snapshot().activation_status == "prepared"


def test_failed_activation_is_distinct_and_observed_known_pointer_is_accepted(tmp_path):
    control = _control(tmp_path)
    prepared = control.prepare(
        "start", _authorization(control, "start", "auth-start"), now=NOW
    )
    failed = _completion(
        control,
        prepared,
        "start",
        "complete-failed",
        pointer=control.candidate.release_digest,
        status="failed",
    )
    control.complete(failed, now=NOW)
    state = control.routing_snapshot()
    assert state.phase == "recovery_required"
    assert state.activation_status == "failed"


def test_authorization_binds_evidence_policy_target_ledger_and_key(tmp_path):
    control = _control(tmp_path)
    valid = _authorization(control, "start", "auth-start")
    for field, value in (
        ("evidence_bundle_digest", _digest("f")),
        ("routing_key_id", "wrong"),
        ("target_confirmation", "PRODUCTION:wrong"),
        ("ledger_id", "0" * 32),
    ):
        with pytest.raises(DeploymentControlError):
            control.prepare("start", replace(valid, **{field: value}), now=NOW)


def test_production_prepare_rejects_local_json_activation_lock(tmp_path, monkeypatch):
    control = _control(tmp_path)
    control.require_distributed_lock = True
    monkeypatch.setenv("TRUSTFORGE_ACTIVATION_LOCK_BACKEND", "json")
    with pytest.raises(DeploymentControlError, match="distributed"):
        control.prepare(
            "start", _authorization(control, "start", "auth-start"), now=NOW
        )


def test_candidate_results_atomically_auto_stop_and_do_not_log_subject(tmp_path):
    control = _control(tmp_path)
    prepared = control.prepare(
        "start", _authorization(control, "start", "auth-start"), now=NOW
    )
    control.complete(_completion(control, prepared, "start", "complete-start"), now=NOW)
    first = control.routing_snapshot()
    reserved = control.reserve_candidate(
        expected_head=first.outcome_head, reservation_id="1" * 32
    )
    control.record_candidate_result(
        expected_head=reserved.outcome_head,
        reservation_id="1" * 32,
        ok=False,
        status_code=503,
        latency_ms=10,
        error_kind="candidate_http_or_transport_error",
    )
    second = control.routing_snapshot()
    assert second.phase == "canary"
    reserved2 = control.reserve_candidate(
        expected_head=second.outcome_head, reservation_id="2" * 32
    )
    stopped = control.record_candidate_result(
        expected_head=reserved2.outcome_head,
        reservation_id="2" * 32,
        ok=False,
        status_code=503,
        latency_ms=11,
        error_kind="candidate_http_or_transport_error",
    )
    assert stopped.phase == "stopped"
    serialized = canonical_json([item["event"] for item in control.ledger.read()])
    assert b"subject" not in serialized


def test_signed_cost_budget_caps_model_calls_and_money_under_concurrency(tmp_path):
    control = _control(tmp_path)
    _start_canary(control, "signed-cost")
    budget = _cost_budget(control)
    outcomes = []

    def reserve(index):
        for _attempt in range(4):
            try:
                control.reserve_candidate(
                    expected_head=control.routing_snapshot().outcome_head,
                    reservation_id=f"{index:032x}",
                    cost_budget=budget,
                    request_binding_digest=budget.request_binding_digest,
                )
                outcomes.append("reserved")
                return
            except LedgerError as exc:
                if "exhausted" in str(exc):
                    break
        outcomes.append("blocked")

    workers = [threading.Thread(target=reserve, args=(index,)) for index in range(3)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert sorted(outcomes) == ["blocked", "reserved", "reserved"]
    state = control.routing_snapshot()
    assert state.candidate_requests == 2
    assert state.candidate_model_calls == 4
    assert state.candidate_cost_microusd == 200
    assert state.outstanding_cost_reservations == 2


def test_stale_signed_cost_reservation_is_conservatively_reconciled_after_restart(
    tmp_path,
):
    current = [NOW]
    control = _control(tmp_path, clock=lambda: current[0])
    _start_canary(control, "cost-restart")
    budget = _cost_budget(control)
    control.reserve_candidate(
        expected_head=control.routing_snapshot().outcome_head,
        reservation_id="9" * 32,
        cost_budget=budget,
        request_binding_digest=budget.request_binding_digest,
    )
    current[0] = NOW + timedelta(minutes=2)
    restarted = DeploymentControlLedger(
        control.ledger,
        outcome_ledger=control.outcome_ledger,
        authorization_keys={"auth-1": _public(AUTH_KEY)},
        completion_keys={"complete-1": _public(COMPLETE_KEY)},
        target=control.target,
        target_confirmation=control.target_confirmation,
        active=control.active,
        candidate=control.candidate,
        policy=control.policy,
        evidence_bundle_digest=control.evidence_bundle_digest,
        stop_after_errors=2,
        cost_budget_keys={"budget-1": _public(BUDGET_KEY)},
        require_distributed_lock=False,
        clock=lambda: current[0],
    )
    assert restarted.routing_snapshot().outstanding_cost_reservations == 1
    competing = DeploymentControlLedger(
        control.ledger,
        outcome_ledger=control.outcome_ledger,
        authorization_keys={"auth-1": _public(AUTH_KEY)},
        completion_keys={"complete-1": _public(COMPLETE_KEY)},
        target=control.target,
        target_confirmation=control.target_confirmation,
        active=control.active,
        candidate=control.candidate,
        policy=control.policy,
        evidence_bundle_digest=control.evidence_bundle_digest,
        stop_after_errors=2,
        cost_budget_keys={"budget-1": _public(BUDGET_KEY)},
        require_distributed_lock=False,
        clock=lambda: current[0],
    )
    results = []

    def reconcile(instance):
        results.append(
            instance.reconcile_stale_cost_reservations(
                now=current[0], stale_after=timedelta(minutes=1)
            )
        )

    workers = [
        threading.Thread(target=reconcile, args=(instance,))
        for instance in (restarted, competing)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert sorted(results) == [0, 1]
    assert restarted.routing_snapshot().outstanding_cost_reservations == 0
    encoded = canonical_json(
        [item["event"] for item in restarted.outcome_ledger.read()]
    )
    assert b"raw secret query" not in encoded
    assert b"operator@example.test" not in encoded


def test_request_count_is_not_model_call_or_monetary_cost(tmp_path):
    control = _control(tmp_path)
    _start_canary(control, "zero-cost")
    reserved = control.reserve_candidate(
        expected_head=control.routing_snapshot().outcome_head,
        reservation_id="8" * 32,
    )
    settled = control.record_candidate_result(
        expected_head=reserved.outcome_head,
        reservation_id="8" * 32,
        ok=True,
        status_code=200,
        latency_ms=1,
        error_kind="",
    )
    assert settled.candidate_requests == 1
    assert settled.candidate_model_calls == 0
    assert settled.candidate_cost_microusd == 0
    assert settled.outstanding_cost_reservations == 0


def test_one_signed_ramp_cap_is_shared_across_distinct_query_bindings(tmp_path):
    control = _control(tmp_path)
    _start_canary(control, "query-isolation")
    first_budget = _cost_budget(control, request_digest=_digest("1"))
    second_budget = _cost_budget(control, request_digest=_digest("2"))
    first = control.reserve_candidate(
        expected_head=control.routing_snapshot().outcome_head,
        reservation_id="6" * 32,
        cost_budget=first_budget,
        request_binding_digest=first_budget.request_binding_digest,
    )
    control.reserve_candidate(
        expected_head=first.outcome_head,
        reservation_id="7" * 32,
        cost_budget=second_budget,
        request_binding_digest=second_budget.request_binding_digest,
    )
    with pytest.raises(LedgerError, match="exhausted"):
        control.reserve_candidate(
            expected_head=control.routing_snapshot().outcome_head,
            reservation_id="5" * 32,
            cost_budget=first_budget,
            request_binding_digest=first_budget.request_binding_digest,
        )


@pytest.mark.parametrize(
    "budget_overrides",
    [
        {"candidate_artifact_digest": _digest("d")},
        {"ramp_id": "other-ramp"},
    ],
)
def test_signed_cost_budget_cannot_replay_across_release_or_ramp(
    tmp_path, budget_overrides
):
    control = _control(tmp_path)
    _start_canary(control, "binding-replay")
    budget = _cost_budget(control, **budget_overrides)
    with pytest.raises(LedgerError, match="cost budget is invalid"):
        control.reserve_candidate(
            expected_head=control.routing_snapshot().outcome_head,
            reservation_id="4" * 32,
            cost_budget=budget,
            request_binding_digest=budget.request_binding_digest,
        )


def test_router_computed_request_binding_must_match_signed_budget(tmp_path):
    control = _control(tmp_path)
    _start_canary(control, "query-replay")
    budget = _cost_budget(control, request_digest=_digest("1"))
    with pytest.raises(LedgerError, match="request binding"):
        control.reserve_candidate(
            expected_head=control.routing_snapshot().outcome_head,
            reservation_id="3" * 32,
            cost_budget=budget,
            request_binding_digest=_digest("2"),
        )


def test_stop_start_same_ramp_does_not_reset_durable_cost_cap(tmp_path):
    control = _control(tmp_path)
    _start_canary(control, "durable-cap-1")
    first_budget = _cost_budget(control)
    first = control.reserve_candidate(
        expected_head=control.routing_snapshot().outcome_head,
        reservation_id="1" * 32,
        cost_budget=first_budget,
        request_binding_digest=first_budget.request_binding_digest,
    )
    control.reserve_candidate(
        expected_head=first.outcome_head,
        reservation_id="2" * 32,
        cost_budget=first_budget,
        request_binding_digest=first_budget.request_binding_digest,
    )
    control.prepare(
        "stop",
        _authorization(control, "stop", "stop-durable-cap"),
        now=NOW,
    )
    _start_canary(control, "durable-cap-2")
    restarted_state = control.routing_snapshot()
    assert restarted_state.candidate_model_calls == 4
    assert restarted_state.candidate_cost_microusd == 200
    next_epoch_budget = _cost_budget(control)
    with pytest.raises(LedgerError, match="exhausted"):
        control.reserve_candidate(
            expected_head=control.routing_snapshot().outcome_head,
            reservation_id="3" * 32,
            cost_budget=next_epoch_budget,
            request_binding_digest=next_epoch_budget.request_binding_digest,
        )
    rotated_budget_id = _cost_budget(
        control, ramp_budget_id=_digest("e")
    )
    with pytest.raises(LedgerError, match="identity changed"):
        control.reserve_candidate(
            expected_head=control.routing_snapshot().outcome_head,
            reservation_id="4" * 32,
            cost_budget=rotated_budget_id,
            request_binding_digest=rotated_budget_id.request_binding_digest,
        )


def _start_canary(control, suffix):
    prepared = control.prepare(
        "start", _authorization(control, "start", f"auth-start-{suffix}"), now=NOW
    )
    control.complete(
        _completion(control, prepared, "start", f"complete-start-{suffix}"),
        now=NOW,
    )


def test_stop_wins_coordination_lock_before_reservation_deterministically(tmp_path):
    control = _control(tmp_path)
    _start_canary(control, "race")
    before = control.routing_snapshot()
    attempted = threading.Event()
    result = {}

    def reserve():
        attempted.set()
        try:
            control.reserve_candidate(
                expected_head=before.outcome_head, reservation_id="a" * 32
            )
        except Exception as exc:  # asserted below
            result["error"] = exc

    with control.ledger.coordination_lock():
        worker = threading.Thread(target=reserve)
        worker.start()
        assert attempted.wait(1)
        control._prepare_locked(
            "stop", _authorization(control, "stop", "auth-stop-race"), now=NOW
        )
    worker.join(2)
    assert not worker.is_alive()
    assert isinstance(result.get("error"), LedgerError)
    assert control.routing_snapshot().candidate_requests == 0
    assert control.routing_snapshot().phase == "stopped"


def test_restart_canary_epoch_excludes_old_ramp_outcomes(tmp_path):
    control = _control(tmp_path)
    _start_canary(control, "epoch-1")
    first = control.routing_snapshot()
    reserved = control.reserve_candidate(
        expected_head=first.outcome_head, reservation_id="b" * 32
    )
    control.record_candidate_result(
        expected_head=reserved.outcome_head,
        reservation_id="b" * 32,
        ok=False,
        status_code=503,
        latency_ms=1,
        error_kind="candidate_http_or_transport_error",
    )
    control.prepare("stop", _authorization(control, "stop", "auth-stop-epoch"), now=NOW)
    _start_canary(control, "epoch-2")
    restarted = _control(tmp_path)
    state = restarted.routing_snapshot()
    assert state.phase == "canary"
    assert state.candidate_requests == 0
    assert state.consecutive_errors == 0
    epochs = {
        record["event"]["canary_epoch"] for record in restarted.outcome_ledger.read()
    }
    assert len(epochs) == 1
    assert next(iter(epochs)) != restarted._canary_epoch(restarted._records())


@pytest.mark.parametrize("key_role", ["authorization_keys", "completion_keys"])
def test_projection_reverifies_persisted_independent_receipts(tmp_path, key_role):
    control = _control(tmp_path)
    _start_canary(control, key_role)
    setattr(control, key_role, {"wrong": b"x" * 32})
    with pytest.raises(DeploymentControlError, match="signature"):
        control.routing_snapshot()


def test_expired_authorization_cannot_be_consumed_with_backdated_event_time(tmp_path):
    control = _control(tmp_path)
    receipt = _authorization(control, "start", "expired-backdate")
    backdated = replace(
        receipt,
        issued_at=(NOW - timedelta(minutes=10)).isoformat(),
        expires_at=(NOW - timedelta(minutes=1)).isoformat(),
        signature="",
    )
    signature = (
        Ed25519PrivateKey.from_private_bytes(AUTH_KEY)
        .sign(
            b"trustforge.deployment-authorization.v3\x00"
            + canonical_json(backdated.unsigned())
        )
        .hex()
    )
    with pytest.raises(DeploymentControlError, match="not current"):
        control.prepare(
            "start",
            replace(backdated, signature=signature),
            now=NOW - timedelta(minutes=5),
        )


def test_direct_backdated_append_cannot_revive_expired_authorization(tmp_path):
    control = _control(tmp_path)
    receipt = _authorization(control, "start", "direct-expired")
    receipt = replace(
        receipt,
        issued_at=(NOW - timedelta(minutes=10)).isoformat(),
        expires_at=(NOW - timedelta(minutes=1)).isoformat(),
        signature="",
    )
    receipt = replace(
        receipt,
        signature=Ed25519PrivateKey.from_private_bytes(AUTH_KEY)
        .sign(
            b"trustforge.deployment-authorization.v3\x00"
            + canonical_json(receipt.unsigned())
        )
        .hex(),
    )
    transaction = hashlib.sha256(
        b"trustforge.activation-transaction.v1\x00"
        + canonical_json(
            {
                "ledger_id": receipt.ledger_id,
                "action": receipt.action,
                "nonce": receipt.nonce,
            }
        )
    ).hexdigest()
    control.ledger.append(
        {
            "kind": "activation_prepared",
            "transaction_id": transaction,
            "action": "start",
            "desired_phase": "canary",
            "nonce": receipt.nonce,
            "actor": receipt.actor,
            "owner_id": f"deployment-control:{transaction}",
            "evidence_bundle_digest": control.evidence_bundle_digest,
            "active_artifact_digest": control.active.release_digest,
            "candidate_artifact_digest": control.candidate.release_digest,
            "routing_policy_digest": control.policy.policy_digest,
            "at": (NOW - timedelta(minutes=5)).isoformat(),
            "authorization_receipt": asdict(receipt),
        }
    )
    with pytest.raises(DeploymentControlError, match="stale"):
        control.routing_snapshot()


def test_router_snapshot_hot_path_is_read_only(tmp_path):
    control = _control(tmp_path)
    _start_canary(control, "read-only-hot-path")
    before = {
        path.name: (path.stat().st_mtime_ns, path.stat().st_size)
        for path in control.ledger.directory.iterdir()
    }
    for _ in range(20):
        assert control.routing_snapshot().phase == "canary"
    after = {
        path.name: (path.stat().st_mtime_ns, path.stat().st_size)
        for path in control.ledger.directory.iterdir()
    }
    assert after == before
    assert "monotonic-time-floor" not in after


def test_naive_clock_is_rejected_before_timezone_conversion(tmp_path):
    with pytest.raises(DeploymentControlError, match="timezone aware"):
        _control(tmp_path, clock=lambda: NOW.replace(tzinfo=None))


def test_unsigned_checkpoint_time_mutation_self_heals_from_terminal_history(tmp_path):
    control = _control(tmp_path)
    _start_canary(control, "checkpoint-time-mutation")
    payload = json.loads(control._checkpoint_path.read_text())
    payload["floor_at"] = (NOW + timedelta(days=1)).isoformat()
    control._checkpoint_path.write_text(
        json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
    )
    os.chmod(control._checkpoint_path, 0o600)
    assert control.routing_snapshot().candidate_blocked is False
    assert json.loads(control._checkpoint_path.read_text())["floor_at"] == (
        NOW.isoformat()
    )


def test_read_only_router_cannot_heal_corrupt_checkpoint(tmp_path):
    control = _control(tmp_path)
    _start_canary(control, "router-no-heal")
    damaged = b'{"corrupt":true}\n'
    control._checkpoint_path.write_bytes(damaged)
    os.chmod(control._checkpoint_path, 0o600)
    control.ledger._private_key = None
    assert control.routing_snapshot().candidate_blocked is True
    assert control._checkpoint_path.read_bytes() == damaged


def test_operator_rebuilds_missing_checkpoint_from_signed_terminal_history(tmp_path):
    control = _control(tmp_path)
    _start_canary(control, "operator-checkpoint-rebuild")
    terminal = control._records()[-1]
    control._checkpoint_path.unlink()

    rebuilt = control.rebuild_checkpoint()

    assert rebuilt == json.loads(control._checkpoint_path.read_text())
    assert rebuilt["control_sequence"] == terminal["sequence"]
    assert rebuilt["control_head"] == terminal["event_hash"]
    control.ledger._private_key = None
    with pytest.raises(DeploymentControlError, match="operator signing identity"):
        control.rebuild_checkpoint()


def test_checkpoint_rebuild_rejects_signed_but_semantically_invalid_terminal(tmp_path):
    control = _control(tmp_path)
    _start_canary(control, "invalid-terminal-rebuild")
    control.ledger.append(
        {
            "kind": "operator_stop",
            "at": NOW.isoformat(),
            "checkpoint_floor_at": NOW.isoformat(),
        }
    )
    control._checkpoint_path.unlink()

    with pytest.raises(DeploymentControlError, match="authorization is absent"):
        control.rebuild_checkpoint()
    assert not control._checkpoint_path.exists()


def test_checkpoint_rebuild_rejects_terminal_with_invalid_monotonic_floor(tmp_path):
    control = _control(tmp_path)
    _start_canary(control, "invalid-floor-rebuild")
    authorization = _authorization(control, "stop", "invalid-floor-stop")
    control.ledger.append(
        {
            "kind": "operator_stop",
            "nonce": authorization.nonce,
            "actor": authorization.actor,
            "at": NOW.isoformat(),
            "checkpoint_floor_at": (NOW + timedelta(seconds=1)).isoformat(),
            "authorization_receipt": asdict(authorization),
        }
    )
    control._checkpoint_path.unlink()

    with pytest.raises(DeploymentControlError, match="checkpoint floor is invalid"):
        control.rebuild_checkpoint()
    assert not control._checkpoint_path.exists()


def test_checkpoint_rollback_and_tamper_fail_terminal_head_challenge(tmp_path):
    control = _control(tmp_path)
    _start_canary(control, "checkpoint-first")
    old = control._checkpoint_path.read_bytes()
    control.prepare("stop", _authorization(control, "stop", "checkpoint-stop"), now=NOW)
    control._checkpoint_path.write_bytes(old)
    os.chmod(control._checkpoint_path, 0o600)
    assert control.routing_snapshot().candidate_blocked is False
    damaged = bytearray(old)
    damaged[-3] ^= 1
    control._checkpoint_path.write_bytes(damaged)
    os.chmod(control._checkpoint_path, 0o600)
    assert control.routing_snapshot().candidate_blocked is False
    assert (
        json.loads(control._checkpoint_path.read_text())["control_head"]
        == (control._records()[-1]["event_hash"])
    )


def test_concurrent_checkpoint_readers_never_observe_partial_file(tmp_path):
    control = _control(tmp_path)
    _start_canary(control, "checkpoint-concurrency")
    terminal = control._records()[-1]
    start = threading.Barrier(4)
    stop = threading.Event()
    errors = SimpleQueue()

    def writer():
        for _ in range(30):
            if stop.is_set():
                return
            control._write_checkpoint(terminal_record=terminal)

    def reader():
        for _ in range(100):
            if stop.is_set():
                return
            control.routing_snapshot()

    def run(action):
        try:
            start.wait(timeout=30)
            action()
        except BaseException as exc:
            errors.put(exc)

    # Preserve all 30 writes/300 reads with a simultaneous start. Worker errors
    # must fail the test, including writer errors. Daemon workers are confined to
    # this test's private control/tmp_path and cannot hold the isolated pytest
    # process open if the deadlock assertion fires.
    workers = [threading.Thread(target=run, args=(writer,), daemon=True)] + [
        threading.Thread(target=run, args=(reader,), daemon=True) for _ in range(3)
    ]
    for worker in workers:
        worker.start()
    deadline = time.monotonic() + 30
    try:
        for worker in workers:
            worker.join(max(0, deadline - time.monotonic()))
        assert not any(worker.is_alive() for worker in workers), "checkpoint workers stalled"
        if not errors.empty():
            raise errors.get()
    finally:
        stop.set()


def test_clock_rollback_blocks_b_and_start_but_status_remains_available(tmp_path):
    observed = [NOW]
    control = _control(tmp_path, clock=lambda: observed[0])
    _start_canary(control, "clock-checkpoint")
    observed[0] = NOW - timedelta(minutes=2)
    restarted = _control(tmp_path, clock=lambda: observed[0])
    assert restarted.routing_snapshot().phase == "canary"
    assert restarted.routing_snapshot().candidate_blocked is True
    receipt = _authorization(restarted, "start", "clock-rollback-start")
    with pytest.raises(DeploymentControlError, match="stale|clock rolled back"):
        restarted.prepare("start", receipt, now=observed[0])
    stop_receipt = _authorization(restarted, "stop", "clock-rollback-stop")
    stop_receipt = replace(
        stop_receipt,
        issued_at=(NOW - timedelta(minutes=3)).isoformat(),
        signature="",
    )
    stop_receipt = replace(
        stop_receipt,
        signature=Ed25519PrivateKey.from_private_bytes(AUTH_KEY)
        .sign(
            b"trustforge.deployment-authorization.v3\x00"
            + canonical_json(stop_receipt.unsigned())
        )
        .hex(),
    )
    restarted.prepare("stop", stop_receipt, now=observed[0])
    assert restarted.routing_snapshot().phase == "stopped"
    assert restarted.routing_snapshot().candidate_blocked is True


def test_rollback_completion_older_than_authorization_preserves_signed_floor(
    tmp_path,
):
    control = _control(tmp_path)
    _start_canary(control, "floor-before-rollback")
    control.prepare("stop", _authorization(control, "stop", "floor-stop"), now=NOW)
    prior_floor = control._records()[-1]["event"]["checkpoint_floor_at"]
    prepared = control.prepare(
        "rollback-a",
        _authorization(control, "rollback-a", "floor-rollback"),
        now=NOW,
    )
    completion = _completion(control, prepared, "rollback-a", "floor-rollback-complete")
    completion = replace(
        completion,
        verified_at=(NOW - timedelta(minutes=5)).isoformat(),
        signature="",
    )
    completion = replace(
        completion,
        signature=Ed25519PrivateKey.from_private_bytes(COMPLETE_KEY)
        .sign(
            b"trustforge.activation-completion.v1\x00"
            + canonical_json(completion.unsigned())
        )
        .hex(),
    )
    control.complete(completion, now=NOW)
    assert control._records()[-1]["event"]["checkpoint_floor_at"] == prior_floor
    assert (
        json.loads(control._checkpoint_path.read_text())["control_head"]
        == (control._records()[-1]["event_hash"])
    )


def test_projection_rejects_failed_receipt_as_completed_event(tmp_path):
    control = _control(tmp_path)
    prepared = control.prepare(
        "start", _authorization(control, "start", "failed-kind"), now=NOW
    )
    receipt = _completion(
        control,
        prepared,
        "start",
        "failed-kind-complete",
        status="failed",
    )
    control.ledger.append(
        {
            "kind": "activation_completed",
            "transaction_id": receipt.transaction_id,
            "action": receipt.action,
            "prepared_event_hash": receipt.prepared_event_hash,
            "pointer_active_digest": receipt.pointer_active_digest,
            "observed_manifest_digest": receipt.observed_manifest_digest,
            "activation_receipt_digest": "sha256:"
            + hashlib.sha256(
                canonical_json(receipt.unsigned() | {"signature": receipt.signature})
            ).hexdigest(),
            "nonce": receipt.nonce,
            "actor": receipt.actor,
            "at": NOW.isoformat(),
            "checkpoint_floor_at": NOW.isoformat(),
            "completion_receipt": asdict(receipt),
        }
    )
    with pytest.raises(DeploymentControlError, match="semantics mismatch"):
        control.routing_snapshot()


def test_projection_rejects_tampered_prepared_semantic_metadata(tmp_path):
    control = _control(tmp_path)
    receipt = _authorization(control, "start", "tampered-metadata")
    transaction = hashlib.sha256(
        b"trustforge.activation-transaction.v1\x00"
        + canonical_json(
            {
                "ledger_id": receipt.ledger_id,
                "action": receipt.action,
                "nonce": receipt.nonce,
            }
        )
    ).hexdigest()
    control.ledger.append(
        {
            "kind": "activation_prepared",
            "transaction_id": transaction,
            "action": "start",
            "desired_phase": "promoted",
            "nonce": receipt.nonce,
            "actor": receipt.actor,
            "owner_id": f"deployment-control:{transaction}",
            "evidence_bundle_digest": control.evidence_bundle_digest,
            "active_artifact_digest": control.active.release_digest,
            "candidate_artifact_digest": control.candidate.release_digest,
            "routing_policy_digest": control.policy.policy_digest,
            "at": NOW.isoformat(),
            "authorization_receipt": asdict(receipt),
        }
    )
    with pytest.raises(DeploymentControlError, match="semantics mismatch"):
        control.routing_snapshot()


def test_emergency_stop_retries_outcome_contention(tmp_path, monkeypatch):
    control = _control(tmp_path)
    _start_canary(control, "contention")
    original = control.outcome_ledger.append
    attempts = 0

    def contend(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts < 4:
            raise LedgerError("simulated contention")
        return original(*args, **kwargs)

    monkeypatch.setattr(control.outcome_ledger, "append", contend)
    control.emergency_stop(
        ledger_id=control.routing_snapshot().ledger_id,
        reason="candidate_outcome_unrecordable",
    )
    assert attempts == 4
    assert control.routing_snapshot().phase == "stopped"


def test_restart_allows_a_second_epoch_scoped_emergency_stop(tmp_path):
    control = _control(tmp_path)
    _start_canary(control, "emergency-1")
    control.emergency_stop(
        ledger_id=control.routing_snapshot().ledger_id,
        reason="candidate_outcome_unrecordable",
    )
    prepared = control.prepare(
        "rollback-a",
        _authorization(control, "rollback-a", "rollback-after-emergency"),
        now=NOW,
    )
    control.complete(
        _completion(control, prepared, "rollback-a", "rollback-complete"),
        now=NOW,
    )
    _start_canary(control, "emergency-2")
    control.emergency_stop(
        ledger_id=control.routing_snapshot().ledger_id,
        reason="candidate_outcome_unrecordable",
    )
    emergency = [
        item["event"]
        for item in control.outcome_ledger.read()
        if item["event"]["kind"] == "router_emergency_stop"
    ]
    assert len(emergency) == 2
    assert emergency[0]["nonce"] != emergency[1]["nonce"]


def test_candidate_connection_rechecks_stop_before_network_start(tmp_path):
    control = _control(tmp_path)
    _start_canary(control, "concurrent-stop")
    state = control.routing_snapshot()
    reservation_id = "d" * 32
    control.reserve_candidate(
        expected_head=state.outcome_head,
        reservation_id=reservation_id,
    )
    control.prepare(
        "stop",
        _authorization(control, "stop", "stop-before-network"),
        now=NOW,
    )
    network_started = False
    with pytest.raises(LedgerError, match="stale"):
        with control.candidate_connection(
            endpoint=control.candidate,
            reservation_id=reservation_id,
            connect_timeout=0.1,
        ):
            network_started = True
    assert network_started is False


def test_connect_handoff_orders_stop_and_does_not_lock_hanging_response(
    tmp_path, monkeypatch
):
    control = _control(tmp_path)
    _start_canary(control, "hanging-b")
    state = control.routing_snapshot()
    reservation_id = "e" * 32
    control.reserve_candidate(
        expected_head=state.outcome_head, reservation_id=reservation_id
    )
    epoch = control._canary_epoch(control._records())
    assert epoch is not None
    connect_entered = threading.Event()
    allow_connect = threading.Event()
    connected = threading.Event()
    release_hang = threading.Event()
    stop_done = threading.Event()
    progress = threading.Condition()
    errors = SimpleQueue()

    def signal(event):
        with progress:
            event.set()
            progress.notify_all()

    def wait_event(event):
        with progress:
            reached = progress.wait_for(
                lambda: event.is_set() or not errors.empty(), timeout=30
            )
            if not errors.empty():
                raise errors.get()
            assert reached and event.is_set(), "handoff worker stalled"

    class BoundedSocket:
        def setblocking(self, _enabled):
            return None

        def connect_ex(self, _address):
            signal(connect_entered)
            assert allow_connect.wait(30)
            return 0

        def settimeout(self, _timeout):
            return None

        def close(self):
            return None

    monkeypatch.setattr(
        "trustforge.deployment_control.socket.socket",
        lambda *_args: BoundedSocket(),
    )

    def hanging_candidate():
        with control.candidate_connection(
            endpoint=control.candidate,
            reservation_id=reservation_id,
            connect_timeout=0.1,
        ):
            signal(connected)
            assert release_hang.wait(30)

    def stop():
        control.prepare(
            "stop",
            _authorization(control, "stop", "stop-hanging-b"),
            now=NOW,
        )
        signal(stop_done)

    def observe(action):
        try:
            action()
        except BaseException as exc:
            with progress:
                errors.put(exc)
                progress.notify_all()

    worker = threading.Thread(target=observe, args=(hanging_candidate,), daemon=True)
    stopper = threading.Thread(target=observe, args=(stop,), daemon=True)
    worker.start()
    try:
        wait_event(connect_entered)
        stopper.start()
        assert not stop_done.wait(0.05)
        allow_connect.set()
        wait_event(connected)
        # Keep the response blocked while checking stop's lock handoff,
        # rather than relying on a 500ms host scheduling assumption.
        wait_event(stop_done)
        assert worker.is_alive()
        assert control.ledger.epoch_stopped(
            ledger_id=control._records()[0]["ledger_id"], canary_epoch=epoch
        )
    finally:
        allow_connect.set()
        release_hang.set()
        worker.join(30)
        if stopper.ident is not None:
            stopper.join(30)
    assert not worker.is_alive()
    assert not stopper.is_alive()
    if not errors.empty():
        raise errors.get()


def test_candidate_connect_uses_hard_nonblocking_select_deadline(tmp_path, monkeypatch):
    control = _control(tmp_path)
    _start_canary(control, "connect-deadline")
    state = control.routing_snapshot()
    reservation_id = "f" * 32
    control.reserve_candidate(
        expected_head=state.outcome_head, reservation_id=reservation_id
    )

    class StalledSocket:
        def setblocking(self, _enabled):
            return None

        def connect_ex(self, _address):
            return errno.EINPROGRESS

        def close(self):
            return None

    monkeypatch.setattr(
        "trustforge.deployment_control.socket.socket",
        lambda *_args: StalledSocket(),
    )
    observed_timeout = []

    def deadline_select(_read, _write, _errors, timeout):
        observed_timeout.append(timeout)
        return [], [], []

    monkeypatch.setattr("trustforge.deployment_control.select.select", deadline_select)
    with pytest.raises(TimeoutError, match="deadline"):
        with control.candidate_connection(
            endpoint=control.candidate,
            reservation_id=reservation_id,
            connect_timeout=0.2,
        ):
            pytest.fail("stalled connect cannot yield")
    assert observed_timeout == [0.2]


def test_latch_first_stop_crash_is_idempotently_reconciled(tmp_path, monkeypatch):
    control = _control(tmp_path)
    _start_canary(control, "latch-crash")
    receipt = _authorization(control, "stop", "latch-crash-stop")
    original = control.ledger.append
    failed = False

    def crash_once(event, **kwargs):
        nonlocal failed
        if event.get("kind") == "operator_stop" and not failed:
            failed = True
            raise OSError("simulated terminal publication crash")
        return original(event, **kwargs)

    monkeypatch.setattr(control.ledger, "append", crash_once)
    with pytest.raises(OSError, match="publication"):
        control.prepare("stop", receipt, now=NOW)
    assert control.routing_snapshot().phase == "stopped"
    result = control.prepare("stop", receipt, now=NOW)
    assert result["event"]["kind"] == "operator_stop"
    assert control._checkpoint_path.exists()
    assert control.routing_snapshot().candidate_blocked is False


def test_checkpoint_publication_failure_never_wedges_emergency_control(
    tmp_path, monkeypatch
):
    control = _control(tmp_path)
    prepared = control.prepare(
        "start",
        _authorization(control, "start", "checkpoint-publish-fail"),
        now=NOW,
    )
    monkeypatch.setattr(
        control,
        "_write_checkpoint",
        lambda **_kwargs: (_ for _ in ()).throw(OSError("disk unavailable")),
    )
    control.complete(
        _completion(control, prepared, "start", "checkpoint-fail-complete"),
        now=NOW,
    )
    state = control.routing_snapshot()
    assert state.phase == "canary"
    assert state.candidate_blocked is True
    control.prepare(
        "stop",
        _authorization(control, "stop", "checkpoint-fail-stop"),
        now=NOW,
    )
    assert control.routing_snapshot().phase == "stopped"
    rollback = control.prepare(
        "rollback-a",
        _authorization(control, "rollback-a", "checkpoint-fail-rollback"),
        now=NOW,
    )
    control.complete(
        _completion(control, rollback, "rollback-a", "checkpoint-fail-reconcile"),
        now=NOW,
    )
    assert control.routing_snapshot().phase == "disabled"
