"""Provider-free HTTP coordination for formal manual analysis intents."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Callable, Protocol, Sequence

from .formal_run_idempotency import (
    FormalRunIdempotencyStore,
    FormalRunIdentity,
    FormalRunLookup,
    FormalRunReceipt,
    IdempotencyUnavailable,
    TerminalSafeResponse,
    build_identity,
    content_fingerprint,
    normalize_locale,
    parse_idempotency_key,
    request_fingerprint,
)


class FormalProjectionFlow(Protocol):
    def plan_formal_manual(
        self,
        coin: str,
        mode: str,
        question: str,
        *,
        locale: str,
        fresh: bool,
        operation_id: str,
        identity: FormalRunIdentity,
    ) -> dict[str, str | None]: ...

    def enqueue_formal_projection(
        self,
        coin: str,
        mode: str,
        question: str,
        *,
        locale: str,
        job_id: str,
        operation_id: str,
        identity: FormalRunIdentity,
        fencing_token: int,
        pending_authority: bool = False,
    ) -> tuple[str, str]: ...

    def cancel_staged_formal_projection(
        self, *, identity: FormalRunIdentity, operation_id: str
    ) -> None: ...


_SECRET_KEY_ID = re.compile(r"^[A-Za-z][A-Za-z0-9._:-]{0,127}$")


@dataclass(frozen=True)
class FormalRunSecrets:
    caller_secret: bytes
    caller_key_id: str
    idempotency_secret: bytes
    idempotency_key_id: str
    retention_locator_secret: bytes
    fingerprint_secret: bytes
    fingerprint_key_id: str
    content_secret: bytes
    content_key_id: str
    # Rotation overlap is explicit.  The active key remains the first-class
    # field above; previous keys are trusted Secret Manager/env configuration
    # and are never accepted from request input.  Retention scope candidates
    # deliberately may carry a different scope locator (see FormalRunLookup).
    retention_key_id: str = "retention-v1"
    caller_previous: tuple[tuple[str, bytes], ...] = ()
    idempotency_previous: tuple[tuple[str, bytes], ...] = ()
    retention_previous: tuple[tuple[str, bytes], ...] = ()
    fingerprint_previous: tuple[tuple[str, bytes], ...] = ()
    content_previous: tuple[tuple[str, bytes], ...] = ()

    def __post_init__(self) -> None:
        for label, active_id, active_secret, previous in (
            ("caller", self.caller_key_id, self.caller_secret, self.caller_previous),
            (
                "idempotency",
                self.idempotency_key_id,
                self.idempotency_secret,
                self.idempotency_previous,
            ),
            (
                "retention",
                self.retention_key_id,
                self.retention_locator_secret,
                self.retention_previous,
            ),
            (
                "fingerprint",
                self.fingerprint_key_id,
                self.fingerprint_secret,
                self.fingerprint_previous,
            ),
            ("content", self.content_key_id, self.content_secret, self.content_previous),
        ):
            self._validate_keyring(label, active_id, active_secret, previous)

    @staticmethod
    def _validate_keyring(
        label: str,
        active_id: str,
        active_secret: bytes,
        previous: tuple[tuple[str, bytes], ...],
    ) -> None:
        if not isinstance(previous, tuple):
            raise IdempotencyUnavailable(f"{label} previous-key ring is invalid")
        ids: set[str] = set()
        secrets: set[bytes] = set()

        def validate(key_id: str, secret: bytes) -> None:
            if not isinstance(key_id, str) or _SECRET_KEY_ID.fullmatch(key_id) is None:
                raise IdempotencyUnavailable(f"{label} key id is invalid")
            if not isinstance(secret, bytes) or len(secret) < 32:
                raise IdempotencyUnavailable(
                    f"{label} key must contain at least 32 bytes"
                )
            if key_id in ids or secret in secrets:
                raise IdempotencyUnavailable(
                    f"{label} key ring has duplicate ids or secret values"
                )
            ids.add(key_id)
            secrets.add(secret)

        validate(active_id, active_secret)
        for entry in previous:
            if not isinstance(entry, tuple) or len(entry) != 2:
                raise IdempotencyUnavailable(f"{label} previous-key ring is invalid")
            key_id, secret = entry
            validate(key_id, secret)


def _identity_ring(
    *,
    secrets: FormalRunSecrets,
    parsed_key,
    caller_scope: str,
    namespace: str,
) -> tuple[FormalRunIdentity, tuple[FormalRunIdentity, ...]]:
    """Build the active identity plus old-key candidates in deterministic order.

    Candidate identities cover the cartesian product of active/previous
    caller, idempotency and retention keys.  The active identity is always the
    first entry and is used for newly created authority.  All candidates are
    derived from the same trusted caller scope; no request field can add keys
    or scopes.
    """
    caller_keys = (
        (secrets.caller_key_id, secrets.caller_secret),
        *secrets.caller_previous,
    )
    idempotency_keys = (
        (secrets.idempotency_key_id, secrets.idempotency_secret),
        *secrets.idempotency_previous,
    )
    retention_keys = (
        (secrets.retention_key_id, secrets.retention_locator_secret),
        *secrets.retention_previous,
    )
    primary: FormalRunIdentity | None = None
    candidates: list[FormalRunIdentity] = []
    for retention_index, (_retention_id, retention_secret) in enumerate(retention_keys):
        for caller_index, (caller_id, caller_secret) in enumerate(caller_keys):
            for key_index, (idem_id, idem_secret) in enumerate(idempotency_keys):
                identity = build_identity(
                    namespace=namespace,
                    caller_scope=caller_scope,
                    parsed_key=parsed_key,
                    caller_secret=caller_secret,
                    caller_key_id=caller_id,
                    idempotency_secret=idem_secret,
                    idempotency_key_id=idem_id,
                    retention_locator_secret=retention_secret,
                )
                if (retention_index, caller_index, key_index) == (0, 0, 0):
                    primary = identity
                else:
                    candidates.append(identity)
    if primary is None:
        raise IdempotencyUnavailable("formal identity keyring is unavailable")
    return primary, tuple(candidates)


def _fingerprint_ring(
    secrets: FormalRunSecrets,
    *,
    coin: str,
    mode: str,
    question: str,
    locale: str,
    fresh: bool,
):
    entries = (
        (secrets.fingerprint_key_id, secrets.fingerprint_secret),
        *secrets.fingerprint_previous,
    )
    primary = request_fingerprint(
        entries[0][1],
        entries[0][0],
        coin=coin,
        mode=mode,
        question=question,
        locale=locale,
        fresh=fresh,
    )
    candidates = tuple(
        request_fingerprint(
            secret,
            key_id,
            coin=coin,
            mode=mode,
            question=question,
            locale=locale,
            fresh=fresh,
        )
        for key_id, secret in entries[1:]
    )
    return primary, candidates


def _content_ring(
    secrets: FormalRunSecrets,
    *,
    coin: str,
    mode: str,
    question: str,
):
    entries = (
        (secrets.content_key_id, secrets.content_secret),
        *secrets.content_previous,
    )
    primary = content_fingerprint(
        entries[0][1], entries[0][0], coin=coin, mode=mode, question=question
    )
    candidates = tuple(
        content_fingerprint(secret, key_id, coin=coin, mode=mode, question=question)
        for key_id, secret in entries[1:]
    )
    return primary, candidates


@dataclass(frozen=True)
class FormalRunOutcome:
    status: int
    body: dict[str, object]
    replayed: bool = False
    replay_headers: dict[str, str] | None = None


@dataclass(frozen=True)
class FormalBudgetReservation:
    """Opaque reservation identity issued by the budget authority."""

    reservation_id: str
    max_reserved_cost: str

    def __post_init__(self) -> None:
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9._:-]{0,127}", self.reservation_id) is None:
            raise ValueError("invalid budget reservation id")
        try:
            cost = Decimal(self.max_reserved_cost)
        except InvalidOperation as exc:
            raise ValueError("invalid maximum reserved cost") from exc
        if not cost.is_finite() or cost <= 0:
            raise ValueError("invalid maximum reserved cost")


class FormalRunCoordinator:
    """Own the exact-once authority boundary; never invokes a provider."""

    def __init__(
        self,
        *,
        store: FormalRunIdempotencyStore,
        flow: FormalProjectionFlow,
        secrets: FormalRunSecrets,
        reserve_budget: Callable[[str], FormalBudgetReservation | None],
        release_budget: Callable[[FormalBudgetReservation], None],
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        namespace: str = "formal-analysis",
        lease_seconds: int = 30,
    ) -> None:
        self._store = store
        self._flow = flow
        self._secrets = secrets
        self._reserve = reserve_budget
        self._release = release_budget
        self._now = now
        self._namespace = namespace
        self._lease_seconds = lease_seconds

    def submit(
        self,
        *,
        idempotency_keys: str | Sequence[str],
        caller_scope: str,
        coin: str,
        mode: str,
        question: str,
        locale: str | None,
        fresh: bool,
        admit_owner: Callable[[], None] | None = None,
    ) -> FormalRunOutcome:
        if not isinstance(fresh, bool):
            raise ValueError("fresh must be boolean")
        from .analysis_flow import COIN_POOL, QUESTION_TYPES

        if not isinstance(coin, str) or coin.strip().upper() not in COIN_POOL:
            raise ValueError("unsupported coin")
        if not isinstance(mode, str) or mode.strip() not in QUESTION_TYPES:
            raise ValueError("unsupported mode")
        if (
            not isinstance(question, str)
            or not question.strip()
            or len(question.strip()) > 1000
        ):
            raise ValueError("question must contain 1..1000 characters")
        parsed = parse_idempotency_key(idempotency_keys)
        canonical_locale = normalize_locale(locale)
        identity, candidate_identities = _identity_ring(
            secrets=self._secrets,
            parsed_key=parsed,
            caller_scope=caller_scope,
            namespace=self._namespace,
        )
        primary_fingerprint, candidate_fingerprints = _fingerprint_ring(
            self._secrets,
            coin=coin,
            mode=mode,
            question=question,
            locale=canonical_locale,
            fresh=fresh,
        )
        lookup = FormalRunLookup(
            parsed_key=parsed,
            primary_identity=identity,
            primary_fingerprint=primary_fingerprint,
            candidate_identities=candidate_identities,
            candidate_fingerprints=candidate_fingerprints,
        )
        content_primary, content_candidates = _content_ring(
            self._secrets, coin=coin, mode=mode, question=question
        )
        content_scopes = tuple(
            dict.fromkeys(
                candidate.scope_locator
                for candidate in candidate_identities
                if candidate.scope_locator != identity.scope_locator
            )
        )
        now = self._now()
        acquired = self._store.acquire(
            lookup=lookup, now=now, lease_seconds=self._lease_seconds
        )
        def error_body(code: str) -> dict[str, object]:
            return {"ok": False, "data": None, "error": {"code": code}}

        if acquired.kind == "conflict":
            return FormalRunOutcome(
                409, error_body("idempotency_conflict")
            )
        if acquired.kind == "in_progress":
            return FormalRunOutcome(
                409,
                error_body("idempotency_request_in_progress"),
                replay_headers={"Retry-After": "2"},
            )
        if acquired.kind == "key_unavailable":
            return FormalRunOutcome(
                409, error_body("idempotency_key_unavailable")
            )
        if acquired.kind == "terminal_replay":
            terminal = acquired.terminal_response
            if terminal is None:
                raise IdempotencyUnavailable("terminal replay is incomplete")
            return FormalRunOutcome(
                terminal.status,
                terminal.public_body(),
                replayed=True,
                replay_headers=dict(terminal.replay_headers),
            )
        if acquired.kind == "replay":
            if acquired.receipt is None or acquired.authority_identity is None:
                raise IdempotencyUnavailable("receipt replay is incomplete")
            token = self._store.pending_projection_token(
                identity=acquired.authority_identity
            )
            if token is not None:
                self._enqueue(
                    acquired.receipt,
                    acquired.authority_identity,
                    token,
                    coin,
                    mode,
                    question,
                    canonical_locale,
                )
            return FormalRunOutcome(
                202, acquired.receipt.public_body(), replayed=True
            )
        if (
            acquired.kind != "owner"
            or acquired.fencing_token is None
            or acquired.authority_identity is None
        ):
            raise IdempotencyUnavailable("owner acquisition is incomplete")
        if admit_owner is not None:
            try:
                admit_owner()
            except Exception:
                response = TerminalSafeResponse(
                    status=429,
                    code="analysis_rate_limited",
                    schema_version="error/v1",
                    body=error_body("analysis_rate_limited"),
                    replay_headers={"Retry-After": "60"},
                )
                self._store.fail_terminal(
                    identity=acquired.authority_identity,
                    fencing_token=acquired.fencing_token,
                    response=response,
                    now=now,
                    expires_at=now + timedelta(hours=24),
                )
                return FormalRunOutcome(
                    response.status,
                    response.public_body(),
                    replay_headers=dict(response.replay_headers),
                )

        authority = acquired.authority_identity
        operation_id = "op_" + hashlib.sha256(
            (
                f"{authority.namespace}\0{authority.scope_locator}\0"
                f"{authority.key_hmac.key_id}\0{authority.key_hmac.digest}"
            ).encode()
        ).hexdigest()[:32]
        planned = self._flow.plan_formal_manual(
            coin,
            mode,
            question,
            locale=canonical_locale,
            fresh=fresh,
            operation_id=operation_id,
            identity=authority,
        )
        ids = (planned.get("question_id"), planned.get("job_id"), planned.get("result_id"))
        if any(not isinstance(value, str) for value in ids):
            raise IdempotencyUnavailable("formal projection plan is incomplete")
        question_id, job_id, result_id = ids
        receipt = FormalRunReceipt(
            receipt_id="frc_" + hashlib.sha256(operation_id.encode()).hexdigest()[:32],
            question_id=question_id,
            job_id=job_id,
            result_id=result_id,
            state="accepted",
            origin="manual",
            disposition="fresh-created" if fresh else "created",
            locale=canonical_locale,
            created_at=now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        )
        # Persist the local reservation intent before crossing the budget
        # authority boundary.  The reservation id is deterministic from this
        # operation, so a timeout-after-commit can always be strong-read and
        # reconciled after restart.
        self._enqueue(
            receipt,
            authority,
            acquired.fencing_token,
            coin,
            mode,
            question,
            canonical_locale,
            pending_authority=True,
        )
        reserved = self._reserve(operation_id)
        if reserved is None:
            response = TerminalSafeResponse(
                status=429,
                code="analysis_budget_unavailable",
                schema_version="error/v1",
                body=error_body("analysis_budget_unavailable"),
                replay_headers={"Retry-After": "60"},
            )
            self._store.fail_terminal(
                identity=authority,
                fencing_token=acquired.fencing_token,
                response=response,
                now=now,
                expires_at=now + timedelta(hours=24),
            )
            self._flow.cancel_staged_formal_projection(
                identity=authority, operation_id=operation_id
            )
            return FormalRunOutcome(
                response.status,
                response.public_body(),
                replay_headers=dict(response.replay_headers),
            )
        try:
            decided = self._store.bind_with_content_decision(
                identity=authority,
                fencing_token=acquired.fencing_token,
                receipt=receipt,
                operation_id=operation_id,
                content=content_primary,
                content_candidates=content_candidates,
                content_scopes=content_scopes,
                fresh=fresh,
                now=now,
                reservation_id=reserved.reservation_id,
                max_reserved_cost=reserved.max_reserved_cost,
                provider_operation_id="provider_" + operation_id[3:],
                cost_policy_version="cost-v1",
                cost_policy_digest=hashlib.sha256(b"cost-v1").hexdigest(),
            )
        except Exception:
            # The bind transaction may have committed before a timeout.  The
            # reservation therefore remains held for reconciliation; releasing
            # it here would permit budget overspend under unknown outcome.
            raise
        if decided is None:
            self._release(reserved)
            self._flow.cancel_staged_formal_projection(
                identity=authority, operation_id=operation_id
            )
            terminal = TerminalSafeResponse(
                status=409,
                code="relocalization_unavailable",
                schema_version="error/v1",
                body=error_body("relocalization_unavailable"),
                replay_headers={},
            )
            self._store.fail_terminal(
                identity=authority,
                fencing_token=acquired.fencing_token,
                response=terminal,
                now=now,
                expires_at=now + timedelta(hours=24),
            )
            return FormalRunOutcome(409, terminal.public_body())
        if decided.disposition == "reused":
            self._release(reserved)
            self._flow.cancel_staged_formal_projection(
                identity=authority, operation_id=operation_id
            )
        else:
            self._enqueue(
                decided,
                authority,
                acquired.fencing_token,
                coin,
                mode,
                question,
                canonical_locale,
                pending_authority=False,
            )
        return FormalRunOutcome(202, decided.public_body())

    def _enqueue(
        self,
        receipt: FormalRunReceipt,
        identity: FormalRunIdentity,
        fencing_token: int,
        coin: str,
        mode: str,
        question: str,
        locale: str,
        pending_authority: bool = False,
    ) -> None:
        operation_id = "op_" + hashlib.sha256(
            (
                f"{identity.namespace}\0{identity.scope_locator}\0"
                f"{identity.key_hmac.key_id}\0{identity.key_hmac.digest}"
            ).encode()
        ).hexdigest()[:32]
        self._flow.enqueue_formal_projection(
            coin,
            mode,
            question,
            locale=locale,
            job_id=receipt.job_id,
            operation_id=operation_id,
            identity=identity,
            fencing_token=fencing_token,
            pending_authority=pending_authority,
        )
