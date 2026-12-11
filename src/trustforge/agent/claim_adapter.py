"""App-owned pre-kernel input adapter (Extraction Gate 4, #1442).

Step 1 claim extraction and stance-classifier wiring stay in the TrustForge
application layer (Phase 3 / #1447 decision: ``classify_stance`` is a product
concern, not a generic kit port).  Orchestration modules import these helpers
from this adapter instead of reaching into ``trustforge.trust.scoring``
internals; core judgment itself is entered exclusively via
``trustforge_core.run_kernel()`` through ``authoritative_kernel_mapper``.
"""

from __future__ import annotations

from typing import Callable

from ..ingestion.base import Document
from ..trust.scoring import (
    DEFAULT_STANCE_PAIR_BUDGET,
    KIND_REPUTATION,
    Claim,
    ScoredClaim,
    TrustedBrief,
)
from ..trust.scoring import build_stance_fn as _build_stance_fn
from ..trust.scoring import extract_claims as _extract_claims

__all__ = [
    "DEFAULT_STANCE_PAIR_BUDGET",
    "KIND_REPUTATION",
    "Claim",
    "ScoredClaim",
    "TrustedBrief",
    "build_stance_fn",
    "extract_claims",
]


def extract_claims(docs: list[Document]) -> list[Claim]:
    """Extract sentence-level application claims before kernel normalization."""
    return _extract_claims(docs)


def build_stance_fn(
    stance_client=None,
    stance_pair_budget: int = DEFAULT_STANCE_PAIR_BUDGET,
    stance_remaining_time_fn: Callable[[], float] | None = None,
) -> Callable[[str, str], str] | None:
    """Build the budgeted, cache-backed app stance resolver injected pre-kernel."""
    return _build_stance_fn(
        stance_client=stance_client,
        stance_pair_budget=stance_pair_budget,
        stance_remaining_time_fn=stance_remaining_time_fn,
    )
