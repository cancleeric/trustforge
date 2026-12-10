"""Atomic dual-child budget admission and single-authority settlement (#1406).

Split out of :mod:`trustforge.dual_asset_orchestration` to keep modules focused.
All reservations go through TrustForge's existing shared formal authority (or the
legacy local/DynamoDB budget guard when no shared authority is configured).
"""

from __future__ import annotations

import hashlib
import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Literal, Protocol, runtime_checkable

from . import budget_guard

_log = logging.getLogger(__name__)

SettleOutcome = Literal["settled", "settled_with_residual", "released", "uncertain"]


@dataclass(frozen=True)
class ChildBudgetLease:
    reservation_id: str
    token: Any
    shared: bool
    reserved_cost: Decimal


@dataclass(frozen=True)
class DualBudgetAdmission:
    parent_job_id: str
    leases: tuple[ChildBudgetLease, ChildBudgetLease]


@runtime_checkable
class DualAssetAdmissionPort(Protocol):
    """All-or-nothing budget admission for the two formal child analyses."""

    def admit_pair(
        self,
        *,
        parent_job_id: str,
        child_job_ids: tuple[str, str],
        cost_per_child_usd: Decimal,
        attempt_id: str = "",
    ) -> DualBudgetAdmission | None:
        """Admit both children atomically, or return ``None`` with zero held spend."""

    def release_pair(self, admission: DualBudgetAdmission) -> None:
        """Release both leases when execution cannot start."""

    def settle_child(
        self, lease: ChildBudgetLease, *, actual_cost_usd: float | None, usage_uncertain: bool = False
    ) -> SettleOutcome:
        """Settle known spend, retaining any uncertain residual conservatively."""


class BudgetGuardDualAdmission:
    """Default admission adapter wired to TrustForge's existing budget authority.

    - Reserves child A then child B; if B is denied, A is rolled back so neither
      child runs and no partial spend occurs.
    - If B's ``reserve`` raises after an unknown commit outcome, B's deterministic
      reservation ID is marked uncertain for reconciliation before returning.
    - ``actual_cost_usd=None`` never releases shared or legacy capacity.
    - Legacy local reservations cannot express a custom upper bound larger than
      ``request_max_cost_usd()``; such requests fail closed instead of under-reserving.
    """

    def __init__(
        self,
        *,
        authority: Any | None = None,
        cap_fn: Callable[[], float] | None = None,
        spent_fn: Callable[[], float] | None = None,
        cost_fn: Callable[[], float] | None = None,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._authority = authority
        self._cap_fn = cap_fn or budget_guard.daily_cap_usd
        self._spent_fn = spent_fn or budget_guard.daily_nonformal_cost_usd
        self._cost_fn = cost_fn or budget_guard.request_max_cost_usd
        self._now_fn = now_fn

    @staticmethod
    def reservation_id_for(parent_job_id: str, child_job_id: str, attempt_id: str = "") -> str:
        digest = hashlib.sha256(f"{parent_job_id}\0{child_job_id}\0{attempt_id}".encode()).hexdigest()
        return f"br_{digest[:32]}"

    def _shared_authority(self) -> Any | None:
        if self._authority is not None:
            return self._authority
        return budget_guard._formal_shared_budget_authority()

    def _reserve_one(
        self,
        authority: Any | None,
        *,
        reservation_id: str,
        cost: Decimal,
    ) -> ChildBudgetLease | None:
        if authority is not None:
            cap = Decimal(str(self._cap_fn()))
            if cap <= 0 or cost <= 0:
                return None
            token = authority.reserve(
                reservation_id=reservation_id,
                spent=Decimal(str(self._spent_fn())),
                cost=cost,
                cap=cap,
                now=datetime.fromtimestamp(self._now_fn(), tz=timezone.utc),
            )
            return (
                ChildBudgetLease(reservation_id, token, shared=True, reserved_cost=cost)
                if token is not None
                else None
            )
        legacy_cost = Decimal(str(self._cost_fn()))
        if cost > legacy_cost:
            _log.error(
                "[dual_asset] legacy budget path cannot reserve custom cost %s > %s; fail-closed",
                cost,
                legacy_cost,
            )
            return None
        legacy = budget_guard.try_reserve_request_budget(now_fn=self._now_fn)
        return (
            ChildBudgetLease(reservation_id, legacy, shared=False, reserved_cost=legacy_cost)
            if legacy is not None
            else None
        )

    def _mark_uncertain_by_id(
        self, authority: Any | None, reservation_id: str, cost: Decimal
    ) -> None:
        """Reconcile a reservation whose commit outcome is unknown after timeout."""
        try:
            if authority is not None:
                from .formal_run_coordinator import FormalBudgetReservation

                token = FormalBudgetReservation(reservation_id, str(cost))
                if hasattr(authority, "mark_uncertain"):
                    authority.mark_uncertain(token)
                elif hasattr(authority, "lookup"):
                    found = authority.lookup(reservation_id)
                    if found is not None:
                        authority.release(found)
            else:
                # Unknown legacy outcome: retain conservative spend fail-closed.
                budget_guard.record_unledgered_spend(float(cost))
        except Exception:
            _log.exception(
                "[dual_asset] failed to reconcile uncertain reservation %s", reservation_id
            )

    def admit_pair(
        self,
        *,
        parent_job_id: str,
        child_job_ids: tuple[str, str],
        cost_per_child_usd: Decimal,
        attempt_id: str = "",
    ) -> DualBudgetAdmission | None:
        if len(child_job_ids) != 2 or child_job_ids[0] == child_job_ids[1]:
            raise ValueError("dual-asset admission requires two distinct child job IDs")
        if not cost_per_child_usd.is_finite() or cost_per_child_usd <= 0:
            raise ValueError("cost_per_child_usd must be a positive finite amount")
        if budget_guard.atomic_batch_exclusive_enabled():
            return None
        try:
            authority = self._shared_authority()
        except Exception:
            _log.exception("[dual_asset] shared budget authority unavailable; fail-closed")
            return None
        first_id = self.reservation_id_for(parent_job_id, child_job_ids[0], attempt_id)
        second_id = self.reservation_id_for(parent_job_id, child_job_ids[1], attempt_id)
        try:
            first = self._reserve_one(authority, reservation_id=first_id, cost=cost_per_child_usd)
        except Exception:
            self._mark_uncertain_by_id(authority, first_id, cost_per_child_usd)
            return None
        if first is None:
            return None
        try:
            second = self._reserve_one(authority, reservation_id=second_id, cost=cost_per_child_usd)
        except Exception:
            second = None
            self._mark_uncertain_by_id(authority, second_id, cost_per_child_usd)
        if second is None:
            self._release_lease(first)
            return None
        return DualBudgetAdmission(parent_job_id, (first, second))

    def _release_lease(self, lease: ChildBudgetLease) -> None:
        try:
            if lease.shared:
                self._shared_authority().release(lease.token)
            else:
                budget_guard.release_request_budget(lease.token)
        except Exception:
            _log.exception(
                "[dual_asset] failed to release reservation %s", lease.reservation_id
            )

    def release_pair(self, admission: DualBudgetAdmission) -> None:
        for lease in reversed(admission.leases):
            self._release_lease(lease)

    def settle_child(
        self, lease: ChildBudgetLease, *, actual_cost_usd: float | None, usage_uncertain: bool = False
    ) -> SettleOutcome:
        if actual_cost_usd is not None and (
            not math.isfinite(actual_cost_usd) or actual_cost_usd < 0
        ):
            actual_cost_usd = None
        if usage_uncertain and not actual_cost_usd:
            actual_cost_usd = None
        try:
            if actual_cost_usd is None:
                # Uncertain provider outcome: NEVER release capacity blindly.
                if lease.shared:
                    self._shared_authority().mark_uncertain(lease.token)
                elif budget_guard.reservation_is_durable_shared(lease.token):
                    budget_guard.mark_reservation_accounting_uncertain(lease.token)
                else:
                    budget_guard.record_unledgered_spend(float(lease.reserved_cost))
                    if budget_guard.budget_reservation_backend() == "local":
                        budget_guard.release_request_budget(lease.token)
                return "uncertain"

            amount = Decimal(str(round(actual_cost_usd, 6)))
            residual = max(Decimal("0"), lease.reserved_cost - amount) if usage_uncertain else Decimal("0")
            if lease.shared:
                authority = self._shared_authority()
                # With an uncertain residual on a durable shared authority, settle at the
                # conservative upper bound atomically so the residual survives restarts
                # (rather than relying on process-local _UNLEDGERED_SPEND).
                settle_amount = lease.reserved_cost if residual > 0 else amount
                try:
                    ok = authority.settle(lease.token, settle_amount)
                except Exception:
                    ok = False
                if ok is True:
                    if residual > 0:
                        _log.warning(
                            "[dual_asset] conservatively settled %s at upper bound %s (known=%s, residual=%s)",
                            lease.reservation_id, settle_amount, amount, residual,
                        )
                        return "settled_with_residual"
                    return "settled"
                authority.mark_uncertain(lease.token)
                return "uncertain"

            is_dynamo = budget_guard.budget_reservation_backend() == "dynamodb"
            if budget_guard.settle_request_budget(lease.token, actual_cost_usd):
                if residual > 0:
                    if is_dynamo or budget_guard.reservation_is_durable_shared(lease.token):
                        budget_guard.mark_reservation_accounting_uncertain(lease.token)
                        return "uncertain"
                    budget_guard.record_unledgered_spend(float(residual))
                    return "settled_with_residual"
                return "settled"
            if is_dynamo:
                # Never release a shared DynamoDB counter on failed/uncertain settlement.
                budget_guard.record_unledgered_spend(float(lease.reserved_cost))
                budget_guard.mark_reservation_accounting_uncertain(lease.token)
                return "uncertain"
            if residual > 0:
                budget_guard.record_unledgered_spend(float(lease.reserved_cost))
            budget_guard.release_request_budget(lease.token)
            return "released"
        except Exception:
            _log.exception(
                "[dual_asset] budget settlement failed for %s", lease.reservation_id
            )
            return "uncertain"
