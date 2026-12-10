"""通用配額保留／結算與定價介面（無 domain type；定價表由 app 注入）。"""
from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol, runtime_checkable


@runtime_checkable
class BudgetGuard(Protocol):
    """預算保留與結算（金額以最小單位整數表示，無幣別 domain 假設）。"""

    def reserve(self, amount_micros: int) -> str: ...  # 回傳 reservation_id
    def settle(self, reservation_id: str, actual_micros: int) -> None: ...


@runtime_checkable
class PricingAdapter(Protocol):
    """Provider-specific model pricing adapter injected by the application."""

    def estimate_cost_usd(
        self, model_id: str | None, input_tokens: int, output_tokens: int
    ) -> float: ...


QuotaDecision = Literal["reserved", "denied"]


@dataclass(frozen=True)
class QuotaRequest:
    """Generic quota request without product route or model-specific fields."""

    account_id: str
    units: float
    operation: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class QuotaReservation:
    """Opaque reservation handle returned only for approved work."""

    reservation_id: str
    account_id: str
    units: float
    operation: str
    expires_at: float | None = None


@dataclass(frozen=True)
class QuotaReservationResult:
    """Reservation result with fail-closed denial reason."""

    decision: QuotaDecision
    reservation: QuotaReservation | None = None
    reason: str = ""
    remaining_units: float | None = None

    @property
    def allowed(self) -> bool:
        return self.decision == "reserved" and self.reservation is not None


@dataclass(frozen=True)
class PricingRequest:
    """Provider-neutral usage pricing request."""

    provider_id: str
    sku: str
    input_units: float = 0.0
    output_units: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


class UnpricedModelError(ValueError):
    """Raised when a model/SKU has no registered price (fail-closed, never $0)."""


@dataclass(frozen=True)
class PricingQuote:
    """A deterministic provider pricing quote."""

    provider_id: str
    sku: str
    cost_usd: float
    currency: str = "USD"
    source: str = "configured"
    priced: bool = True


@runtime_checkable
class QuotaReservationProvider(Protocol):
    """Generic quota reservation lifecycle.

    Implementations must deny when backend state is uncertain so expensive work
    remains bounded instead of creating a thundering herd.
    """

    provider_id: str

    def reserve(self, request: QuotaRequest, *, now: float | None = None) -> QuotaReservationResult:
        """Reserve quota before doing work."""
        ...

    def commit(self, reservation: QuotaReservation, *, actual_units: float | None = None) -> None:
        """Commit the reservation after successful work."""
        ...

    def release(self, reservation: QuotaReservation, *, reason: str = "") -> None:
        """Release unused quota after failed or cancelled work."""
        ...


@runtime_checkable
class ProviderPricing(Protocol):
    """Generic provider pricing contract."""

    provider_id: str

    def quote(self, request: PricingRequest) -> PricingQuote:
        """Return deterministic cost for the request."""
        ...


class FakeQuotaReservationProvider:
    """Test/local quota provider with bounded in-memory reservations."""

    provider_id = "fake-quota"

    def __init__(self, capacity_units: float, *, fail_uncertain: bool = False) -> None:
        self.capacity_units = capacity_units
        self.fail_uncertain = fail_uncertain
        self.reserved_units = 0.0
        self.reservations: dict[str, QuotaReservation] = {}
        self.committed: list[dict[str, Any]] = []
        self.released: list[dict[str, Any]] = []
        self._counter = 0
        self._lock = threading.Lock()

    def reserve(self, request: QuotaRequest, *, now: float | None = None) -> QuotaReservationResult:
        if self.fail_uncertain:
            return QuotaReservationResult(decision="denied", reason="quota_backend_uncertain")
        if request.units <= 0:
            return QuotaReservationResult(decision="denied", reason="invalid_units")
        with self._lock:
            remaining = self.capacity_units - self.reserved_units
            if request.units > remaining:
                return QuotaReservationResult(
                    decision="denied",
                    reason="quota_exceeded",
                    remaining_units=max(0.0, remaining),
                )
            self._counter += 1
            reservation = QuotaReservation(
                reservation_id=f"reservation-{self._counter}",
                account_id=request.account_id,
                units=request.units,
                operation=request.operation,
                expires_at=None if now is None else now + 300,
            )
            self.reservations[reservation.reservation_id] = reservation
            self.reserved_units += reservation.units
            return QuotaReservationResult(
                decision="reserved",
                reservation=reservation,
                remaining_units=self.capacity_units - self.reserved_units,
            )

    def commit(self, reservation: QuotaReservation, *, actual_units: float | None = None) -> None:
        with self._lock:
            if self.reservations.pop(reservation.reservation_id, None) is None:
                return
            units = reservation.units if actual_units is None else actual_units
            self.reserved_units = max(0.0, self.reserved_units - reservation.units)
            self.committed.append({"reservation_id": reservation.reservation_id, "units": units})

    def release(self, reservation: QuotaReservation, *, reason: str = "") -> None:
        with self._lock:
            if self.reservations.pop(reservation.reservation_id, None) is None:
                return
            self.reserved_units = max(0.0, self.reserved_units - reservation.units)
            self.released.append({"reservation_id": reservation.reservation_id, "reason": reason})


class StaticProviderPricing:
    """Simple deterministic pricing table adapter."""

    provider_id = "static-pricing"

    def __init__(self, prices: dict[tuple[str, str], tuple[float, float]]) -> None:
        self.prices = dict(prices)

    def quote(self, request: PricingRequest) -> PricingQuote:
        key = (request.provider_id, request.sku)
        input_price, output_price = self.prices.get(key, (0.0, 0.0))
        cost = request.input_units * input_price + request.output_units * output_price
        return PricingQuote(
            provider_id=request.provider_id,
            sku=request.sku,
            cost_usd=round(cost, 6),
            priced=key in self.prices,
        )


ReservationState = Literal["reserved", "settled", "released", "uncertain"]


@dataclass(frozen=True)
class MicrosReservation:
    """Integer micro-unit reservation state for strict budget accounting."""

    reservation_id: str
    amount_micros: int
    state: ReservationState = "reserved"
    settled_micros: int | None = None

    def can_settle(self, actual_micros: int) -> bool:
        """Fail-closed settlement rule for active/uncertain reservations."""
        return (
            self.state in {"reserved", "uncertain"}
            and type(actual_micros) is int
            and 0 <= actual_micros <= self.amount_micros
        )


class InMemoryQuotaGuard:
    """Thread-safe in-memory ``BudgetGuard`` with fail-closed reservation lifecycle."""

    def __init__(self, limit_micros: int) -> None:
        if type(limit_micros) is not int or limit_micros < 0:
            raise ValueError("limit_micros must be a non-negative integer")
        self._limit_micros = limit_micros
        self._reservations: dict[str, MicrosReservation] = {}
        self._lock = threading.Lock()

    def _active_micros(self) -> int:
        return sum(
            r.amount_micros if r.state in {"reserved", "uncertain"} else (r.settled_micros or 0)
            for r in self._reservations.values()
            if r.state != "released"
        )

    def reserve(self, amount_micros: int) -> str:
        if type(amount_micros) is not int or amount_micros < 0:
            raise ValueError("amount_micros must be a non-negative integer")
        with self._lock:
            if self._active_micros() + amount_micros > self._limit_micros:
                raise RuntimeError("quota limit exceeded")
            reservation_id = uuid.uuid4().hex
            self._reservations[reservation_id] = MicrosReservation(
                reservation_id=reservation_id, amount_micros=amount_micros
            )
            return reservation_id

    def get(self, reservation_id: str) -> MicrosReservation | None:
        with self._lock:
            return self._reservations.get(reservation_id)

    def settle(self, reservation_id: str, actual_micros: int) -> None:
        with self._lock:
            reservation = self._reservations.get(reservation_id)
            if reservation is None or not reservation.can_settle(actual_micros):
                raise ValueError("invalid quota settlement")
            self._reservations[reservation_id] = replace(
                reservation, state="settled", settled_micros=actual_micros
            )

    def release(self, reservation_id: str) -> None:
        with self._lock:
            reservation = self._reservations.get(reservation_id)
            if reservation is None or reservation.state not in {"reserved", "uncertain"}:
                raise ValueError("only a reserved or uncertain reservation can be released")
            self._reservations[reservation_id] = replace(reservation, state="released")

    def mark_uncertain(self, reservation_id: str) -> None:
        with self._lock:
            reservation = self._reservations.get(reservation_id)
            if reservation is None or reservation.state != "reserved":
                raise ValueError("only an active reservation can be marked uncertain")
            self._reservations[reservation_id] = replace(reservation, state="uncertain")
