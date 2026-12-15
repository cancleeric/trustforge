"""PostgreSQL shared budget authority for formal runs (GCP production)."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from .formal_run_coordinator import FormalBudgetReservation
from .formal_run_idempotency import IdempotencyUnavailable
from .formal_run_postgres import (
    FormalPgConnection,
    FormalPgPool,
    redact_postgres_errors,
)

FORMAL_BUDGET_AUTHORITY_LOCK_KEY = 0x5452464255444745

_REQUIRED_TABLES = frozenset({"formal_budget_day", "formal_budget_reservation"})


@redact_postgres_errors(
    "_initialize",
    "reserve",
    "release",
    "lookup",
    "mark_uncertain",
    "settle",
)
class PostgresFormalBudgetAuthority:
    """Shared token authority using the PostgreSQL formal-run database."""

    def __init__(self, *, pool: FormalPgPool, environment: str = "production") -> None:
        if environment not in {"test", "development", "production", "prod"}:
            raise IdempotencyUnavailable(
                "unsupported PostgreSQL budget environment"
            )
        self._pool = pool
        self._environment = environment
        self._initialize()

    def _initialize(self) -> None:
        with self._pool.connect() as db:
            for table in sorted(_REQUIRED_TABLES):
                row = db.execute(
                    "SELECT to_regclass(?) AS relation", (table,)
                ).fetchone()
                if row is None or row["relation"] is None:
                    raise IdempotencyUnavailable(
                        "formal-run PostgreSQL budget schema is not migrated"
                    )

    def _begin_write(self, db: FormalPgConnection) -> None:
        db.execute(
            "SELECT pg_advisory_xact_lock(?)",
            (FORMAL_BUDGET_AUTHORITY_LOCK_KEY,),
        )

    def reserve(
        self, *, reservation_id: str, spent: Decimal, cost: Decimal, cap: Decimal, now: datetime
    ) -> FormalBudgetReservation | None:
        if now.tzinfo is None or any(
            not value.is_finite() for value in (spent, cost, cap)
        ):
            raise IdempotencyUnavailable("trusted budget inputs unavailable")
        if cost <= 0 or cap <= 0:
            return None
        candidate = FormalBudgetReservation(reservation_id, str(cost))
        day = now.astimezone(timezone.utc).date().isoformat()
        with self._pool.connect() as db:
            self._begin_write(db)
            existing = db.execute(
                """SELECT amount,state FROM formal_budget_reservation
                   WHERE reservation_id=?""",
                (reservation_id,),
            ).fetchone()
            if existing is not None:
                db.commit()
                if (
                    str(existing["amount"]) == str(cost)
                    and str(existing["state"]) == "reserved"
                ):
                    return candidate
                return None
            row = db.execute(
                "SELECT reserved_total,spent_total FROM formal_budget_day WHERE day=?",
                (day,),
            ).fetchone()
            reserved = Decimal(str(row["reserved_total"])) if row else Decimal("0")
            settled = Decimal(str(row["spent_total"])) if row else Decimal("0")
            if spent + settled + reserved + cost > cap:
                db.commit()
                return None
            db.execute(
                """INSERT INTO formal_budget_day(day,reserved_total,spent_total)
                   VALUES(?,?,?)
                   ON CONFLICT(day) DO UPDATE SET
                     reserved_total=excluded.reserved_total,
                     spent_total=excluded.spent_total""",
                (day, str(reserved + cost), str(settled)),
            )
            db.execute(
                """INSERT INTO formal_budget_reservation
                   (reservation_id,day,amount,state) VALUES(?,?,?,'reserved')""",
                (reservation_id, day, str(cost)),
            )
            db.commit()
        return candidate

    def release(self, reservation: FormalBudgetReservation) -> bool:
        with self._pool.connect() as db:
            self._begin_write(db)
            row = db.execute(
                """SELECT day,amount,state FROM formal_budget_reservation
                   WHERE reservation_id=?""",
                (reservation.reservation_id,),
            ).fetchone()
            if row is None or str(row["state"]) in {"released", "settled"}:
                db.commit()
                return False
            amount = str(row["amount"])
            state = str(row["state"])
            if state not in {"reserved", "reserved_uncertain"} or amount != reservation.max_reserved_cost:
                raise IdempotencyUnavailable("budget reservation amount mismatch")
            total_row = db.execute(
                "SELECT reserved_total FROM formal_budget_day WHERE day=?",
                (row["day"],),
            ).fetchone()
            if total_row is None or Decimal(str(total_row["reserved_total"])) < Decimal(amount):
                raise IdempotencyUnavailable("budget counter is inconsistent")
            token_cas = db.execute(
                """UPDATE formal_budget_reservation SET state='released'
                   WHERE reservation_id=? AND state IN ('reserved','reserved_uncertain')""",
                (reservation.reservation_id,),
            )
            if token_cas.rowcount != 1:
                db.rollback()
                return False
            db.execute(
                "UPDATE formal_budget_day SET reserved_total=? WHERE day=?",
                (
                    str(Decimal(str(total_row["reserved_total"])) - Decimal(amount)),
                    row["day"],
                ),
            )
            db.commit()
            return True

    def lookup(self, reservation_id: str) -> FormalBudgetReservation | None:
        with self._pool.connect() as db:
            row = db.execute(
                """SELECT amount,state FROM formal_budget_reservation
                   WHERE reservation_id=?""",
                (reservation_id,),
            ).fetchone()
        if row is None or str(row["state"]) not in {"reserved", "reserved_uncertain"}:
            return None
        return FormalBudgetReservation(reservation_id, str(row["amount"]))

    def mark_uncertain(self, reservation: FormalBudgetReservation) -> bool:
        """Durably retain a token whose provider usage outcome is unknown."""
        with self._pool.connect() as db:
            self._begin_write(db)
            cursor = db.execute(
                """UPDATE formal_budget_reservation SET state='reserved_uncertain'
                   WHERE reservation_id=? AND amount=? AND state='reserved'""",
                (reservation.reservation_id, reservation.max_reserved_cost),
            )
            db.commit()
            return cursor.rowcount == 1

    def settle(self, reservation: FormalBudgetReservation, actual_cost: Decimal) -> bool:
        reserved_maximum = Decimal(reservation.max_reserved_cost)
        if (
            not actual_cost.is_finite()
            or actual_cost < 0
            or actual_cost > reserved_maximum
        ):
            raise IdempotencyUnavailable("actual cost is invalid")
        with self._pool.connect() as db:
            self._begin_write(db)
            row = db.execute(
                """SELECT day,amount,state,actual_cost FROM formal_budget_reservation
                   WHERE reservation_id=?""",
                (reservation.reservation_id,),
            ).fetchone()
            if row is None or str(row["state"]) == "released":
                db.commit()
                return False
            if str(row["state"]) == "settled":
                db.commit()
                return str(row["actual_cost"]) == str(actual_cost)
            amount = str(row["amount"])
            state = str(row["state"])
            if state not in {"reserved", "reserved_uncertain"} or amount != reservation.max_reserved_cost:
                raise IdempotencyUnavailable("budget reservation is inconsistent")
            totals = db.execute(
                """SELECT reserved_total,spent_total FROM formal_budget_day
                   WHERE day=?""",
                (row["day"],),
            ).fetchone()
            if totals is None or Decimal(str(totals["reserved_total"])) < Decimal(amount):
                raise IdempotencyUnavailable("budget counter is inconsistent")
            token_cas = db.execute(
                """UPDATE formal_budget_reservation
                   SET state='settled',actual_cost=?
                   WHERE reservation_id=? AND state IN ('reserved','reserved_uncertain')""",
                (str(actual_cost), reservation.reservation_id),
            )
            if token_cas.rowcount != 1:
                db.rollback()
                return False
            db.execute(
                """UPDATE formal_budget_day SET reserved_total=?,spent_total=?
                   WHERE day=?""",
                (
                    str(Decimal(str(totals["reserved_total"])) - Decimal(amount)),
                    str(Decimal(str(totals["spent_total"])) + actual_cost),
                    row["day"],
                ),
            )
            db.commit()
            return True


__all__ = [
    "FORMAL_BUDGET_AUTHORITY_LOCK_KEY",
    "PostgresFormalBudgetAuthority",
]
