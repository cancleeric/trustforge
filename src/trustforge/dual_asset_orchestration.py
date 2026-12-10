"""DB-free dual-asset formal comparison orchestration and evidence-bound synthesis (#1406).

The orchestrator executes the authorized ``dual_asset_comparison`` plan compiled by
:mod:`trustforge.analysis_intent`:

1. ``validate_intent`` runs before any side effect; non-dual-asset plans are rejected.
2. Both formal single-asset children are admitted atomically through an injectable
   admission port (default: existing shared/local budget authority).  If either
   child cannot be admitted, the other lease is rolled back and neither child runs.
3. Each child runs through an injectable formal single-asset runner port, preserving
   parent job ID, two distinct child job IDs, real run IDs, execution log IDs, and
   published evidence/claim IDs.
4. Synthesis is evidence-bound: untrusted synthesizer output may only cite published
   claim IDs from the matching side's terminal ``answered`` child run (side, run ID,
   and claim ID are all verified).  LLM output has no authority over connectors,
   URLs, secrets, trust scores, confidence, or evidence eligibility.
5. Missing/failed/insufficient children produce typed ``partial``/``failed`` coverage
   via :func:`evaluate_answer_coverage` — never a fake complete comparison.
6. Replaying the same idempotency intent returns the original parent/children without
   re-executing; a new idempotency intent receives fresh identifiers.

No SQL, DB schema, migration, or production deployment/secret access lives here.
"""

from __future__ import annotations

import dataclasses
import fcntl
import hashlib
import json
import logging
import math
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Protocol, runtime_checkable

from . import budget_guard
from .analysis_intent import (
    AnalysisIntent,
    AnswerCoverage,
    CoverageItem,
    IntentValidationError,
    compile_analysis_intent,
    evaluate_answer_coverage,
    validate_intent,
)
from .execlog import ExecutionLog

_log = logging.getLogger(__name__)

AssetSide = Literal["a", "b"]
ChildStatus = Literal["answered", "insufficient_data", "unsupported", "failed"]
OrchestrationStatus = Literal["complete", "partial", "failed", "unsupported"]

DUAL_ASSET_TEMPLATE = "dual_asset_comparison"
SYNTHESIS_CONFIDENCE_CEILING = 0.80
_MAX_QUESTION_CHARS = 1000
_MAX_CONCLUSION_CHARS = 4000
_MAX_STATEMENT_CHARS = 2000
_MAX_FINDINGS = 16
_MAX_IDEMPOTENCY_KEY_CHARS = 256
_CHILD_STATUSES = frozenset({"answered", "insufficient_data", "unsupported", "failed"})

# Authority-bearing fields an untrusted LLM/synthesizer may never control.
FORBIDDEN_LLM_AUTHORITY_KEYS = frozenset({
    "connector",
    "connectors",
    "source",
    "sources",
    "url",
    "urls",
    "source_url",
    "secret",
    "secrets",
    "api_key",
    "apikey",
    "token",
    "authorization",
    "password",
    "trust",
    "trust_score",
    "trust_scores",
    "confidence",
    "overall_confidence",
    "eligible",
    "evidence_eligible",
    "model",
    "model_id",
})


class DualAssetOrchestrationError(ValueError):
    """Base class for dual-asset orchestration rejections."""


class NonDualAssetPlanError(IntentValidationError, DualAssetOrchestrationError):
    """The intent is valid in general but is not the authorized dual-asset plan."""


class DualAssetIdempotencyConflict(DualAssetOrchestrationError):
    """The same idempotency key was reused with a different request payload."""


class DualAssetInProgressError(DualAssetOrchestrationError):
    """The same idempotency intent is already executing; do not duplicate work."""


class EvidenceBindingError(DualAssetOrchestrationError):
    """A synthesis proposal cites unpublished, cross-side, or mismatched-run evidence."""


# ---------------------------------------------------------------------------
# Child runner port
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PublishedClaim:
    """One evidence/claim pair published by a terminal formal child run."""

    claim_id: str
    evidence_id: str
    side: AssetSide
    run_id: str
    summary: str = ""

    def __post_init__(self) -> None:
        if not self.claim_id or not self.evidence_id or not self.run_id:
            raise ValueError("published claim requires claim_id, evidence_id, and run_id")
        if self.side not in ("a", "b"):
            raise ValueError("published claim side must be 'a' or 'b'")


@dataclass(frozen=True)
class ChildAnalysisRequest:
    parent_job_id: str
    child_job_id: str
    operation_id: str
    side: AssetSide
    asset: str
    question: str
    idempotency_key: str
    time_window: str | None = None
    locale: str = "zh-Hant"


@dataclass(frozen=True)
class ChildAnalysisResult:
    """Terminal output of one formal single-asset child analysis."""

    child_job_id: str
    side: AssetSide
    asset: str
    status: ChildStatus
    run_id: str = ""
    execution_log_id: str = ""
    claims: tuple[PublishedClaim, ...] = ()
    conclusion: str = ""
    reason: str = ""
    actual_cost_usd: float = 0.0
    confidence: float = 0.0
    report: Any = None

    def __post_init__(self) -> None:
        if not self.child_job_id or self.side not in ("a", "b"):
            raise ValueError("child result requires child_job_id and side 'a'/'b'")
        if self.status not in _CHILD_STATUSES:
            raise ValueError(f"invalid child status: {self.status!r}")
        if not math.isfinite(self.actual_cost_usd) or self.actual_cost_usd < 0:
            raise ValueError("actual_cost_usd must be a non-negative finite number")
        if not math.isfinite(self.confidence) or not 0.0 <= self.confidence <= 1.0:
            raise ValueError("child confidence must be between 0 and 1")
        if (self.status != "failed" or self.claims) and (
            not self.run_id or not self.execution_log_id
        ):
            raise ValueError("non-failed child result requires run_id and execution_log_id")
        seen: set[str] = set()
        for claim in self.claims:
            if claim.side != self.side or claim.run_id != self.run_id:
                raise ValueError("child claim side/run_id does not match its child result")
            if claim.claim_id in seen:
                raise ValueError(f"duplicate published claim_id: {claim.claim_id}")
            seen.add(claim.claim_id)

    @property
    def claim_ids(self) -> tuple[str, ...]:
        return tuple(claim.claim_id for claim in self.claims)


@runtime_checkable
class ChildRunnerPort(Protocol):
    """Executes one formal single-asset analysis and returns its terminal result."""

    def run_child(self, request: ChildAnalysisRequest) -> ChildAnalysisResult:
        """Run the formal single-asset analysis for ``request``."""


class PipelineChildRunner:
    """Default DB-free child runner invoking the formal single-asset pipeline.

    Uses ``pipeline.run`` with a per-child ``run_scope_id`` so canonical claim IDs
    and a real Hermes ``ExecutionLog.run_id`` are produced.  Callers running the
    durable formal worker may inject an ``AnalysisFlow``-backed runner instead.
    """

    def __init__(
        self,
        *,
        offline: bool = True,
        data_dir: str | Path | None = None,
        data_mode: str | None = None,
        llm_mode: str | None = None,
    ) -> None:
        self._offline = offline
        self._data_dir = data_dir
        self._data_mode = data_mode
        self._llm_mode = llm_mode

    def run_child(self, request: ChildAnalysisRequest) -> ChildAnalysisResult:
        from .pipeline import run
        from .schema import QuestionType

        report, evidence, log = run(
            request.asset,
            request.question,
            QuestionType.COMPARISON,
            offline=self._offline,
            data_dir=self._data_dir,
            data_mode=self._data_mode,
            llm_mode=self._llm_mode,
            run_scope_id=f"{request.parent_job_id}-{request.side}",
        )
        claims = tuple(
            PublishedClaim(
                claim_id=item.claim_id,
                evidence_id=item.claim_id,
                side=request.side,
                run_id=log.run_id,
                summary=(item.content_reference or "")[:200],
            )
            for item in evidence
            if item.claim_id
        )
        decision = getattr(report, "decision_state", "normal")
        status: ChildStatus = (
            "answered" if claims and decision != "abstain" else "insufficient_data"
        )
        calibrated = getattr(report, "calibrated_confidence", 0.0)
        raw_confidence = getattr(report, "confidence", 0.0)
        confidence = float(calibrated or raw_confidence or 0.0)
        cost = round(
            sum(
                float(event.get("params", {}).get("cost_usd", 0.0) or 0.0)
                for event in log.events
                if event.get("tool") == "llm.cost"
            ),
            6,
        )
        return ChildAnalysisResult(
            child_job_id=request.child_job_id,
            side=request.side,
            asset=request.asset,
            status=status,
            run_id=log.run_id,
            execution_log_id=log.run_id,
            claims=claims,
            conclusion=str(getattr(report, "market_judgment", "") or ""),
            reason="" if status == "answered" else "insufficient_evidence",
            actual_cost_usd=cost,
            confidence=min(max(confidence, 0.0), 1.0),
            report=report,
        )


# ---------------------------------------------------------------------------
# Atomic dual-child budget admission port
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChildBudgetLease:
    reservation_id: str
    token: Any
    shared: bool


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
    ) -> DualBudgetAdmission | None:
        """Admit both children atomically, or return ``None`` with zero held spend."""

    def release_pair(self, admission: DualBudgetAdmission) -> None:
        """Release both leases when execution cannot start."""

    def settle_child(
        self, lease: ChildBudgetLease, *, actual_cost_usd: float | None
    ) -> None:
        """Settle actual child spend, or retain/mark uncertain when unknown."""


class BudgetGuardDualAdmission:
    """Default admission adapter wired to TrustForge's existing budget authority.

    Reserves child A then child B; if B is denied or raises, A is released before
    returning ``None`` so no partial admission or partial spend can occur.
    """

    def __init__(
        self,
        *,
        authority: Any | None = None,
        cap_fn: Callable[[], float] | None = None,
        spent_fn: Callable[[], float] | None = None,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._authority = authority
        self._cap_fn = cap_fn or budget_guard.daily_cap_usd
        self._spent_fn = spent_fn or budget_guard.daily_nonformal_cost_usd
        self._now_fn = now_fn

    @staticmethod
    def reservation_id_for(parent_job_id: str, child_job_id: str) -> str:
        digest = hashlib.sha256(f"{parent_job_id}\0{child_job_id}".encode()).hexdigest()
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
                ChildBudgetLease(reservation_id, token, shared=True)
                if token is not None
                else None
            )
        legacy = budget_guard.try_reserve_request_budget(now_fn=self._now_fn)
        return (
            ChildBudgetLease(reservation_id, legacy, shared=False)
            if legacy is not None
            else None
        )

    def admit_pair(
        self,
        *,
        parent_job_id: str,
        child_job_ids: tuple[str, str],
        cost_per_child_usd: Decimal,
    ) -> DualBudgetAdmission | None:
        if len(child_job_ids) != 2 or child_job_ids[0] == child_job_ids[1]:
            raise ValueError("dual-asset admission requires two distinct child job IDs")
        try:
            authority = self._shared_authority()
        except Exception:
            _log.exception("[dual_asset] shared budget authority unavailable; fail-closed")
            return None
        if budget_guard.atomic_batch_exclusive_enabled():
            return None
        first_id = self.reservation_id_for(parent_job_id, child_job_ids[0])
        second_id = self.reservation_id_for(parent_job_id, child_job_ids[1])
        try:
            first = self._reserve_one(authority, reservation_id=first_id, cost=cost_per_child_usd)
        except Exception:
            _log.exception("[dual_asset] child A budget reservation failed; fail-closed")
            return None
        if first is None:
            return None
        try:
            second = self._reserve_one(authority, reservation_id=second_id, cost=cost_per_child_usd)
        except Exception:
            second = None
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
        self, lease: ChildBudgetLease, *, actual_cost_usd: float | None
    ) -> None:
        try:
            if lease.shared:
                authority = self._shared_authority()
                if actual_cost_usd is None:
                    authority.mark_uncertain(lease.token)
                    return
                try:
                    authority.settle(lease.token, Decimal(str(round(actual_cost_usd, 6))))
                except Exception:
                    # Overrun or inconsistent usage must retain capacity, never fail open.
                    authority.mark_uncertain(lease.token)
                return
            if actual_cost_usd is None:
                budget_guard.mark_reservation_accounting_uncertain(lease.token)
            elif budget_guard.settle_request_budget(lease.token, actual_cost_usd):
                return
            budget_guard.release_request_budget(lease.token)
        except Exception:
            _log.exception(
                "[dual_asset] budget settlement failed for %s", lease.reservation_id
            )


# ---------------------------------------------------------------------------
# Evidence-bound synthesis
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SynthesisClaimView:
    claim_id: str
    evidence_id: str
    side: AssetSide
    run_id: str
    asset: str
    summary: str


@dataclass(frozen=True)
class SynthesisContext:
    parent_job_id: str
    question: str
    asset_a: str
    asset_b: str
    claims_a: tuple[SynthesisClaimView, ...]
    claims_b: tuple[SynthesisClaimView, ...]
    conclusion_a: str
    conclusion_b: str


@dataclass(frozen=True)
class BoundFinding:
    statement: str
    a_claim_ids: tuple[str, ...]
    b_claim_ids: tuple[str, ...]


@dataclass(frozen=True)
class BoundSynthesis:
    """Validated comparison synthesis bound exclusively to published child claims."""

    conclusion: str
    findings: tuple[BoundFinding, ...]
    a_claim_ids: tuple[str, ...]
    b_claim_ids: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    confidence: float
    run_ids: tuple[str, str]

    @property
    def claim_ids(self) -> tuple[str, ...]:
        return self.a_claim_ids + self.b_claim_ids

    def to_dict(self) -> dict[str, Any]:
        return {
            "conclusion": self.conclusion,
            "findings": [dataclasses.asdict(item) for item in self.findings],
            "a_claim_ids": list(self.a_claim_ids),
            "b_claim_ids": list(self.b_claim_ids),
            "claim_ids": list(self.claim_ids),
            "evidence_ids": list(self.evidence_ids),
            "confidence": self.confidence,
            "run_ids": list(self.run_ids),
        }


@runtime_checkable
class SynthesisPort(Protocol):
    """Proposes an untrusted comparison synthesis from published child claims."""

    def propose_synthesis(self, context: SynthesisContext) -> Mapping[str, Any]:
        """Return a raw proposal mapping; the orchestrator validates all citations."""


class DeterministicSynthesisPort:
    """Zero-cost evidence-bound synthesizer used by default and as fail-safe fallback."""

    def propose_synthesis(self, context: SynthesisContext) -> Mapping[str, Any]:
        a_ids = [claim.claim_id for claim in context.claims_a[:4]]
        b_ids = [claim.claim_id for claim in context.claims_b[:4]]
        conclusion = (
            f"{context.asset_a} 單資產正式結論：{context.conclusion_a or '已發布終態報告'}；"
            f"{context.asset_b} 單資產正式結論：{context.conclusion_b or '已發布終態報告'}。"
            "以上比較僅依據雙方終態子分析已發布的證據。"
        )
        return {
            "conclusion": conclusion[:_MAX_CONCLUSION_CHARS],
            "findings": [
                {
                    "statement": (
                        f"依據雙方已發布證據（{context.asset_a} {len(context.claims_a)} 筆、"
                        f"{context.asset_b} {len(context.claims_b)} 筆）進行雙資產對照。"
                    ),
                    "a_claim_ids": a_ids,
                    "b_claim_ids": b_ids,
                }
            ],
        }


class LLMSynthesisAdapter:
    """Adapt an untrusted text/JSON LLM callable to :class:`SynthesisPort`.

    Only the published side-tagged claim IDs and bounded summaries are sent to the
    model.  The returned mapping is treated as untrusted input by
    :func:`bind_synthesis_proposal`.
    """

    def __init__(self, complete: Callable[[str, str], Any]) -> None:
        self._complete = complete

    def propose_synthesis(self, context: SynthesisContext) -> Mapping[str, Any]:
        payload = {
            "asset_a": context.asset_a,
            "asset_b": context.asset_b,
            "claims_a": [dataclasses.asdict(claim) for claim in context.claims_a],
            "claims_b": [dataclasses.asdict(claim) for claim in context.claims_b],
        }
        system = (
            "你是雙資產正式比較綜合器。只能引用輸入中對應側的 claim_id，"
            "輸出 JSON：{\"conclusion\": str, \"findings\": [{\"statement\": str, "
            "\"a_claim_ids\": [str], \"b_claim_ids\": [str]}]}。"
            "不得指定 connector、URL、secret、信任分數或證據資格。"
        )
        raw = self._complete(system, json.dumps(payload, ensure_ascii=False))
        if isinstance(raw, Mapping):
            return raw
        text = getattr(raw, "text", raw)
        if not isinstance(text, str):
            return {}
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return {}
        try:
            parsed = json.loads(text[start : end + 1])
        except (json.JSONDecodeError, ValueError):
            return {}
        return parsed if isinstance(parsed, Mapping) else {}


def dropped_authority_fields(proposal: Mapping[str, Any]) -> tuple[str, ...]:
    """List authority-bearing keys present in untrusted output (for audit logging)."""
    found: set[str] = set()
    for key in proposal:
        if isinstance(key, str) and key.casefold() in FORBIDDEN_LLM_AUTHORITY_KEYS:
            found.add(key)
    findings = proposal.get("findings")
    if isinstance(findings, list):
        for item in findings:
            if isinstance(item, Mapping):
                for key in item:
                    if isinstance(key, str) and key.casefold() in FORBIDDEN_LLM_AUTHORITY_KEYS:
                        found.add(key)
    return tuple(sorted(found))


def _dedupe(values: list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(values))


def _validate_citations(
    raw_ids: Any,
    *,
    side: AssetSide,
    published: Mapping[str, PublishedClaim],
    expected_run_id: str,
) -> tuple[str, ...]:
    if raw_ids is None:
        return ()
    if not isinstance(raw_ids, (list, tuple)) or any(
        not isinstance(item, str) or not item for item in raw_ids
    ):
        raise EvidenceBindingError(f"side {side} claim_ids must be a list of non-empty strings")
    for claim_id in raw_ids:
        claim = published.get(claim_id)
        if claim is None:
            raise EvidenceBindingError(
                f"claim {claim_id!r} is not published by terminal side {side} child result"
            )
        if claim.side != side:
            raise EvidenceBindingError(
                f"claim {claim_id!r} belongs to side {claim.side}, not side {side}"
            )
        if claim.run_id != expected_run_id:
            raise EvidenceBindingError(
                f"claim {claim_id!r} run_id {claim.run_id!r} != {expected_run_id!r}"
            )
    return _dedupe(list(raw_ids))


def bind_synthesis_proposal(
    proposal: Mapping[str, Any],
    *,
    child_a: ChildAnalysisResult,
    child_b: ChildAnalysisResult,
    confidence: float | None = None,
) -> BoundSynthesis:
    """Bind untrusted synthesis output strictly to terminal child A/B publications.

    Raises :class:`EvidenceBindingError` on cross-side citations, unknown claim IDs,
    run-ID mismatches, non-terminal children, or uncited conclusions.  Authority
    fields (connector/URL/secret/trust/confidence/eligibility) are never copied.
    """
    if not isinstance(proposal, Mapping):
        raise EvidenceBindingError("synthesis proposal must be a mapping")
    for side, child in (("a", child_a), ("b", child_b)):
        if child.side != side or child.status != "answered" or not child.claims:
            raise EvidenceBindingError(
                f"side {side} child result is not a terminal answered result with claims"
            )
        if not child.run_id:
            raise EvidenceBindingError(f"side {side} child result has no run_id")
    for key, expected in (("a_run_id", child_a.run_id), ("b_run_id", child_b.run_id)):
        if key in proposal and proposal[key] != expected:
            raise EvidenceBindingError(f"{key} does not match terminal child run_id")

    conclusion = proposal.get("conclusion")
    if not isinstance(conclusion, str) or not conclusion.strip():
        raise EvidenceBindingError("synthesis conclusion must be a non-empty string")
    conclusion = conclusion.strip()
    if len(conclusion) > _MAX_CONCLUSION_CHARS:
        raise EvidenceBindingError("synthesis conclusion exceeds bounded length")

    raw_findings = proposal.get("findings")
    if not isinstance(raw_findings, list) or not 1 <= len(raw_findings) <= _MAX_FINDINGS:
        raise EvidenceBindingError("synthesis findings must contain 1..16 items")

    published_a = {claim.claim_id: claim for claim in child_a.claims}
    published_b = {claim.claim_id: claim for claim in child_b.claims}
    findings: list[BoundFinding] = []
    all_a: list[str] = []
    all_b: list[str] = []
    for item in raw_findings:
        if not isinstance(item, Mapping):
            raise EvidenceBindingError("each synthesis finding must be a mapping")
        statement = item.get("statement")
        if not isinstance(statement, str) or not statement.strip():
            raise EvidenceBindingError("finding statement must be a non-empty string")
        statement = statement.strip()
        if len(statement) > _MAX_STATEMENT_CHARS:
            raise EvidenceBindingError("finding statement exceeds bounded length")
        a_ids = _validate_citations(
            item.get("a_claim_ids", ()),
            side="a",
            published=published_a,
            expected_run_id=child_a.run_id,
        )
        b_ids = _validate_citations(
            item.get("b_claim_ids", ()),
            side="b",
            published=published_b,
            expected_run_id=child_b.run_id,
        )
        if not a_ids and not b_ids:
            raise EvidenceBindingError("each finding must cite at least one published claim")
        all_a.extend(a_ids)
        all_b.extend(b_ids)
        findings.append(BoundFinding(statement, a_ids, b_ids))

    a_claim_ids = _dedupe(all_a)
    b_claim_ids = _dedupe(all_b)
    if not a_claim_ids or not b_claim_ids:
        raise EvidenceBindingError("dual-asset synthesis must cite both side A and side B claims")

    evidence_ids = tuple(
        dict.fromkeys(
            [published_a[claim_id].evidence_id for claim_id in a_claim_ids]
            + [published_b[claim_id].evidence_id for claim_id in b_claim_ids]
        )
    )
    effective_confidence = (
        min(child_a.confidence, child_b.confidence, SYNTHESIS_CONFIDENCE_CEILING)
        if confidence is None
        else confidence
    )
    if not math.isfinite(effective_confidence) or not 0.0 <= effective_confidence <= 1.0:
        raise EvidenceBindingError("synthesis confidence must be between 0 and 1")
    return BoundSynthesis(
        conclusion=conclusion,
        findings=tuple(findings),
        a_claim_ids=a_claim_ids,
        b_claim_ids=b_claim_ids,
        evidence_ids=evidence_ids,
        confidence=min(effective_confidence, SYNTHESIS_CONFIDENCE_CEILING),
        run_ids=(child_a.run_id, child_b.run_id),
    )


def _synthesis_context(
    parent_job_id: str,
    question: str,
    child_a: ChildAnalysisResult,
    child_b: ChildAnalysisResult,
) -> SynthesisContext:
    def views(child: ChildAnalysisResult) -> tuple[SynthesisClaimView, ...]:
        return tuple(
            SynthesisClaimView(
                claim_id=claim.claim_id,
                evidence_id=claim.evidence_id,
                side=claim.side,
                run_id=claim.run_id,
                asset=child.asset,
                summary=claim.summary,
            )
            for claim in child.claims
        )

    return SynthesisContext(
        parent_job_id=parent_job_id,
        question=question,
        asset_a=child_a.asset,
        asset_b=child_b.asset,
        claims_a=views(child_a),
        claims_b=views(child_b),
        conclusion_a=child_a.conclusion,
        conclusion_b=child_b.conclusion,
    )


# ---------------------------------------------------------------------------
# Result & idempotency store
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DualAssetComparisonResult:
    parent_job_id: str
    child_job_ids: tuple[str, str]
    run_ids: tuple[str, ...]
    execution_log_id: str
    child_execution_log_ids: Mapping[str, str]
    status: OrchestrationStatus
    coverage: AnswerCoverage
    children: tuple[ChildAnalysisResult | None, ChildAnalysisResult | None]
    synthesis: BoundSynthesis | None = None
    replayed: bool = False
    log: ExecutionLog | None = field(default=None, compare=False, repr=False)

    @property
    def is_complete(self) -> bool:
        return self.status == "complete"

    def to_dict(self) -> dict[str, Any]:
        def child_dict(child: ChildAnalysisResult | None) -> dict[str, Any] | None:
            if child is None:
                return None
            report = child.report
            if report is not None and not isinstance(report, Mapping):
                report = dataclasses.asdict(report) if dataclasses.is_dataclass(report) else None
            return {
                "child_job_id": child.child_job_id,
                "side": child.side,
                "asset": child.asset,
                "status": child.status,
                "run_id": child.run_id,
                "execution_log_id": child.execution_log_id,
                "claims": [dataclasses.asdict(claim) for claim in child.claims],
                "conclusion": child.conclusion,
                "reason": child.reason,
                "actual_cost_usd": child.actual_cost_usd,
                "confidence": child.confidence,
                "report": dict(report) if isinstance(report, Mapping) else None,
            }

        return {
            "parent_job_id": self.parent_job_id,
            "child_job_ids": list(self.child_job_ids),
            "run_ids": list(self.run_ids),
            "execution_log_id": self.execution_log_id,
            "child_execution_log_ids": dict(self.child_execution_log_ids),
            "status": self.status,
            "complete": self.is_complete,
            "replayed": self.replayed,
            "coverage": self.coverage.to_dict(),
            "children": [child_dict(child) for child in self.children],
            "synthesis": self.synthesis.to_dict() if self.synthesis else None,
            "execution_log": list(self.log.events) if self.log is not None else [],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> DualAssetComparisonResult:
        children: list[ChildAnalysisResult | None] = []
        for item in payload.get("children", ()):
            if item is None:
                children.append(None)
            else:
                children.append(
                    ChildAnalysisResult(
                        child_job_id=item["child_job_id"],
                        side=item["side"],
                        asset=item["asset"],
                        status=item["status"],
                        run_id=item.get("run_id", ""),
                        execution_log_id=item.get("execution_log_id", ""),
                        claims=tuple(PublishedClaim(**c) for c in item.get("claims", ())),
                        conclusion=item.get("conclusion", ""),
                        reason=item.get("reason", ""),
                        actual_cost_usd=float(item.get("actual_cost_usd", 0.0)),
                        confidence=float(item.get("confidence", 0.0)),
                        report=item.get("report"),
                    )
                )
        while len(children) < 2:
            children.append(None)
        raw_synthesis = payload.get("synthesis")
        synthesis = (
            BoundSynthesis(
                conclusion=raw_synthesis["conclusion"],
                findings=tuple(
                    BoundFinding(
                        statement=f["statement"],
                        a_claim_ids=tuple(f.get("a_claim_ids", ())),
                        b_claim_ids=tuple(f.get("b_claim_ids", ())),
                    )
                    for f in raw_synthesis.get("findings", ())
                ),
                a_claim_ids=tuple(raw_synthesis.get("a_claim_ids", ())),
                b_claim_ids=tuple(raw_synthesis.get("b_claim_ids", ())),
                evidence_ids=tuple(raw_synthesis.get("evidence_ids", ())),
                confidence=float(raw_synthesis.get("confidence", 0.0)),
                run_ids=tuple(raw_synthesis.get("run_ids", ("", ""))),
            )
            if raw_synthesis
            else None
        )
        raw_coverage = payload.get("coverage", {})
        coverage = AnswerCoverage(
            tuple(
                CoverageItem(
                    deliverable=item["deliverable"],
                    status=item["status"],
                    reason=item.get("reason", ""),
                    evidence_claim_ids=tuple(item.get("evidence_claim_ids", ())),
                )
                for item in raw_coverage.get("items", ())
            )
        )
        return cls(
            parent_job_id=payload["parent_job_id"],
            child_job_ids=tuple(payload["child_job_ids"]),
            run_ids=tuple(payload.get("run_ids", ())),
            execution_log_id=payload["execution_log_id"],
            child_execution_log_ids=dict(payload.get("child_execution_log_ids", {})),
            status=payload["status"],
            coverage=coverage,
            children=(children[0], children[1]),
            synthesis=synthesis,
            replayed=bool(payload.get("replayed", False)),
            log=None,
        )


@dataclass(frozen=True)
class DualAssetIdentity:
    scope_key: str
    parent_job_id: str
    child_job_ids: tuple[str, str]
    request_digest: str


@dataclass(frozen=True)
class IdempotencyDecision:
    kind: Literal["owner", "replay", "in_progress", "conflict"]
    identity: DualAssetIdentity
    result: DualAssetComparisonResult | None = None


@runtime_checkable
class DualAssetIdempotencyStore(Protocol):
    """DB-free idempotency authority for dual-asset comparison intents."""

    def acquire(
        self, *, scope: str, idempotency_key: str, request_digest: str
    ) -> IdempotencyDecision:
        """Acquire ownership, or return replay/in-progress/conflict."""

    def complete(
        self, *, identity: DualAssetIdentity, result: DualAssetComparisonResult
    ) -> None:
        """Persist the terminal result for exact replay."""

    def abort(self, *, identity: DualAssetIdentity) -> None:
        """Release an unfinished owner reservation after an unexpected exception."""


def _scope_key(scope: str, idempotency_key: str) -> str:
    return hashlib.sha256(f"{scope}\0{idempotency_key}".encode()).hexdigest()


def _derive_identity(scope: str, idempotency_key: str, request_digest: str) -> DualAssetIdentity:
    seed = f"trustforge/dual-asset/v1\0{scope}\0{idempotency_key}"
    parent_digest = hashlib.sha256(seed.encode()).hexdigest()
    parent_job_id = f"daj_{parent_digest[:24]}"
    child_a = f"daj_{hashlib.sha256(f'{seed}\0a'.encode()).hexdigest()[:24]}"
    child_b = f"daj_{hashlib.sha256(f'{seed}\0b'.encode()).hexdigest()[:24]}"
    return DualAssetIdentity(
        _scope_key(scope, idempotency_key), parent_job_id, (child_a, child_b), request_digest
    )


class InMemoryDualAssetIdempotencyStore:
    """Thread-safe DB-free idempotency store (default)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[DualAssetIdentity, DualAssetComparisonResult | None]] = {}

    def acquire(
        self, *, scope: str, idempotency_key: str, request_digest: str
    ) -> IdempotencyDecision:
        key = _scope_key(scope, idempotency_key)
        with self._lock:
            existing = self._entries.get(key)
            if existing is None:
                identity = _derive_identity(scope, idempotency_key, request_digest)
                self._entries[key] = (identity, None)
                return IdempotencyDecision("owner", identity)
            identity, result = existing
            if identity.request_digest != request_digest:
                return IdempotencyDecision("conflict", identity)
            if result is not None:
                return IdempotencyDecision("replay", identity, result)
            return IdempotencyDecision("in_progress", identity)

    def complete(
        self, *, identity: DualAssetIdentity, result: DualAssetComparisonResult
    ) -> None:
        with self._lock:
            existing = self._entries.get(identity.scope_key)
            if existing is not None and existing[0] == identity:
                self._entries[identity.scope_key] = (identity, result)

    def abort(self, *, identity: DualAssetIdentity) -> None:
        with self._lock:
            existing = self._entries.get(identity.scope_key)
            if existing is not None and existing[0] == identity and existing[1] is None:
                del self._entries[identity.scope_key]


class JsonDualAssetIdempotencyStore:
    """Single-host JSON + flock idempotency store for restart-safe DB-free replay."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    @property
    def _lock_path(self) -> Path:
        return self._path.with_name(self._path.name + ".lock")

    def _load(self) -> dict[str, Any]:
        if not self._path.exists():
            return {}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write(self, data: Mapping[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self._path.parent), prefix=f".{self._path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False)
            os.replace(tmp_name, self._path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    @staticmethod
    def _identity_from(key: str, raw: Mapping[str, Any]) -> DualAssetIdentity:
        return DualAssetIdentity(
            scope_key=key,
            parent_job_id=raw["parent_job_id"],
            child_job_ids=tuple(raw["child_job_ids"]),
            request_digest=raw["request_digest"],
        )

    def acquire(
        self, *, scope: str, idempotency_key: str, request_digest: str
    ) -> IdempotencyDecision:
        key = _scope_key(scope, idempotency_key)
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._lock_path, "a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                data = self._load()
                entry = data.get(key)
                if entry is None:
                    identity = _derive_identity(scope, idempotency_key, request_digest)
                    data[key] = {
                        "parent_job_id": identity.parent_job_id,
                        "child_job_ids": list(identity.child_job_ids),
                        "request_digest": identity.request_digest,
                        "result": None,
                    }
                    self._write(data)
                    return IdempotencyDecision("owner", identity)
                identity = self._identity_from(key, entry)
                if identity.request_digest != request_digest:
                    return IdempotencyDecision("conflict", identity)
                if entry.get("result") is not None:
                    return IdempotencyDecision(
                        "replay", identity, DualAssetComparisonResult.from_dict(entry["result"])
                    )
                return IdempotencyDecision("in_progress", identity)
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def complete(
        self, *, identity: DualAssetIdentity, result: DualAssetComparisonResult
    ) -> None:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._lock_path, "a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                data = self._load()
                entry = data.get(identity.scope_key)
                if entry is not None and self._identity_from(identity.scope_key, entry) == identity:
                    data[identity.scope_key] = {
                        **entry,
                        "result": replace(result, log=None).to_dict(),
                    }
                    self._write(data)
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def abort(self, *, identity: DualAssetIdentity) -> None:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._lock_path, "a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                data = self._load()
                entry = data.get(identity.scope_key)
                if (
                    entry is not None
                    and self._identity_from(identity.scope_key, entry) == identity
                    and entry.get("result") is None
                ):
                    del data[identity.scope_key]
                    self._write(data)
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def _validate_request_text(
    value: str, *, name: str, max_chars: int, multiline: bool = False
) -> str:
    allowed_controls = {"\n", "\t"} if multiline else set()
    if (
        not isinstance(value, str)
        or not value.strip()
        or (not multiline and value != value.strip())
        or len(value) > max_chars
        or any(
            (ord(char) < 0x20 and char not in allowed_controls) or ord(char) == 0x7F
            for char in value
        )
    ):
        raise ValueError(f"{name} must be 1..{max_chars} printable characters")
    return value


def is_dual_asset_plan(intent: AnalysisIntent) -> bool:
    """Whether ``intent`` is the exact authorized two-child + synthesis plan."""
    return (
        len(intent.assets) == 2
        and intent.assets[0] != intent.assets[1]
        and tuple(operation.id for operation in intent.operations)
        == ("asset_analysis_a", "asset_analysis_b", "comparison_synthesis")
        and tuple(operation.output for operation in intent.operations)
        == ("asset_report_a", "asset_report_b", "comparison_summary")
        and intent.deliverables
        == ("asset_report_a", "asset_report_b", "comparison_summary")
    )


class DualAssetOrchestrator:
    """DB-free orchestrator for formal two-asset comparison plans."""

    def __init__(
        self,
        *,
        child_runner: ChildRunnerPort | None = None,
        admission: DualAssetAdmissionPort | None = None,
        synthesizer: SynthesisPort | None = None,
        idempotency_store: DualAssetIdempotencyStore | None = None,
        cost_per_child_usd: float | Callable[[], float] | None = None,
    ) -> None:
        self._child_runner = child_runner or PipelineChildRunner()
        self._admission = admission or BudgetGuardDualAdmission()
        self._synthesizer = synthesizer or DeterministicSynthesisPort()
        self._idempotency = idempotency_store or InMemoryDualAssetIdempotencyStore()
        self._cost_per_child_usd = cost_per_child_usd

    def _child_cost(self) -> Decimal:
        raw = (
            self._cost_per_child_usd()
            if callable(self._cost_per_child_usd)
            else (
                self._cost_per_child_usd
                if self._cost_per_child_usd is not None
                else budget_guard.request_max_cost_usd()
            )
        )
        cost = Decimal(str(raw))
        if not cost.is_finite() or cost <= 0:
            raise ValueError("cost_per_child_usd must be a positive finite amount")
        return cost

    def compile_and_run(
        self,
        question: str,
        assets: tuple[str, ...] | list[str],
        *,
        idempotency_key: str,
        caller_scope: str = "default",
        locale: str = "zh-Hant",
    ) -> DualAssetComparisonResult:
        """Compile ``question`` then execute only if it yields a dual-asset plan."""
        intent = compile_analysis_intent(question, assets)
        return self.run(
            intent,
            question=question,
            idempotency_key=idempotency_key,
            caller_scope=caller_scope,
            locale=locale,
        )

    def run(
        self,
        intent: AnalysisIntent,
        *,
        question: str,
        idempotency_key: str,
        caller_scope: str = "default",
        locale: str = "zh-Hant",
    ) -> DualAssetComparisonResult:
        """Validate and execute the dual-asset plan with atomic admission and replay."""
        validate_intent(intent)
        if not is_dual_asset_plan(intent):
            raise NonDualAssetPlanError(
                "dual-asset orchestrator only executes the authorized dual_asset_comparison plan"
            )
        _validate_request_text(
            question, name="question", max_chars=_MAX_QUESTION_CHARS, multiline=True
        )
        _validate_request_text(
            idempotency_key, name="idempotency_key", max_chars=_MAX_IDEMPOTENCY_KEY_CHARS
        )
        _validate_request_text(caller_scope, name="caller_scope", max_chars=512)
        _validate_request_text(locale, name="locale", max_chars=32)

        canonical_question = " ".join(question.split())
        request_digest = hashlib.sha256(
            json.dumps(
                {
                    "assets": list(intent.assets),
                    "question": canonical_question,
                    "time_window": intent.time_window,
                    "locale": locale,
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        decision = self._idempotency.acquire(
            scope=caller_scope,
            idempotency_key=idempotency_key,
            request_digest=request_digest,
        )
        if decision.kind == "conflict":
            raise DualAssetIdempotencyConflict("idempotency key already bound to another request")
        if decision.kind == "in_progress":
            raise DualAssetInProgressError("dual-asset comparison is already in progress")
        if decision.kind == "replay":
            if decision.result is None:
                raise DualAssetOrchestrationError("idempotency replay is missing its result")
            return replace(decision.result, replayed=True)

        identity = decision.identity
        try:
            return self._execute_owned(
                intent,
                question=canonical_question,
                idempotency_key=idempotency_key,
                locale=locale,
                identity=identity,
            )
        except BaseException:
            self._idempotency.abort(identity=identity)
            raise

    def _execute_owned(
        self,
        intent: AnalysisIntent,
        *,
        question: str,
        idempotency_key: str,
        locale: str,
        identity: DualAssetIdentity,
    ) -> DualAssetComparisonResult:
        asset_a, asset_b = intent.assets
        child_a_id, child_b_id = identity.child_job_ids
        parent_log = ExecutionLog(run_id=f"hermes-{identity.parent_job_id}")
        parent_log.record(
            "dual_asset.start",
            params={
                "parent_job_id": identity.parent_job_id,
                "child_job_ids": list(identity.child_job_ids),
                "assets": list(intent.assets),
            },
            summary=f"雙資產正式比較開始：{asset_a} vs {asset_b}",
        )

        admission = self._admission.admit_pair(
            parent_job_id=identity.parent_job_id,
            child_job_ids=identity.child_job_ids,
            cost_per_child_usd=self._child_cost(),
        )
        if admission is None or len(admission.leases) != 2:
            if admission is not None:
                self._admission.release_pair(admission)
            parent_log.record(
                "dual_asset.admission.rejected",
                params={"outcome": "failed", "reason": "budget_unavailable"},
                summary="雙子預算未能同時准入，兩個子分析皆未執行",
            )
            results_map = {
                "asset_report_a": {"status": "failed", "reason": "budget_unavailable"},
                "asset_report_b": {"status": "failed", "reason": "budget_unavailable"},
                "comparison_summary": {"status": "failed", "reason": "budget_unavailable"},
            }
            result = self._build_result(
                intent=intent,
                identity=identity,
                parent_log=parent_log,
                children=(None, None),
                synthesis=None,
                results_map=results_map,
            )
            self._idempotency.complete(identity=identity, result=result)
            return result

        lease_by_child = dict(zip(identity.child_job_ids, admission.leases))
        specs = (
            ("asset_analysis_a", "a", asset_a, child_a_id),
            ("asset_analysis_b", "b", asset_b, child_b_id),
        )
        children: list[ChildAnalysisResult | None] = []
        for operation_id, side, asset, child_job_id in specs:
            lease = lease_by_child[child_job_id]
            request = ChildAnalysisRequest(
                parent_job_id=identity.parent_job_id,
                child_job_id=child_job_id,
                operation_id=operation_id,
                side=side,
                asset=asset,
                question=question,
                idempotency_key=f"{idempotency_key}:{side}",
                time_window=intent.time_window,
                locale=locale,
            )
            child: ChildAnalysisResult | None = None
            try:
                child = self._child_runner.run_child(request)
                if child.child_job_id != child_job_id or child.side != side:
                    raise ValueError("child runner returned mismatched job ID or side")
                if (
                    side == "b"
                    and children[0] is not None
                    and child.run_id
                    and child.run_id == children[0].run_id
                ):
                    raise ValueError("child runner returned duplicate run_id across sides")
                self._admission.settle_child(lease, actual_cost_usd=child.actual_cost_usd)
            except Exception as exc:
                self._admission.settle_child(
                    lease,
                    actual_cost_usd=child.actual_cost_usd if child is not None else None,
                )
                parent_log.record(
                    "dual_asset.child.failed",
                    params={
                        "outcome": "failed",
                        "side": side,
                        "child_job_id": child_job_id,
                        "reason": type(exc).__name__,
                    },
                    summary=f"子分析 {side.upper()} 失敗或結果不合法",
                )
                child = ChildAnalysisResult(
                    child_job_id=child_job_id,
                    side=side,
                    asset=asset,
                    status="failed",
                    reason=f"child_execution_error:{type(exc).__name__}",
                )
            else:
                parent_log.record(
                    "dual_asset.child.completed",
                    params={
                        "side": side,
                        "child_job_id": child_job_id,
                        "run_id": child.run_id,
                        "status": child.status,
                    },
                    summary=f"子分析 {side.upper()} 終態：{child.status}",
                )
            children.append(child)

        child_a, child_b = children
        results_map: dict[str, Mapping[str, object]] = {}
        for deliverable, child in (("asset_report_a", child_a), ("asset_report_b", child_b)):
            if child is None:
                results_map[deliverable] = {"status": "failed", "reason": "missing_result"}
            elif child.status == "answered" and not child.claims:
                results_map[deliverable] = {
                    "status": "answered",
                    "reason": "answered_without_evidence",
                    "evidence_claim_ids": (),
                }
            else:
                results_map[deliverable] = {
                    "status": child.status,
                    "reason": child.reason,
                    "evidence_claim_ids": list(child.claim_ids),
                }

        synthesis: BoundSynthesis | None = None
        if (
            child_a is not None
            and child_b is not None
            and child_a.status == "answered"
            and child_b.status == "answered"
            and child_a.claims
            and child_b.claims
        ):
            synthesis = self._run_synthesis(
                parent_log,
                parent_job_id=identity.parent_job_id,
                question=question,
                child_a=child_a,
                child_b=child_b,
            )
            if synthesis is not None:
                results_map["comparison_summary"] = {
                    "status": "answered",
                    "evidence_claim_ids": list(synthesis.claim_ids),
                }
            else:
                results_map["comparison_summary"] = {
                    "status": "failed",
                    "reason": "synthesis_evidence_binding_failed",
                }
        else:
            summary_status = (
                "failed"
                if any(
                    child is None or child.status == "failed"
                    for child in (child_a, child_b)
                )
                else "insufficient_data"
            )
            results_map["comparison_summary"] = {
                "status": summary_status,
                "reason": "child_not_answered",
            }
            parent_log.record(
                "dual_asset.synthesis.skipped",
                params={"reason": "child_not_answered", "status": summary_status},
                summary="子結果未齊備，不產生完整比較宣稱",
            )

        result = self._build_result(
            intent=intent,
            identity=identity,
            parent_log=parent_log,
            children=(child_a, child_b),
            synthesis=synthesis,
            results_map=results_map,
        )
        self._idempotency.complete(identity=identity, result=result)
        return result

    def _run_synthesis(
        self,
        parent_log: ExecutionLog,
        *,
        parent_job_id: str,
        question: str,
        child_a: ChildAnalysisResult,
        child_b: ChildAnalysisResult,
    ) -> BoundSynthesis | None:
        context = _synthesis_context(parent_job_id, question, child_a, child_b)
        proposal: Mapping[str, Any] | None = None
        try:
            proposal = self._synthesizer.propose_synthesis(context)
            dropped = dropped_authority_fields(proposal)
            if dropped:
                parent_log.record(
                    "dual_asset.synthesis.authority_fields_dropped",
                    params={"fields": list(dropped)},
                    summary="已丟棄 LLM 輸出中的非授權欄位（connector/URL/secret/trust 等）",
                )
            bound = bind_synthesis_proposal(proposal, child_a=child_a, child_b=child_b)
        except Exception as exc:
            parent_log.record(
                "dual_asset.synthesis.rejected",
                params={"outcome": "failed", "reason": type(exc).__name__},
                summary=f"未信任合成提案未通過證據綁定校驗，降級為確定性綁定：{exc}",
            )
            bound = None
        if bound is not None:
            return bound
        if isinstance(self._synthesizer, DeterministicSynthesisPort):
            return None
        try:
            fallback = DeterministicSynthesisPort().propose_synthesis(context)
            return bind_synthesis_proposal(fallback, child_a=child_a, child_b=child_b)
        except EvidenceBindingError:
            return None

    @staticmethod
    def _build_result(
        *,
        intent: AnalysisIntent,
        identity: DualAssetIdentity,
        parent_log: ExecutionLog,
        children: tuple[ChildAnalysisResult | None, ChildAnalysisResult | None],
        synthesis: BoundSynthesis | None,
        results_map: Mapping[str, Mapping[str, object]],
    ) -> DualAssetComparisonResult:
        coverage = evaluate_answer_coverage(intent, results_map)
        status: OrchestrationStatus = coverage.status  # type: ignore[assignment]
        run_ids = tuple(child.run_id for child in children if child is not None and child.run_id)
        child_log_ids = {
            child.side: child.execution_log_id
            for child in children
            if child is not None and child.execution_log_id
        }
        parent_log.record(
            "dual_asset.done",
            params={
                "parent_job_id": identity.parent_job_id,
                "child_job_ids": list(identity.child_job_ids),
                "run_ids": list(run_ids),
                "status": status,
                "outcome": "completed" if status == "complete" else "failed",
            },
            summary=f"雙資產比較終態：{status}",
        )
        return DualAssetComparisonResult(
            parent_job_id=identity.parent_job_id,
            child_job_ids=identity.child_job_ids,
            run_ids=run_ids,
            execution_log_id=parent_log.run_id,
            child_execution_log_ids=child_log_ids,
            status=status,
            coverage=coverage,
            children=children,
            synthesis=synthesis,
            replayed=False,
            log=parent_log,
        )
