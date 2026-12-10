"""DB-free dual-asset formal comparison orchestration and evidence-bound synthesis (#1406).

``validate_intent`` gates execution; a durable fencing/TTL idempotency store elects one
owner per intent with a fresh ``attempt_id`` per run; both children are admitted
atomically (:mod:`trustforge.dual_asset_budget`) and run with ``pre_reserved=True`` and
``accounting_authority="formal"`` (single reservation and billing authority).  Synthesis
is budget-gated and bound to terminal child claims; missing/failed/insufficient/uncertain
children yield typed ``partial``/``failed`` coverage, never a fake complete comparison.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import math
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterator, Literal, Mapping, Protocol, runtime_checkable

from . import budget_guard
from .analysis_intent import (
    AnalysisIntent, AnswerCoverage, CoverageItem, IntentValidationError,
    compile_analysis_intent, evaluate_answer_coverage, validate_intent,
)
from .dual_asset_budget import (
    BudgetGuardDualAdmission, ChildBudgetLease, DualAssetAdmissionPort, DualBudgetAdmission,
)
from .dual_asset_idempotency import (
    MIN_LEASE_SECONDS, DualAssetIdempotencyConflict, DualAssetIdempotencyError,
    DualAssetIdempotencyStore, DualAssetIdempotencyUnavailable, DualAssetIdentity,
    DualAssetInProgressError, DualAssetStaleFencingError, IdempotencyDecision,
    InMemoryDualAssetIdempotencyStore, JsonDualAssetIdempotencyStore,
)
from .execlog import ExecutionLog
from .formal_run_idempotency import normalize_locale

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
    "connector", "connectors", "source", "sources", "url", "urls", "source_url",
    "secret", "secrets", "api_key", "apikey", "token", "authorization", "password",
    "trust", "trust_score", "trust_scores", "confidence", "overall_confidence",
    "eligible", "evidence_eligible", "model", "model_id",
})


class DualAssetOrchestrationError(ValueError):
    """Base class for dual-asset orchestration rejections."""


class NonDualAssetPlanError(IntentValidationError, DualAssetOrchestrationError):
    """The intent is valid in general but is not the authorized dual-asset plan."""


class EvidenceBindingError(DualAssetOrchestrationError):
    """A synthesis proposal cites unpublished, cross-side, or mismatched-run evidence."""


class SynthesisBudgetUnavailable(DualAssetOrchestrationError):
    """Paid synthesis LLM is closed by daily cap or budget admission."""


# ---------------------------------------------------------------------------
# Child runner port & default formal pipeline runner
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
        for name, value, limit in (
            ("claim_id", self.claim_id, 256), ("evidence_id", self.evidence_id, 256),
            ("run_id", self.run_id, 128), ("summary", self.summary, 2000),
        ):
            if not isinstance(value, str) or (name != "summary" and not value.strip()) or len(value) > limit:
                raise ValueError(f"published claim {name} must be a string of length 1..{limit}")
            if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
                raise ValueError(f"published claim {name} contains control characters")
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
    attempt_id: str = ""


@dataclass(frozen=True)
class ChildAnalysisResult:
    """Terminal output of one formal single-asset child analysis.

    ``actual_cost_usd=None`` means paid usage is uncertain (e.g. provider timeout
    without a usage receipt); capacity must be retained, never released as $0.
    """

    child_job_id: str
    side: AssetSide
    asset: str
    status: ChildStatus
    run_id: str = ""
    execution_log_id: str = ""
    claims: tuple[PublishedClaim, ...] = ()
    conclusion: str = ""
    reason: str = ""
    actual_cost_usd: float | None = 0.0
    confidence: float = 0.0
    report: Any = None
    execution_log_events: tuple[dict[str, Any], ...] = ()
    usage_uncertain: bool = False
    degraded_reason: str = ""

    def __post_init__(self) -> None:
        if not self.child_job_id or self.side not in ("a", "b"):
            raise ValueError("child result requires child_job_id and side 'a'/'b'")
        if self.status not in _CHILD_STATUSES:
            raise ValueError(f"invalid child status: {self.status!r}")
        if self.actual_cost_usd is not None and (
            not math.isfinite(self.actual_cost_usd) or self.actual_cost_usd < 0
        ):
            raise ValueError("actual_cost_usd must be None or a non-negative finite number")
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
    """Default DB-free child runner invoking ``pipeline.run`` with parent-held budget.

    Uses ``pre_reserved=True`` and ``accounting_authority="formal"`` (no double
    reservation/billing), a single-asset query, per-attempt ``run_scope_id``,
    fail-closed ``time_window`` rejection, and ``actual_cost_usd=None`` on uncertain spend.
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
        resolved_llm = llm_mode if llm_mode is not None else ("off" if offline else "bedrock")
        resolved_data = data_mode if data_mode is not None else ("sample" if offline else "live")
        self._wants_online = resolved_llm == "bedrock" or (
            resolved_data == "live" and resolved_llm == "off" and budget_guard.online_stance_requested()
        )

    def run_child(self, request: ChildAnalysisRequest) -> ChildAnalysisResult:
        from .pipeline import run
        from .schema import QuestionType

        if request.time_window is not None:
            raise ValueError("time_window is not supported by PipelineChildRunner")
        locale = normalize_locale(request.locale)
        attempt = request.attempt_id or uuid.uuid4().hex
        if locale == "en":
            child_query = (
                f"Formal single-asset analysis of {request.asset}: market, on-chain, "
                "news and social trust signals, risks and limitations."
            )
        else:
            child_query = f"{request.asset} 正式單資產分析：市場、鏈上、新聞與社群信任訊號、風險與限制。"
        ledger_state: dict[str, Any] = {"persisted": None}

        def _observe(persisted: bool, _cost: float) -> None:
            ledger_state["persisted"] = bool(persisted)

        report, evidence, log = run(
            request.asset,
            child_query,
            QuestionType.MULTI_SOURCE,
            offline=self._offline,
            data_dir=self._data_dir,
            data_mode=self._data_mode,
            llm_mode=self._llm_mode,
            run_scope_id=f"{request.parent_job_id}-{attempt[:12]}-{request.side}",
            pre_reserved=True,
            accounting_authority="formal",
            locale=locale,
            ledger_persistence_observer=_observe,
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
        calibrated = getattr(report, "calibrated_confidence", None)
        raw_confidence = getattr(report, "confidence", None)
        chosen = (
            calibrated
            if calibrated is not None
            else (raw_confidence if raw_confidence is not None else 0.0)
        )
        confidence = float(chosen)

        pre_reserved_events = [
            event["params"] for event in log.events if event.get("tool") == "pipeline.budget.pre_reserved"
        ]
        pre = pre_reserved_events[-1] if pre_reserved_events else {}
        online_admitted = bool(pre.get("online_admitted"))
        narrative_online = bool(pre.get("narrative_online", online_admitted))
        degraded_reason = ""
        if self._wants_online and not online_admitted:
            # Admitted online but cap/kill-switch forced pure offline: honest partial.
            degraded_reason = "線上預算已達上限或緊急關閉，子分析已降級為離線分析。"
            return ChildAnalysisResult(
                child_job_id=request.child_job_id, side=request.side, asset=request.asset,
                status="insufficient_data", run_id=log.run_id, execution_log_id=log.run_id,
                claims=claims, conclusion=str(getattr(report, "market_judgment", "") or ""),
                reason="online_admission_degraded_offline", actual_cost_usd=0.0,
                confidence=min(max(confidence, 0.0), 1.0), report=report,
                execution_log_events=tuple(log.events), degraded_reason=degraded_reason,
            )

        llm_cost_events = [e for e in log.events if e.get("tool") == "llm.cost"]
        metered_calls = [e for e in llm_cost_events if e.get("params", {}).get("model") not in (None, "offline")]
        cost = round(sum(float(e.get("params", {}).get("cost_usd", 0.0) or 0.0) for e in llm_cost_events), 6)
        limits = list(getattr(report, "limits", ()) or ())
        bedrock_events = [e.get("params", {}) for e in log.events if e.get("tool") == "bedrock.complete"]
        step1_failed = any(p.get("step") == 1 and p.get("usage_failed") for p in bedrock_events)
        stance_failed = any(
            e.get("tool") == "llm.usage_uncertain" and e.get("params", {}).get("stage") == "stance"
            for e in log.events
        )
        narrative_failed = any(p.get("step") == 3 and p.get("outcome") == "failed" for p in bedrock_events) or any(
            "本次線上模型生成失敗" in item for item in limits
        )
        step4_failed = any(p.get("step") == 4 and p.get("outcome") == "failed" for p in bedrock_events)
        step4_index = next((i for i, e in enumerate(log.events) if e.get("tool") == "pipeline.step4.start"), None)
        step4_costed = step4_index is None or any(e.get("tool") == "llm.cost" for e in log.events[step4_index + 1 :])
        residual_uncertain = step1_failed or stance_failed or step4_failed or not step4_costed
        # Legitimate $0: online-stance-only admission with zero real online calls and
        # no failure flags is deterministic zero spend, not missing usage.
        stance_only_zero = online_admitted and not narrative_online and not metered_calls and not residual_uncertain and ledger_state["persisted"] is not False
        no_verifiable_spend = ledger_state["persisted"] is False or (
            online_admitted and not stance_only_zero
            and ((narrative_online and (cost <= 0 or not metered_calls or narrative_failed)) or (bool(metered_calls) and cost <= 0))
        )
        if online_admitted and no_verifiable_spend:
            status, actual_cost, usage_uncertain, reason = "failed", None, True, "live_usage_uncertain"
        else:
            actual_cost = cost if online_admitted else 0.0
            usage_uncertain = bool(online_admitted and not stance_only_zero and residual_uncertain)
            reason = (
                "partial_stage_usage_uncertain" if usage_uncertain
                else ("insufficient_evidence" if status != "answered" else "")
            )
            if usage_uncertain:
                degraded_reason = "部分線上階段缺用量收據，已結算已知花費並保守保留不確定額度。"
        return ChildAnalysisResult(
            child_job_id=request.child_job_id, side=request.side, asset=request.asset, status=status,
            run_id=log.run_id, execution_log_id=log.run_id, claims=claims if status != "failed" else (),
            conclusion=str(getattr(report, "market_judgment", "") or ""), reason=reason,
            actual_cost_usd=actual_cost, confidence=min(max(confidence, 0.0), 1.0),
            report=report, execution_log_events=tuple(log.events),
            usage_uncertain=usage_uncertain, degraded_reason=degraded_reason,
        )


# ---------------------------------------------------------------------------
# Evidence-bound synthesis (deterministic default + budget-gated LLM adapter)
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
    log: ExecutionLog | None = field(default=None, compare=False, repr=False)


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
    """Budget-gated, input-bounded adapter for an untrusted text/JSON LLM callable.

    - Checks ``daily_cap_exceeded()`` and reserves budget BEFORE any paid call.
    - Bounds per-side claims and total prompt characters.
    - Records ``llm.cost`` and appends a formal ledger receipt; missing usage or
      failed persistence marks uncertain spend instead of releasing capacity.
    """

    def __init__(
        self, complete: Callable[[str, str], Any], *, max_claims_per_side: int = 12,
        max_prompt_chars: int = 12_000, cap_exceeded: Callable[[], bool] | None = None,
        reserve_budget: Callable[[], Any] | None = None, release_budget: Callable[[Any], None] | None = None,
        settle_budget: Callable[[Any, float], bool] | None = None, priced_check: Callable[[], bool] | None = None,
    ) -> None:
        if max_claims_per_side < 1 or max_prompt_chars < 512:
            raise ValueError("LLM synthesis bounds are too small")
        self._complete = complete
        self._max_claims = max_claims_per_side
        self._max_prompt_chars = max_prompt_chars
        # Resolve at call time (not import-time default binding) so runtime
        # authority/env transitions and test overrides are always honored.
        self._cap_exceeded = cap_exceeded or (lambda: budget_guard.daily_cap_exceeded())
        self._reserve = reserve_budget or (lambda: budget_guard.try_reserve_request_budget())
        self._release = release_budget or (lambda token: budget_guard.release_request_budget(token))
        self._settle = settle_budget or (lambda token, cost: budget_guard.settle_request_budget(token, cost))
        self._priced = priced_check or (lambda: budget_guard.narrative_model_priced())

    def _build_prompts(self, context: SynthesisContext) -> tuple[str, str]:
        system = (
            "你是雙資產正式比較綜合器。只能引用輸入中對應側的 claim_id，"
            "輸出 JSON：{\"conclusion\": str, \"findings\": [{\"statement\": str, "
            "\"a_claim_ids\": [str], \"b_claim_ids\": [str]}]}。"
            "不得指定 connector、URL、secret、信任分數或證據資格。"
        )

        def clip(claims: tuple[SynthesisClaimView, ...]) -> list[dict[str, str]]:
            return [
                {"claim_id": c.claim_id, "side": c.side, "asset": c.asset, "summary": c.summary[:160]}
                for c in claims[: self._max_claims]
            ]

        asset_a, asset_b = context.asset_a, context.asset_b
        for summary_chars in (160, 80, 32):
            payload = {
                "asset_a": asset_a,
                "asset_b": asset_b,
                "claims_a": clip(context.claims_a),
                "claims_b": clip(context.claims_b),
            }
            for item in (*payload["claims_a"], *payload["claims_b"]):
                item["summary"] = item["summary"][:summary_chars]
            user = json.dumps(payload, ensure_ascii=False)
            if len(system) + len(user) <= self._max_prompt_chars:
                return system, user
        raise EvidenceBindingError("bounded synthesis prompt exceeds character limit")

    def propose_synthesis(self, context: SynthesisContext) -> Mapping[str, Any]:
        from .ledger import append_run, estimate_cost
        from .schema import iso_utc

        system, user = self._build_prompts(context)
        if self._cap_exceeded():
            raise SynthesisBudgetUnavailable("daily_cap_exceeded")
        if not self._priced():
            raise SynthesisBudgetUnavailable("unpriced_model")
        reservation = self._reserve()
        if reservation is None:
            raise SynthesisBudgetUnavailable("budget_unavailable")
        conservative_cost = float(reservation)
        try:
            raw = self._complete(system, user)
            input_tokens = int(getattr(raw, "input_tokens", 0) or 0)
            output_tokens = int(getattr(raw, "output_tokens", 0) or 0)
            model_id = getattr(raw, "model_id", None) or getattr(self._complete, "last_model", None)
            authoritative = getattr(raw, "cost_usd", None)
            if authoritative is None:
                authoritative = getattr(self._complete, "last_cost_usd", None)
            text = raw if isinstance(raw, str) else (json.dumps(raw, ensure_ascii=False) if isinstance(raw, Mapping) else str(getattr(raw, "text", "")))
            estimated = estimate_cost(model_id, input_tokens, output_tokens) if budget_guard.model_is_priced(model_id) else 0.0
            auth_cost = float(authoritative) if authoritative is not None else 0.0
            if not math.isfinite(auth_cost) or auth_cost < 0:
                auth_cost = 0.0
            cost = round(max(estimated, auth_cost), 6)
            # Online synthesis with zero verifiable positive cost (0-token $0 or
            # unmetered plain str) is financially uncertain — never settle/release $0.
            if not math.isfinite(cost) or cost <= 0:
                raise SynthesisBudgetUnavailable("synthesis_usage_uncertain")
            if context.log is not None:
                context.log.record_llm_cost(model_id, input_tokens, output_tokens, cost)
            persisted = append_run({
                "ts": iso_utc(time.time()), "question_type": "comparison_synthesis",
                "coin": f"{context.asset_a}-{context.asset_b}", "offline": False,
                "calls": [{"model": model_id, "tokens_in": input_tokens, "tokens_out": output_tokens, "cost_usd": cost}],
                "total_cost_usd": cost, "accounting_authority": "formal",
            })
            if cost > conservative_cost:
                # Overrun: keep the durable formal ledger receipt for actual cost, hold the
                # full reservation uncertain, and record the excess against the daily cap.
                budget_guard.record_unledgered_spend(round(cost - conservative_cost, 6))
                budget_guard.mark_reservation_accounting_uncertain(reservation)
                if context.log is not None:
                    context.log.record(
                        "llm.accounting_uncertain",
                        params={"outcome": "failed", "reason": "synthesis_cost_overrun", "cost_usd": cost, "reserved_cost_usd": conservative_cost},
                        summary="Synthesis cost exceeded reservation; retained capacity for reconciliation",
                    )
                raise SynthesisBudgetUnavailable("synthesis_cost_overrun")
            if not persisted and cost > 0:
                budget_guard.record_unledgered_spend(cost)
            if not self._settle(reservation, cost):
                if budget_guard.reservation_is_durable_shared(reservation) or budget_guard.budget_reservation_backend() == "dynamodb":
                    budget_guard.record_unledgered_spend(conservative_cost)
                    budget_guard.mark_reservation_accounting_uncertain(reservation)
                else:
                    self._release(reservation)
            if not persisted and cost > 0:
                raise SynthesisBudgetUnavailable("synthesis_ledger_persistence_failed")
        except Exception as exc:
            if str(exc) == "synthesis_cost_overrun":
                raise
            if not isinstance(exc, SynthesisBudgetUnavailable) or str(exc) != "synthesis_ledger_persistence_failed":
                budget_guard.record_unledgered_spend(conservative_cost)
                budget_guard.mark_reservation_accounting_uncertain(reservation)
                if budget_guard.budget_reservation_backend() == "local" and not budget_guard.reservation_is_durable_shared(reservation):
                    self._release(reservation)
                if context.log is not None:
                    context.log.record(
                        "llm.accounting_uncertain",
                        params={"outcome": "failed", "reason": type(exc).__name__, "conservative_cost_usd": conservative_cost},
                        summary="Synthesis LLM usage uncertain; retained conservative budget",
                    )
            if isinstance(exc, SynthesisBudgetUnavailable):
                raise
            raise SynthesisBudgetUnavailable(f"synthesis_call_failed:{type(exc).__name__}") from exc

        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return {}
        try:
            parsed = json.loads(text[start : end + 1])
        except (json.JSONDecodeError, ValueError):
            return {}
        return parsed if isinstance(parsed, Mapping) else {}


def dropped_authority_fields(proposal: Mapping[str, Any]) -> tuple[str, ...]:
    """Recursively list authority-bearing keys anywhere in untrusted output."""
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, Mapping):
            for key, value in node.items():
                if isinstance(key, str) and key.casefold() in FORBIDDEN_LLM_AUTHORITY_KEYS:
                    found.add(key)
                walk(value)
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item)

    walk(proposal)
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

    Rejects cross-side duplicate claim IDs, cross-side citations, unknown claim IDs,
    run-ID mismatches, non-terminal children, and uncited conclusions.  Authority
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
    published_a = {claim.claim_id: claim for claim in child_a.claims}
    published_b = {claim.claim_id: claim for claim in child_b.claims}
    overlap = set(published_a).intersection(published_b)
    if overlap:
        raise EvidenceBindingError(f"duplicate claim_id across sides A and B: {sorted(overlap)}")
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
            item.get("a_claim_ids", ()), side="a", published=published_a, expected_run_id=child_a.run_id
        )
        b_ids = _validate_citations(
            item.get("b_claim_ids", ()), side="b", published=published_b, expected_run_id=child_b.run_id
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
    log: ExecutionLog | None = None,
) -> SynthesisContext:
    def views(child: ChildAnalysisResult) -> tuple[SynthesisClaimView, ...]:
        return tuple(
            SynthesisClaimView(c.claim_id, c.evidence_id, c.side, c.run_id, child.asset, c.summary)
            for c in child.claims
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
        log=log,
    )


# ---------------------------------------------------------------------------
# Result contract with fail-closed replay re-validation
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
    limits: tuple[str, ...] = ()
    parent_log_events: tuple[dict[str, Any], ...] = ()
    replayed: bool = False
    log: ExecutionLog | None = field(default=None, compare=False, repr=False)

    @property
    def is_complete(self) -> bool:
        return self.status == "complete"

    @property
    def events(self) -> tuple[dict[str, Any], ...]:
        return tuple(self.log.events) if self.log is not None else self.parent_log_events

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
                "execution_log_events": list(child.execution_log_events),
                "usage_uncertain": child.usage_uncertain,
                "degraded_reason": child.degraded_reason,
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
            "limits": list(self.limits),
            "coverage": self.coverage.to_dict(),
            "children": [child_dict(child) for child in self.children],
            "synthesis": self.synthesis.to_dict() if self.synthesis else None,
            "execution_log": [dict(e) for e in self.events],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> DualAssetComparisonResult:
        """Reconstruct a stored result and re-validate every terminal invariant."""
        if not isinstance(payload, Mapping):
            raise ValueError("stored dual-asset result must be a mapping")
        children: list[ChildAnalysisResult | None] = []
        raw_children = payload.get("children", ())
        if not isinstance(raw_children, (list, tuple)) or len(raw_children) != 2:
            raise ValueError("stored dual-asset result must have exactly two child slots")
        for item in raw_children:
            if item is None:
                children.append(None)
            else:
                if len(json.dumps(item, ensure_ascii=False)) > 4 * 1024 * 1024:
                    raise ValueError("stored child result exceeds embedded size limit")
                cost = item.get("actual_cost_usd")
                children.append(ChildAnalysisResult(
                    child_job_id=item["child_job_id"], side=item["side"], asset=item["asset"], status=item["status"],
                    run_id=item.get("run_id", ""), execution_log_id=item.get("execution_log_id", ""),
                    claims=tuple(PublishedClaim(**c) for c in item.get("claims", ())),
                    conclusion=item.get("conclusion", ""), reason=item.get("reason", ""),
                    actual_cost_usd=None if cost is None else float(cost),
                    confidence=float(item.get("confidence", 0.0)), report=item.get("report"),
                    execution_log_events=tuple(item.get("execution_log_events", ())),
                    usage_uncertain=bool(item.get("usage_uncertain", False)),
                    degraded_reason=item.get("degraded_reason", ""),
                ))
        child_a, child_b = children
        raw_synthesis = payload.get("synthesis")
        synthesis: BoundSynthesis | None = None
        if raw_synthesis is not None:
            if child_a is None or child_b is None:
                raise EvidenceBindingError("stored synthesis requires both child results")
            proposal = {
                "conclusion": raw_synthesis["conclusion"],
                "findings": [{"statement": f["statement"], "a_claim_ids": list(f.get("a_claim_ids", ())),
                              "b_claim_ids": list(f.get("b_claim_ids", ()))} for f in raw_synthesis.get("findings", ())],
            }
            synthesis = bind_synthesis_proposal(proposal, child_a=child_a, child_b=child_b)
            if (
                list(synthesis.a_claim_ids) != list(raw_synthesis.get("a_claim_ids", ()))
                or list(synthesis.b_claim_ids) != list(raw_synthesis.get("b_claim_ids", ()))
                or list(synthesis.evidence_ids) != list(raw_synthesis.get("evidence_ids", ()))
                or list(synthesis.run_ids) != list(raw_synthesis.get("run_ids", ()))
                or abs(synthesis.confidence - float(raw_synthesis.get("confidence", -1))) > 1e-9
            ):
                raise EvidenceBindingError("stored synthesis does not match re-bound child evidence")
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
        status = payload["status"]
        if status not in {"complete", "partial", "failed", "unsupported"} or coverage.status != status:
            raise ValueError("stored dual-asset status does not match answer coverage")
        child_job_ids = tuple(payload["child_job_ids"])
        run_ids = tuple(payload.get("run_ids", ()))
        if len(child_job_ids) != 2 or len(set(child_job_ids)) != 2:
            raise ValueError("stored child_job_ids must be two distinct IDs")
        present = [c for c in (child_a, child_b) if c is not None]
        if [c.child_job_id for c in present] != [child_job_ids[i] for i, c in enumerate((child_a, child_b)) if c is not None]:
            raise ValueError("stored child_job_ids do not match child results")
        if run_ids != tuple(c.run_id for c in present if c.run_id):
            raise ValueError("stored run_ids do not match child results")
        if child_a is not None and child_b is not None and child_a.run_id == child_b.run_id:
            raise ValueError("stored child run_ids must be distinct")
        if status == "complete":
            if (
                child_a is None or child_b is None
                or child_a.status != "answered" or child_b.status != "answered"
                or child_a.actual_cost_usd is None or child_b.actual_cost_usd is None
                or child_a.usage_uncertain or child_b.usage_uncertain or synthesis is None
            ):
                raise ValueError("stored complete result has incomplete or uncertain children")
        stored_summary = next((i for i in coverage.items if i.deliverable == "comparison_summary"), None)
        summary_failure = (
            stored_summary.reason
            if synthesis is None and stored_summary is not None and stored_summary.status == "failed"
            and stored_summary.reason in {"duplicate_cross_side_claim_ids", "synthesis_evidence_binding_failed"}
            else ""
        )
        incomplete_reason = (
            stored_summary.reason
            if synthesis is None and stored_summary is not None and stored_summary.status == "insufficient_data"
            and stored_summary.reason in {"residual_usage_uncertain", "synthesis_cost_overrun"}
            else "child_not_answered"
        )
        recomputed = evaluate_answer_coverage(
            AnalysisIntent(assets=("BTC", "ETH"), operations=(), deliverables=("asset_report_a", "asset_report_b", "comparison_summary")),
            _coverage_results_map(child_a, child_b, synthesis, summary_failure_reason=summary_failure, summary_incomplete_reason=incomplete_reason),
        )
        shape = lambda items: [(i.deliverable, i.status, i.evidence_claim_ids) for i in items]
        if recomputed.status != coverage.status or shape(recomputed.items) != shape(coverage.items):
            raise ValueError("stored coverage does not match recomputed child/synthesis coverage")
        return cls(
            parent_job_id=payload["parent_job_id"], child_job_ids=child_job_ids, run_ids=run_ids,
            execution_log_id=payload["execution_log_id"],
            child_execution_log_ids=dict(payload.get("child_execution_log_ids", {})),
            status=status, coverage=coverage, children=(child_a, child_b), synthesis=synthesis,
            limits=tuple(payload.get("limits", ())), parent_log_events=tuple(payload.get("execution_log", ())),
            replayed=bool(payload.get("replayed", False)), log=None,
        )


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def _coverage_results_map(
    child_a: ChildAnalysisResult | None, child_b: ChildAnalysisResult | None,
    synthesis: BoundSynthesis | None, *, summary_failure_reason: str = "",
    summary_incomplete_reason: str = "child_not_answered",
) -> dict[str, Mapping[str, object]]:
    results: dict[str, Mapping[str, object]] = {}
    for deliverable, child in (("asset_report_a", child_a), ("asset_report_b", child_b)):
        if child is None:
            results[deliverable] = {"status": "failed", "reason": "missing_result"}
        elif child.status == "answered" and not child.claims:
            results[deliverable] = {"status": "answered", "reason": "answered_without_evidence", "evidence_claim_ids": ()}
        else:
            results[deliverable] = {"status": child.status, "reason": child.reason, "evidence_claim_ids": list(child.claim_ids)}
    if summary_failure_reason:
        results["comparison_summary"] = {"status": "failed", "reason": summary_failure_reason}
    elif synthesis is not None:
        results["comparison_summary"] = {"status": "answered", "evidence_claim_ids": list(synthesis.claim_ids)}
    else:
        failed = any(c is None or c.status == "failed" for c in (child_a, child_b))
        results["comparison_summary"] = {
            "status": "failed" if failed else "insufficient_data",
            "reason": "child_not_answered" if failed else summary_incomplete_reason,
        }
    return results


def default_dual_asset_idempotency_path() -> Path:
    """Resolve durable state outside repo root / site-packages/out."""
    configured = os.getenv("TRUSTFORGE_DUAL_ASSET_IDEMPOTENCY_PATH", "").strip()
    if configured:
        return Path(configured)
    cache_dir = os.getenv("TRUSTFORGE_CACHE_DIR", "").strip()
    if cache_dir:
        return Path(cache_dir).parent / "dual_asset_idempotency.json"
    state_home = os.getenv("XDG_STATE_HOME", "").strip()
    if state_home:
        return Path(state_home) / "trustforge" / "dual_asset_idempotency.json"
    home = os.getenv("TRUSTFORGE_HOME", "").strip()
    if home:
        return Path(home) / "out" / "dual_asset_idempotency.json"
    return Path.home() / ".local" / "state" / "trustforge" / "dual_asset_idempotency.json"


@contextmanager
def _lease_heartbeat(
    store: DualAssetIdempotencyStore, identity: DualAssetIdentity, lease_seconds: float
) -> Iterator[threading.Event]:
    """Renew the owner lease in the background; retry transient errors, stop on fencing loss."""
    stop = threading.Event()
    lost_fencing = threading.Event()
    interval = max(0.02, lease_seconds / 3.0)

    def _beat() -> None:
        while not stop.wait(interval):
            try:
                store.renew(identity=identity, lease_seconds=lease_seconds)
            except DualAssetStaleFencingError:
                lost_fencing.set()
                _log.warning("[dual_asset] lease heartbeat lost fencing; stopped")
                return
            except Exception:
                _log.warning("[dual_asset] transient lease heartbeat error; retrying next tick", exc_info=True)

    worker = threading.Thread(target=_beat, name=f"dual-lease-{identity.attempt_id[:8]}", daemon=True)
    worker.start()
    try:
        yield lost_fencing
    finally:
        stop.set()
        worker.join(timeout=max(1.0, interval * 2))


def _default_idempotency_store() -> DualAssetIdempotencyStore:
    # Durable cross-process single-host authority by default (matches JsonLeaseBackend
    # convention); multi-host deployments inject a shared DualAssetIdempotencyStore.
    return JsonDualAssetIdempotencyStore(default_dual_asset_idempotency_path())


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
        self, *, child_runner: ChildRunnerPort | None = None,
        admission: DualAssetAdmissionPort | None = None,
        synthesizer: SynthesisPort | None = None,
        idempotency_store: DualAssetIdempotencyStore | None = None,
        cost_per_child_usd: float | Callable[[], float] | None = None,
        lease_seconds: float = 300.0,
    ) -> None:
        self._child_runner = child_runner or PipelineChildRunner()
        self._admission = admission or BudgetGuardDualAdmission()
        self._synthesizer = synthesizer or DeterministicSynthesisPort()
        self._idempotency = idempotency_store or _default_idempotency_store()
        self._cost_per_child_usd = cost_per_child_usd
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, (int, float)) or not math.isfinite(lease_seconds) or lease_seconds < MIN_LEASE_SECONDS:
            raise ValueError(f"lease_seconds must be a finite number >= {MIN_LEASE_SECONDS}")
        self._lease_seconds = float(lease_seconds)

    def _child_cost(self) -> Decimal:
        raw = (
            self._cost_per_child_usd() if callable(self._cost_per_child_usd)
            else (self._cost_per_child_usd if self._cost_per_child_usd is not None
                  else budget_guard.request_max_cost_usd())
        )
        cost = Decimal(str(raw))
        if not cost.is_finite() or cost <= 0:
            raise ValueError("cost_per_child_usd must be a positive finite amount")
        return cost

    def compile_and_run(
        self, question: str, assets: tuple[str, ...] | list[str], *,
        idempotency_key: str, caller_scope: str = "default", locale: str = "zh-Hant",
    ) -> DualAssetComparisonResult:
        """Compile ``question`` then execute only if it yields a dual-asset plan."""
        intent = compile_analysis_intent(question, assets)
        return self.run(
            intent, question=question, idempotency_key=idempotency_key,
            caller_scope=caller_scope, locale=locale,
        )

    def run(
        self, intent: AnalysisIntent, *, question: str, idempotency_key: str,
        caller_scope: str = "default", locale: str = "zh-Hant",
    ) -> DualAssetComparisonResult:
        """Validate and execute the dual-asset plan with atomic admission and replay."""
        validate_intent(intent)
        if not is_dual_asset_plan(intent):
            raise NonDualAssetPlanError(
                "dual-asset orchestrator only executes the authorized dual_asset_comparison plan"
            )
        _validate_request_text(question, name="question", max_chars=_MAX_QUESTION_CHARS, multiline=True)
        _validate_request_text(idempotency_key, name="idempotency_key", max_chars=_MAX_IDEMPOTENCY_KEY_CHARS)
        _validate_request_text(caller_scope, name="caller_scope", max_chars=512)
        # Prevent pairing a pre-compiled dual-asset intent with a vertical/negated
        # question that deterministic compilation would have excluded (#1406 R2).
        compiled = compile_analysis_intent(question, intent.assets)
        if (
            compiled.operations != intent.operations
            or compiled.deliverables != intent.deliverables
            or compiled.matched_official_template != intent.matched_official_template
        ):
            raise NonDualAssetPlanError("question does not compile to the supplied dual-asset plan")
        canonical_locale = normalize_locale(locale)
        if canonical_locale != locale and locale not in {"zh-TW", "zh", "en-US", "en-GB"}:
            raise ValueError(f"unsupported locale: {locale!r}")
        if intent.time_window is not None and isinstance(self._child_runner, PipelineChildRunner):
            raise ValueError("time_window is not supported by PipelineChildRunner")

        canonical_question = " ".join(question.split())
        request_digest = hashlib.sha256(
            json.dumps(
                {"assets": list(intent.assets), "question": canonical_question,
                 "time_window": intent.time_window, "locale": canonical_locale},
                ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ).encode()
        ).hexdigest()
        decision = self._idempotency.acquire(
            scope=caller_scope, idempotency_key=idempotency_key,
            request_digest=request_digest, lease_seconds=self._lease_seconds,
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
        completed = False
        unsettled: dict[str, ChildBudgetLease] = {}
        try:
            admission = self._admission.admit_pair(
                parent_job_id=identity.parent_job_id,
                child_job_ids=identity.child_job_ids,
                cost_per_child_usd=self._child_cost(),
                attempt_id=identity.attempt_id,
            )
            if admission is not None:
                for lease in admission.leases:
                    unsettled[lease.reservation_id] = lease
            result = self._execute_owned(
                intent, question=canonical_question, idempotency_key=idempotency_key,
                locale=canonical_locale, identity=identity, admission=admission,
                unsettled=unsettled,
                mark_dispatched=lambda: self._idempotency.mark_dispatched(identity=identity),
            )
            completed = True
            return result
        except BaseException:
            # CancelledError / crashes: unsettled leases retain uncertain capacity;
            # once mark_dispatched ran, the store ignores abort() so executed work
            # is never erased (including when complete() itself fails to write).
            for lease in list(unsettled.values()):
                self._admission.settle_child(lease, actual_cost_usd=None)
            if not completed:
                self._idempotency.abort(identity=identity)
            raise

    def _execute_owned(
        self, intent: AnalysisIntent, *, question: str, idempotency_key: str,
        locale: str, identity: DualAssetIdentity, admission: DualBudgetAdmission | None,
        unsettled: dict[str, ChildBudgetLease], mark_dispatched: Callable[[], None],
    ) -> DualAssetComparisonResult:
        asset_a, asset_b = intent.assets
        child_a_id, child_b_id = identity.child_job_ids
        parent_log = ExecutionLog(run_id=f"hermes-{identity.parent_job_id}-{identity.attempt_id[:8]}")
        parent_log.record(
            "dual_asset.start",
            params={
                "parent_job_id": identity.parent_job_id,
                "child_job_ids": list(identity.child_job_ids),
                "attempt_id": identity.attempt_id,
                "fencing_token": identity.fencing_token,
                "assets": list(intent.assets),
            },
            summary=f"雙資產正式比較開始：{asset_a} vs {asset_b}",
        )

        if admission is None or len(admission.leases) != 2:
            if admission is not None:
                self._admission.release_pair(admission)
                for lease in admission.leases:
                    unsettled.pop(lease.reservation_id, None)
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
                intent=intent, identity=identity, parent_log=parent_log,
                children=(None, None), synthesis=None, results_map=results_map, limits=(),
            )
            self._idempotency.complete(identity=identity, result=result)
            return result

        # Mark dispatched BEFORE any paid child runs: from here on, failures or
        # complete() write errors must never erase the execution record via abort().
        mark_dispatched()
        lease_by_child = dict(zip(identity.child_job_ids, admission.leases))
        specs = (
            ("asset_analysis_a", "a", asset_a, child_a_id),
            ("asset_analysis_b", "b", asset_b, child_b_id),
        )
        children: list[ChildAnalysisResult | None] = []
        residual_uncertain = False
        for operation_id, side, asset, child_job_id in specs:
            self._idempotency.renew(identity=identity, lease_seconds=self._lease_seconds)
            lease = lease_by_child[child_job_id]
            request = ChildAnalysisRequest(
                parent_job_id=identity.parent_job_id, child_job_id=child_job_id, operation_id=operation_id,
                side=side, asset=asset, question=question,
                idempotency_key=f"{idempotency_key}:{identity.attempt_id}:{side}",
                time_window=intent.time_window, locale=locale, attempt_id=identity.attempt_id,
            )
            child: ChildAnalysisResult | None = None
            try:
                with _lease_heartbeat(self._idempotency, identity, self._lease_seconds) as lost:
                    child = self._child_runner.run_child(request)
                if lost.is_set():
                    raise DualAssetStaleFencingError("lease lost during child execution")
                if (
                    child.child_job_id != child_job_id
                    or child.side != side
                    or child.asset.upper() != asset.upper()
                ):
                    raise ValueError("child runner returned mismatched job ID, side, or asset")
                if (
                    side == "b" and children[0] is not None and child.run_id
                    and child.run_id == children[0].run_id
                ):
                    raise ValueError("child runner returned duplicate run_id across sides")
                outcome = self._admission.settle_child(
                    lease, actual_cost_usd=child.actual_cost_usd, usage_uncertain=child.usage_uncertain
                )
                unsettled.pop(lease.reservation_id, None)
                if outcome == "uncertain":
                    raise DualAssetOrchestrationError("child budget accounting is uncertain")
                residual_uncertain = residual_uncertain or outcome == "settled_with_residual" or child.usage_uncertain
            except Exception as exc:
                if lease.reservation_id in unsettled:
                    self._admission.settle_child(
                        lease,
                        actual_cost_usd=child.actual_cost_usd if child is not None else None,
                    )
                    unsettled.pop(lease.reservation_id, None)
                parent_log.record(
                    "dual_asset.child.failed",
                    params={
                        "outcome": "failed", "side": side,
                        "child_job_id": child_job_id, "reason": type(exc).__name__,
                    },
                    summary=f"子分析 {side.upper()} 失敗、資產不符或記帳不確定",
                )
                child = ChildAnalysisResult(
                    child_job_id=child_job_id,
                    side=side,
                    asset=asset,
                    status="failed",
                    reason=f"child_failed:{type(exc).__name__}",
                    execution_log_events=child.execution_log_events if child is not None else (),
                )
            else:
                parent_log.record(
                    "dual_asset.child.completed",
                    params={
                        "side": side, "child_job_id": child_job_id,
                        "run_id": child.run_id, "status": child.status,
                    },
                    summary=f"子分析 {side.upper()} 終態：{child.status}",
                )
            children.append(child)

        child_a, child_b = children
        limits: list[str] = []
        for child in (child_a, child_b):
            if child is not None and child.degraded_reason and child.degraded_reason not in limits:
                limits.append(child.degraded_reason)
        synthesis: BoundSynthesis | None = None
        summary_failure_reason = ""
        summary_incomplete_reason = "residual_usage_uncertain" if residual_uncertain else "child_not_answered"
        both_answered = (
            child_a is not None and child_b is not None
            and child_a.status == "answered" and child_b.status == "answered"
            and bool(child_a.claims) and bool(child_b.claims)
        )
        overlap = set(child_a.claim_ids).intersection(child_b.claim_ids) if both_answered else set()
        if overlap:
            # Typed terminal failure (never leave the idempotency key stuck in_progress).
            summary_failure_reason = "duplicate_cross_side_claim_ids"
            parent_log.record(
                "dual_asset.synthesis.rejected",
                params={"outcome": "failed", "reason": "duplicate_cross_side_claim_ids"},
                summary="雙側子結果發布重複 claim_id，拒絕合成並記錄終態失敗",
            )
        elif residual_uncertain and both_answered:
            parent_log.record(
                "dual_asset.synthesis.skipped",
                params={"reason": "residual_usage_uncertain", "status": "insufficient_data"},
                summary="子分析存在不確定用量殘差，保留有效子報告但不宣稱完整比較",
            )
        elif both_answered:
            self._idempotency.renew(identity=identity, lease_seconds=self._lease_seconds)
            events_before = len(parent_log.events)
            synthesis = self._run_synthesis(
                parent_log, identity=identity, question=question,
                child_a=child_a, child_b=child_b, limits=limits,
            )
            if synthesis is None:
                summary_failure_reason = "synthesis_evidence_binding_failed"
            elif any(
                e.get("tool") == "llm.accounting_uncertain" and e.get("params", {}).get("reason") == "synthesis_cost_overrun"
                for e in parent_log.events[events_before:]
            ):
                summary_incomplete_reason = "synthesis_cost_overrun"
                synthesis = None
        else:
            parent_log.record(
                "dual_asset.synthesis.skipped",
                params={"reason": "child_not_answered"},
                summary="子結果未齊備，不產生完整比較宣稱",
            )

        results_map = _coverage_results_map(
            child_a, child_b, synthesis, summary_failure_reason=summary_failure_reason,
            summary_incomplete_reason=summary_incomplete_reason,
        )
        result = self._build_result(
            intent=intent, identity=identity, parent_log=parent_log,
            children=(child_a, child_b), synthesis=synthesis,
            results_map=results_map, limits=tuple(limits),
        )
        self._idempotency.complete(identity=identity, result=result)
        return result

    def _run_synthesis(
        self, parent_log: ExecutionLog, *, identity: DualAssetIdentity, question: str,
        child_a: ChildAnalysisResult, child_b: ChildAnalysisResult, limits: list[str],
    ) -> BoundSynthesis | None:
        context = _synthesis_context(identity.parent_job_id, question, child_a, child_b, log=parent_log)
        try:
            with _lease_heartbeat(self._idempotency, identity, self._lease_seconds) as lost:
                proposal = self._synthesizer.propose_synthesis(context)
            if lost.is_set():
                raise DualAssetStaleFencingError("lease lost during synthesis")
            dropped = dropped_authority_fields(proposal)
            if dropped:
                parent_log.record(
                    "dual_asset.synthesis.authority_fields_dropped",
                    params={"fields": list(dropped)},
                    summary="已丟棄 LLM 輸出中的非授權欄位（connector/URL/secret/trust 等）",
                )
            return bind_synthesis_proposal(proposal, child_a=child_a, child_b=child_b)
        except SynthesisBudgetUnavailable as exc:
            reason = str(exc)
            notes = {
                "daily_cap_exceeded": "本次比較未使用線上模型綜合（今日 Bedrock 預算已達上限），已改用確定性證據綁定綜合。",
                "budget_unavailable": "本次比較未使用線上模型綜合（今日 Bedrock 預算已達上限），已改用確定性證據綁定綜合。",
                "unpriced_model": "本次比較未使用線上模型綜合（所設定的線上模型尚未登記計價），已改用確定性證據綁定綜合。",
                "synthesis_cost_overrun": "本次比較線上模型綜合成本超出預留上限，已保留預算額度待對帳，不宣稱完整比較。",
            }
            note = notes.get(reason, "本次比較線上模型綜合未放行（用量或記帳不確定），已改用確定性證據綁定綜合。")
            if note not in limits:
                limits.append(note)
            parent_log.record("dual_asset.synthesis.budget_degraded", params={"reason": reason}, summary=note)
        except Exception as exc:
            parent_log.record(
                "dual_asset.synthesis.rejected",
                params={"outcome": "failed", "reason": type(exc).__name__},
                summary=f"未信任合成提案未通過證據綁定校驗，降級為確定性綁定：{exc}",
            )
        if isinstance(self._synthesizer, DeterministicSynthesisPort):
            return None
        try:
            fallback = DeterministicSynthesisPort().propose_synthesis(context)
            return bind_synthesis_proposal(fallback, child_a=child_a, child_b=child_b)
        except EvidenceBindingError:
            return None

    @staticmethod
    def _build_result(
        *, intent: AnalysisIntent, identity: DualAssetIdentity, parent_log: ExecutionLog,
        children: tuple[ChildAnalysisResult | None, ChildAnalysisResult | None],
        synthesis: BoundSynthesis | None, results_map: Mapping[str, Mapping[str, object]],
        limits: tuple[str, ...],
    ) -> DualAssetComparisonResult:
        coverage = evaluate_answer_coverage(intent, results_map)
        status: OrchestrationStatus = coverage.status  # type: ignore[assignment]
        run_ids = tuple(child.run_id for child in children if child is not None and child.run_id)
        child_log_ids = {
            child.side: child.execution_log_id
            for child in children if child is not None and child.execution_log_id
        }
        parent_log.record(
            "dual_asset.done",
            params={
                "parent_job_id": identity.parent_job_id, "child_job_ids": list(identity.child_job_ids),
                "run_ids": list(run_ids), "status": status,
                "outcome": "completed" if status == "complete" else "failed",
            },
            summary=f"雙資產比較終態：{status}",
        )
        return DualAssetComparisonResult(
            parent_job_id=identity.parent_job_id, child_job_ids=identity.child_job_ids,
            run_ids=run_ids, execution_log_id=parent_log.run_id, child_execution_log_ids=child_log_ids,
            status=status, coverage=coverage, children=children, synthesis=synthesis,
            limits=limits, parent_log_events=tuple(parent_log.events), replayed=False, log=parent_log,
        )
