"""Backward-compatible re-export of the generic upgrade state machine.

The pure transition rules live in ``agent_platform_kit.upgrade`` (#1447);
application authorization and module catalogs stay in ``trustforge``.
"""
from __future__ import annotations

from agent_platform_kit.upgrade import (
    AUTOMATED_REVIEW_VERDICTS,
    TERMINAL_PROPOSAL_STATES,
    UpgradeTransition,
    activation_transition,
    decision_transition,
    review_transition,
    rollback_transition,
    sandbox_transition,
)

__all__ = [
    "AUTOMATED_REVIEW_VERDICTS",
    "TERMINAL_PROPOSAL_STATES",
    "UpgradeTransition",
    "activation_transition",
    "decision_transition",
    "review_transition",
    "rollback_transition",
    "sandbox_transition",
]
