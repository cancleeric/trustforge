"""通用安全／授權／冪等閘門介面（無 domain type）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Mapping, Protocol, runtime_checkable


@runtime_checkable
class AuthorizationGate(Protocol):
    """授權閘門：判斷某 principal 是否可執行某 action。"""

    def authorize(self, principal: str, action: str, scope: Mapping[str, Any]) -> bool: ...


@runtime_checkable
class IdempotencyStore(Protocol):
    """冪等鍵存取（generic key/result）。"""

    def get(self, key: str) -> bytes | None: ...
    def put_if_absent(self, key: str, value: bytes) -> bool: ...


DecisionAction = Literal["allow", "deny"]


@dataclass(frozen=True)
class PolicyRequest:
    """Provider-neutral authorization request.

    This port carries only generic subject/action/resource/context facts. Web,
    API, role, route, and header rules belong in application adapters.
    """

    subject: str
    action: str
    resource: str
    context: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PolicyDecision:
    """Provider-neutral authorization decision."""

    action: DecisionAction
    reason: str
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def allowed(self) -> bool:
        """True when the decision explicitly allows the request."""
        return self.action == "allow"


@runtime_checkable
class SecurityDecisionProvider(Protocol):
    """Minimal provider-neutral authorization/security decision contract."""

    provider_id: str

    def evaluate(self, request: PolicyRequest) -> PolicyDecision:
        """Evaluate one authorization request."""
        ...


_SENSITIVE_POLICY_KEYS = frozenset({
    "api_key",
    "authorization",
    "cookie",
    "credential",
    "credentials",
    "password",
    "secret",
    "session",
    "token",
})


def _redact_policy_value(value: Any) -> Any:
    if isinstance(value, dict):
        return redact_policy_context(value)
    if isinstance(value, list):
        return [_redact_policy_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_policy_value(item) for item in value)
    return value


def redact_policy_context(context: Mapping[Any, Any]) -> dict[str, Any]:
    """Return a copy safe for security-decision logs (subclass- and key-safe)."""
    if not isinstance(context, Mapping):
        return {}
    redacted: dict[str, Any] = {}
    for key, value in context.items():
        if str(key).lower() in _SENSITIVE_POLICY_KEYS:
            redacted[key] = "<redacted>"
        else:
            redacted[key] = _redact_policy_value(value)
    return redacted


def evaluate_security_decision(
    provider: SecurityDecisionProvider,
    request: PolicyRequest,
) -> PolicyDecision:
    """Evaluate a policy adapter with fail-closed error handling."""
    try:
        decision = provider.evaluate(request)
    except Exception as exc:
        return PolicyDecision(
            action="deny",
            reason=f"policy evaluation failed: {type(exc).__name__}",
            details={
                "provider": provider.provider_id,
                "context": redact_policy_context(request.context),
            },
        )

    return PolicyDecision(
        action=decision.action,
        reason=decision.reason,
        details=redact_policy_context(decision.details),
    )
