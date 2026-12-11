"""Durable, snapshot-isolated Hermes pre-analysis pipeline.

The browser never starts work here.  A data refresh creates one immutable document
snapshot, enqueues the complete coin/mode matrix, and five independent workers move
packages through the real TrustForge functions.  SQLite contains the observable
queue/checkpoint/result state; in-memory objects only exist while a package is in a
worker.  Interrupted packages are safely restarted from their immutable snapshot.
"""
from __future__ import annotations

import dataclasses
import hashlib
import inspect
import itertools
import json
import logging
import math
import os
import queue
import re
import secrets
import sqlite3
import stat
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any

from . import budget_guard
from . import file_locks
from .agent.narrative_locale import DEFAULT_LOCALE as DEFAULT_NARRATIVE_LOCALE
from .agent.narrative_locale import normalize_locale
from .agent.orchestrator import build_report
from .analysis_flow_ports import bedrock_allowed
from .analysis_presentation import (
    VERSION,
    aggregate_trust_components,
    price_provenance_data,
    public_evidence_dict,
)
from .bedrock import (
    BedrockClient,
    _CLAIM_EXTRACTION_CONTEXT_VERSION,
    claim_extraction_prompt_context,
)
from .execlog import ExecutionLog
from .execution_event_log import to_public_events
from .feature_store import TrustFeatureStore
from .formal_run_idempotency import (
    FormalRunIdentity,
    HmacValue,
    TerminalSafeResponse,
)
from .ingestion.base import collect
from .ingestion.cache import doc_from_dict, doc_to_dict
from .ledger import append_run
from .ports import resolve_providers
from .report_lineage import attach_report_lineage, extract_evidence_ids
from .schema import COIN_POOL, QuestionType, iso_utc
from .agent.claim_adapter import build_stance_fn

STAGES = ("source_ingestion", "claim_extraction", "trust_reasoning", "evidence_assembly", "report_delivery")

# Issue N16: a `state='running'` job whose checkpoint stops advancing for this
# long is presumed orphaned (owning process crashed, or its worker thread is
# hung on a blocking call — `Thread.is_alive()` in `reconcile_runtime()` can't
# see a hang, only a dead thread). 600s (10 minutes) is chosen because it is
# comfortably longer than any observed single-stage duration (Bedrock calls in
# `_stage_claim_extraction`/`_stage_trust_reasoning` are the slowest steps and
# normally complete in well under a minute) while still being short enough
# that an operator sees recovery within one incident window rather than a job
# sitting stuck indefinitely. It is also well above the 30s max retry backoff
# used elsewhere in this module, so it never races an in-flight retry.
STALE_RUNNING_JOB_THRESHOLD_SECONDS = 600
_WAL_NEGOTIATION_LOCK = threading.Lock()
_SCHEMA_INIT_LOCK = threading.Lock()
MODES: dict[str, tuple[QuestionType, str]] = {
    "risk": (QuestionType.MULTI_SOURCE, "評估{coin}整體信任狀態，並標記任何正在形成的操縱風險。"),
    "sentiment": (QuestionType.MULTI_SOURCE, "分析{coin}市場情緒、分歧與反方訊號。"),
    "fundamentals": (QuestionType.HYPOTHESIS, "檢驗{coin}基本面與目前市場敘事是否獲得證據支持。"),
    "news": (QuestionType.MULTI_SOURCE, "整理{coin}最新事件，區分事實、推論與未證實主張。"),
    "catalyst": (QuestionType.HYPOTHESIS, "檢驗{coin}近期催化因素是否足以改變現有判斷。"),
}
RELEASE_CANARY_PREFIX = "Production release canary "
QUESTION_TYPES = {**{mode: item[0] for mode, item in MODES.items()}, "comparison": QuestionType.COMPARISON}
QUEUE_CAPACITY = 500
MULTI_ANGLE_MAX_CLAIM_DOCS = 50
MULTI_ANGLE_DOC_ID_MAX_CHARS = 128
MULTI_ANGLE_DOC_SOURCE_MAX_CHARS = 128
MULTI_ANGLE_DOC_KIND_MAX_CHARS = 32
MULTI_ANGLE_DOC_TEXT_MAX_CHARS = 300
MULTI_ANGLE_DOC_FIELD_MAX_BYTES = 1200
MULTI_ANGLE_DOC_BLOCK_MAX_BYTES = 28_000


def _bounded_text(value: str, *, chars: int, byte_cap: int) -> str:
    text = str(value)[:chars]
    encoded = text.encode("utf-8")[:byte_cap]
    return encoded.decode("utf-8", errors="ignore")


def _atomic_owner_token(batch_id: str, mode: str, job_id: str) -> str:
    """Return the stable authority owner for an immutable allocation identity."""
    identity = f"{batch_id}\0{mode}\0{job_id}".encode("utf-8")
    return f"allocation-{hashlib.sha256(identity).hexdigest()[:48]}"


def _multi_angle_doc_line(doc) -> str:
    # Must stay byte-for-byte aligned with BedrockClient.extract_claims_with_llm.
    return f"[{doc.id}] kind={doc.kind} source={doc.source}: {doc.text[:300]}"


def _claim_extraction_context_receipt(
    *, mode: str, question: str, model_invoked: bool,
) -> dict[str, Any]:
    """Commit to the exact prompt-context block without persisting full text."""
    context = claim_extraction_prompt_context(mode, question)
    return {
        "contract_version": _CLAIM_EXTRACTION_CONTEXT_VERSION,
        "mode": mode,
        "question_sha256": hashlib.sha256(question.encode("utf-8")).hexdigest(),
        "prompt_context_sha256": hashlib.sha256(context.encode("utf-8")).hexdigest(),
        "model_invoked": model_invoked,
    }


def _bounded_multi_angle_documents(docs: list) -> list:
    """Copy authority documents into the exact bounded claim-prompt contract."""
    bounded = []
    used = 0
    for doc in docs[:MULTI_ANGLE_MAX_CLAIM_DOCS]:
        candidate = dataclasses.replace(
            doc,
            id=_bounded_text(
                doc.id, chars=MULTI_ANGLE_DOC_ID_MAX_CHARS,
                byte_cap=MULTI_ANGLE_DOC_FIELD_MAX_BYTES,
            ),
            source=_bounded_text(
                doc.source, chars=MULTI_ANGLE_DOC_SOURCE_MAX_CHARS,
                byte_cap=MULTI_ANGLE_DOC_FIELD_MAX_BYTES,
            ),
            kind=_bounded_text(
                doc.kind, chars=MULTI_ANGLE_DOC_KIND_MAX_CHARS,
                byte_cap=MULTI_ANGLE_DOC_FIELD_MAX_BYTES,
            ),
            text=_bounded_text(
                doc.text, chars=MULTI_ANGLE_DOC_TEXT_MAX_CHARS,
                byte_cap=MULTI_ANGLE_DOC_FIELD_MAX_BYTES,
            ),
        )
        separator_bytes = 1 if bounded else 0
        line = _multi_angle_doc_line(candidate)
        line_bytes = len(line.encode("utf-8"))
        remaining = MULTI_ANGLE_DOC_BLOCK_MAX_BYTES - used - separator_bytes
        if line_bytes > remaining:
            fixed = dataclasses.replace(candidate, text="")
            fixed_bytes = len(_multi_angle_doc_line(fixed).encode("utf-8"))
            if fixed_bytes > remaining:
                break
            text_budget = remaining - fixed_bytes
            candidate = dataclasses.replace(
                candidate,
                text=candidate.text.encode("utf-8")[:text_budget].decode(
                    "utf-8", errors="ignore"
                ),
            )
            line_bytes = len(_multi_angle_doc_line(candidate).encode("utf-8"))
        bounded.append(candidate)
        used += separator_bytes + line_bytes
    block = "\n".join(_multi_angle_doc_line(doc) for doc in bounded)
    if len(block.encode("utf-8")) > MULTI_ANGLE_DOC_BLOCK_MAX_BYTES:
        raise MultiAngleAuthorityError("bounded claim document block exceeds byte cap")
    return bounded


class MultiAngleCapacityError(RuntimeError):
    """五角度工作無法原子入列。"""


class MultiAngleBudgetError(RuntimeError):
    """五角度執行的保守成本預檢未通過。"""


class MultiAngleAuthorityError(RuntimeError):
    """Production atomic batch authority unavailable or inconsistent."""


class MultiAngleIdempotencyConflictError(RuntimeError):
    """同一冪等鍵被用於不同的正規化請求。"""


class MultiAngleRequestInProgressError(RuntimeError):
    """原始冪等請求仍持有 claim，尚未完成。"""

    def __init__(self, request_id: str):
        super().__init__("原請求仍在處理中，請稍後以相同 Idempotency-Key 重試")
        self.request_id = request_id


MANUAL_PRIORITY = 0
SCHEDULED_PRIORITY = 100
MANUAL_DEDUP_WINDOW_SEC = 300
MANUAL_LOCK_TIMEOUT_SEC = 90
_FORMAL_INTENT_STATES = frozenset(
    {"pending_authority", "pending", "claiming", "collecting", "completed", "execution_uncertain"}
)


def _formal_projection_ids(
    identity: FormalRunIdentity, operation_id: str, coin: str, mode: str, question: str,
) -> tuple[str, str, str]:
    operation_digest = hashlib.sha256(
        (
            f"{identity.namespace}\0{identity.scope_locator}\0{operation_id}"
        ).encode()
    ).hexdigest()
    job_id = f"flow-{operation_digest[:16]}"
    question_digest = hashlib.sha256(
        (
            f"{identity.namespace}\0{identity.scope_locator}\0"
            f"{coin}\0{mode}\0{question}"
        ).encode()
    ).hexdigest()
    return f"question-{question_digest[:20]}", job_id, f"result-{job_id}"


def _open_windows_manual_lock(lock_dir: Path, digest: str) -> int:
    """Open a manual dedup lock on Windows without dir_fd/O_NOFOLLOW.

    Rejects symlinks/junctions/reparse points on the lock directory and its
    ancestors, then verifies the opened descriptor identity and resolved path
    after ``os.open`` to narrow the check-then-open race.
    """
    if file_locks.has_reparse_ancestor(lock_dir):
        raise PermissionError("manual analysis lock directory must not be a reparse point")
    parent_dir = lock_dir.parent.resolve(strict=True)
    resolved_dir = lock_dir.resolve(strict=True)
    if resolved_dir.parent != parent_dir:
        raise PermissionError("manual analysis lock directory escapes its parent")
    lock_path = lock_dir / f"{digest}.lock"
    if file_locks.is_reparse_point(lock_path):
        raise PermissionError("manual analysis lock file must not be a reparse point")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        opened = os.fstat(fd)
        current = os.stat(lock_path, follow_symlinks=False)
        if (
            file_locks.is_reparse_point(lock_path)
            or not stat.S_ISREG(opened.st_mode)
            or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
            or lock_path.resolve(strict=True).parent != resolved_dir
        ):
            raise PermissionError("manual analysis lock file changed during open")
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def _manual_dedup_lock(db_path: Path, canonical_key: str):
    lock_dir = db_path.parent / ".manual-locks"
    lock_dir.mkdir(mode=0o700, exist_ok=True)
    digest = hashlib.sha256(canonical_key.encode()).hexdigest()
    fd = -1
    dir_fd = -1
    acquired = False
    try:
        if os.name == "posix":
            dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
            dir_fd = os.open(lock_dir, dir_flags)
            directory = os.fstat(dir_fd)
            if directory.st_uid != os.getuid():
                raise PermissionError("manual analysis lock directory has an unexpected owner")
            os.fchmod(dir_fd, 0o700)
            file_flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
            fd = os.open(f"{digest}.lock", file_flags, 0o600, dir_fd=dir_fd)
            lock_file = os.fstat(fd)
            if lock_file.st_uid != os.getuid():
                raise PermissionError("manual analysis lock file has an unexpected owner")
            os.fchmod(fd, 0o600)
        else:
            fd = _open_windows_manual_lock(lock_dir, digest)
        deadline = time.monotonic() + MANUAL_LOCK_TIMEOUT_SEC
        while True:
            try:
                file_locks.lock(fd, exclusive=True, blocking=False)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("manual analysis deduplication lock timed out")
                time.sleep(0.05)
        yield
    finally:
        if fd >= 0:
            try:
                if acquired:
                    file_locks.unlock(fd)
            finally:
                os.close(fd)
        if dir_fd >= 0:
            os.close(dir_fd)


def _question_terms(value: str) -> set[str]:
    """Language-agnostic retrieval features for mixed Chinese/English questions."""
    normalized = re.sub(r"\s+", "", value.casefold())
    words = set(re.findall(r"[a-z0-9_]{2,}", normalized))
    han = "".join(re.findall(r"[\u3400-\u9fff]", normalized))
    return words | {han[index:index + 2] for index in range(max(0, len(han) - 1))}


def _question_similarity(left: str, right: str) -> float:
    a, b = _question_terms(left), _question_terms(right)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _db_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    shared = os.getenv("TRUSTFORGE_SHARED_ANALYSIS_DB_PATH", "").strip()
    if shared:
        candidate = Path(shared)
        if not candidate.is_absolute():
            raise ValueError("TRUSTFORGE_SHARED_ANALYSIS_DB_PATH must be absolute")
        return candidate
    return Path(__file__).resolve().parents[2] / "out" / "trustforge.sqlite3"


def _bedrock_client_factory(*, offline: bool, stance_offline: bool | None = None):
    """Compatibility seam honoring ``analysis_flow.BedrockClient`` test patches."""
    target = BedrockClient
    try:
        params = inspect.signature(target).parameters.values()
        accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        names = {p.name for p in params}
    except (TypeError, ValueError):
        accepts_kwargs, names = True, set()
    kwargs: dict[str, Any] = {}
    if accepts_kwargs or "offline" in names:
        kwargs["offline"] = offline
    if stance_offline is not None and (accepts_kwargs or "stance_offline" in names):
        kwargs["stance_offline"] = stance_offline
    return target(**kwargs)


def _resolve_analysis_client(*, offline: bool):
    """Resolve the stage client via ``resolve_providers()`` (#1447).

    Preserves the exact Bedrock/offline/AgentCore client surface previously
    constructed inline, without hard-constructing ``BedrockClient`` here.
    """
    from .pipeline import _ProviderClient
    from .ports import BedrockLLMAdapter

    providers = resolve_providers(
        offline=offline,
        default_llm="bedrock",
        bedrock_client_factory=_bedrock_client_factory,
    )
    llm = providers.llm
    if isinstance(llm, BedrockLLMAdapter):
        client = llm.client
        client.offline = offline
        client.stance_offline = offline
        return client
    return _ProviderClient(llm, offline=offline, stance_offline=offline)


def _claim_extraction_uses_llm() -> bool:
    """Whether Step 1 claim extraction performs a real LLM call for this provider."""
    if os.environ.get("TRUSTFORGE_AGENTCORE") == "1":
        from .pipeline import _ProviderClient

        return bool(getattr(_ProviderClient, "supports_llm_claim_extraction", False))
    return True


def _sync_client_offline(client: Any, *, offline: bool) -> Any:
    """Set offline state without splitting a wrapper from its underlying provider."""
    from .pipeline import _ProviderClient

    if isinstance(client, _ProviderClient):
        return _resolve_analysis_client(offline=offline)
    client.offline = offline
    return client


@contextmanager
def _bedrock_live_attempt(
    log: ExecutionLog, *, batch_allocation: bool = False,
    formal_pre_reserved: bool = False,
    on_accounted: Callable[[dict[str, Any]], None] | None = None,
    force_offline: bool = False,
):
    """Yield 是否本次真的允許呼叫 Bedrock（fail-closed；任何判定例外一律離線）。

    複用既有閘邏輯，不另造繞過 `budget_guard`／每日 cap 的新路徑（`STAGES`
    daemon 管線跟公開 `/api/analyze` 共用同一套安全護欄）：
    - `web._bedrock_allowed()`：live 總閘（env `BEDROCK_MODEL_ID` AND admin
      config `bedrock_enabled`，皆 fail-closed，見 `web.py` 該函式 docstring）。
      Lazy import（同檔案 `_stage_report_delivery` 既有慣例）避免頂層循環匯入。
    - `budget_guard.daily_cap_exceeded()` / `narrative_model_priced()` /
      `try_reserve_request_budget()`：每日 $ cap、unpriced model 保護、
      並行 TOCTOU 原子預留，跟 `pipeline.run()` 放行真 Bedrock 前的檢查
      （`pipeline.py` 220-299 行）邏輯一致。

    離開時（無論本次呼叫成功/失敗/未真的呼叫），順序固定「先記帳、後放預留」
    （codex + harper CISO 雙審 HIGH，比照 `orchestrator.py:1633` 先記帳、
    `pipeline.py:369` 外層 finally 後才釋放的既有安全序；先前版本順序反了，
    `release_request_budget()` 先跑會讓並發 daemon job 在這筆花費「還沒進
    帳本」的空窗期呼叫 `try_reserve_request_budget()`，讀到偏低的
    `daily_cost_usd()` 誤判還有額度，繞過 $/天 cap）：
    - `AnalysisFlow` 走 `agent.orchestrator.build_report()` 直接組報告，不經過
      `run_agent_pipeline()` 收尾既有的 `ledger.append_run()` 記帳——若不在
      這裡補記，daemon 這條管線的真花費永遠進不了帳本，`daily_cost_usd()`
      看不到它，每日 cap 對這條管線形同虛設。這裡把本次呼叫期間新增的
      `llm.cost` log 事件彙總，比照 `run_agent_pipeline()` 收尾同一套格式
      寫回帳本；持久化失敗（含 `append_run` 本身丟例外）同樣落
      `budget_guard.record_unledgered_spend()`（fail-closed，避免帳本故障
      期間被重複呼叫無限繞過 cap）。`total_cost_usd` 在 `append_run` 的
      try 之外先算好，確保即使 `append_run` 呼叫本身丟例外，仍握有這個值
      可以落 unledgered fallback，不會發生「兩頭都沒記」。
    - 記帳完成（成功或已落 fallback）後，才釋放本次預留（若有）——包在
      巢狀 `finally` 保證即使記帳邏輯本身出非預期例外，release 仍必定
      執行，不讓預留卡死漏放。
    """
    on_accounted = on_accounted or getattr(
        log, "_atomic_accounting_callback", None
    )
    force_offline = force_offline or bool(
        getattr(log, "_force_atomic_offline", False)
    )
    reservation: float | None = None
    # Capture authority provenance before reserve.  Both reserve and release
    # are explicitly bound to this value; a runtime env transition cannot make
    # us decrement a different backend.
    reservation_backend = budget_guard.budget_reservation_backend()
    live = False
    try:
        if bedrock_allowed() and budget_guard.narrative_model_priced():
            if batch_allocation or formal_pre_reserved:
                # #884: the authority transaction already reserved this job's
                # conservative allocation. Re-entering the legacy per-call
                # reserve/release path would double charge capacity.
                live = budget_guard.daily_cap_usd() > 0
            elif not budget_guard.daily_cap_exceeded():
                reservation = budget_guard.try_reserve_request_budget(
                    backend=reservation_backend
                )
                live = reservation is not None
        if force_offline:
            live = False
    except Exception:
        logging.getLogger(__name__).warning(
            "analysis_flow: bedrock live 閘判定失敗，fail-closed 強制本次離線",
            exc_info=True,
        )
        live, reservation = False, None

    start_idx = len(log.events)
    accounting_error: Exception | None = None
    body_error: BaseException | None = None
    authority_allocation = batch_allocation or formal_pre_reserved
    shared_reservation = (
        budget_guard.reservation_is_durable_shared(reservation)
        or (reservation is not None and reservation_backend == "dynamodb")
    )
    # A live legacy reservation may only be released after actual usage has a
    # durable ledger receipt or a conservative/actual unledgered fallback was
    # recorded successfully.  Until then the held reservation itself is the
    # fail-closed admission barrier.
    reservation_release_safe = reservation is None or not live
    try:
        yield live
    except BaseException as exc:
        body_error = exc
        raise
    finally:
        try:
            # `total_cost_usd` 故意算在 `append_run` 的 try 之外/更前
            # （CISO 對抗審 LOW）：即使下面 `append_run` 呼叫本身丟例外，
            # 這裡仍握有算好的金額可以落 `record_unledgered_spend` 的保守
            # 估計，不會發生「記帳跟 unledgered fallback 兩頭都沒記」。
            new_calls = [
                {
                    "model": event["params"].get("model"),
                    "tokens_in": event["params"].get("tokens_in", 0),
                    "tokens_out": event["params"].get("tokens_out", 0),
                    "cost_usd": event["params"].get("cost_usd", 0.0),
                }
                for event in log.events[start_idx:]
                if event.get("tool") == "llm.cost"
            ]
            total_cost_usd = round(sum(float(c["cost_usd"] or 0.0) for c in new_calls), 6)
            # A live legacy call with no usage receipt is financially uncertain:
            # provider timeout/exception can happen after it accepted the work.
            # Charge the conservative reservation into the fail-closed in-process
            # counter *before* releasing that reservation, closing the zero-cost
            # window for the next concurrent caller.  Successful calls with
            # verifiable usage stay on the actual-cost ledger path below and are
            # never double charged at the worst-case amount.
            if live and reservation is not None and not new_calls:
                budget_guard.record_unledgered_spend(reservation)
                # Process-local unledgered state cannot authorize release of a
                # cross-instance DynamoDB reservation.  Keep shared capacity
                # held for durable reconciliation/manual disposition.
                if not shared_reservation:
                    reservation_release_safe = True
                else:
                    budget_guard.mark_reservation_accounting_uncertain(reservation)
                log.record(
                    "llm.accounting_uncertain",
                    params={
                        "reason": "live_usage_missing",
                        "conservative_cost_usd": reservation,
                    },
                    summary=(
                        "Live Bedrock attempt has no usage receipt; "
                        "charged conservative reservation"
                    ),
                )
            # Atomic calls need a durable receipt even for an authoritative
            # offline cancellation. A live attempt with no usage is uncertain
            # (the provider may have accepted a timed-out request), so it is
            # deliberately not receipted and cannot be settled automatically.
            should_persist = total_cost_usd > 0 or (
                authority_allocation and not live
            )
            if authority_allocation and live and not new_calls:
                log.record(
                    "atomic.accounting_uncertain",
                    params={
                        "outcome": "failed",
                        "reason": "live_usage_missing",
                        "authority": (
                            "formal" if formal_pre_reserved else "batch"
                        ),
                    },
                    summary="Live Bedrock attempt has no verifiable usage receipt",
                )
                if body_error is None:
                    accounting_error = MultiAngleAuthorityError(
                        "live Bedrock usage is uncertain; reconciliation required"
                    )
            if should_persist:
                ledger_record = {
                    "ts": iso_utc(time.time()),
                    "question_type": "analysis_flow",
                    "coin": None,
                    "offline": not live,
                    "calls": new_calls,
                    "total_cost_usd": total_cost_usd,
                    "accounting_authority": (
                        "formal" if formal_pre_reserved else "legacy"
                    ),
                    "accounting_outcome": (
                        "charged" if total_cost_usd > 0 else "cancelled_offline"
                    ),
                }
                try:
                    persisted = append_run(ledger_record)
                except Exception:
                    persisted = False
                    logging.getLogger(__name__).warning(
                        "analysis_flow: append_run 記帳例外，落 record_unledgered_spend 保守估計",
                        exc_info=True,
                    )
                if not persisted:
                    budget_guard.record_unledgered_spend(total_cost_usd)
                    if reservation is not None and not shared_reservation:
                        reservation_release_safe = True
                    if on_accounted is not None and body_error is None:
                        accounting_error = MultiAngleAuthorityError(
                            "atomic accounting has no durable ledger receipt"
                        )
                else:
                    if reservation is not None:
                        reservation_release_safe = True
                    if on_accounted is not None:
                        on_accounted({
                            "ledger_receipt": ledger_record["run_id"],
                            "accounting_token": hashlib.sha256(
                                json.dumps(
                                    ledger_record, sort_keys=True, separators=(",", ":")
                                ).encode()
                            ).hexdigest(),
                            "actual_cost_usd": Decimal(str(total_cost_usd)),
                            "tokens_in": sum(int(c["tokens_in"]) for c in new_calls),
                            "tokens_out": sum(int(c["tokens_out"]) for c in new_calls),
                            "outcome": ledger_record["accounting_outcome"],
                        })
            if (
                shared_reservation
                and not reservation_release_safe
                and body_error is None
            ):
                accounting_error = MultiAngleAuthorityError(
                    "shared Bedrock reservation retained for reconciliation"
                )
        except Exception:
            if on_accounted is not None and body_error is None:
                accounting_error = MultiAngleAuthorityError(
                    "atomic Bedrock accounting could not be persisted"
                )
            elif (
                reservation is not None
                and not reservation_release_safe
                and body_error is None
            ):
                accounting_error = MultiAngleAuthorityError(
                    "Bedrock accounting failed; reservation retained fail-closed"
                )
            logging.getLogger(__name__).warning(
                "analysis_flow: bedrock 花費記帳失敗（cap 帳本可能少計這筆）", exc_info=True,
            )
        finally:
            # codex + harper CISO 雙審 HIGH：記帳必須先於釋放預留完成——見
            # docstring。巢狀 finally 保證無論上面記帳成功/丟例外，release
            # 一定執行（不因記帳例外漏放預留），但文字順序＋巢狀結構確保
            # release 永遠在記帳嘗試「之後」才生效，關掉並發 job 讀到偏低
            # `daily_cost_usd()`、誤判有額度繞過 cap 的 TOCTOU 空窗。
            if reservation is not None and reservation_release_safe:
                try:
                    budget_guard.release_request_budget(
                        reservation, backend=reservation_backend
                    )
                except Exception:
                    logging.getLogger(__name__).warning(
                        "analysis_flow: release_request_budget 失敗", exc_info=True,
                    )
            elif reservation is not None:
                logging.getLogger(__name__).critical(
                    "analysis_flow: accounting 無可靠 receipt/fallback；"
                    "保留 reservation=%s backend=%s fail-closed，"
                    "等待 reconcile/manual，禁止重開 admission",
                    reservation,
                    "dynamodb" if shared_reservation else "local",
                )
        if accounting_error is not None and body_error is None:
            raise accounting_error


# Issue #570: three-track learning emission hooks. These wrappers live at
# module scope so the ``AnalysisFlow._worker`` call sites stay narrow and the
# import of :mod:`trustforge.three_track_wiring` only happens when emission
# is actually enabled (lazy). Each wrapper is structurally fail-soft: even if
# the underlying helper raises unexpectedly, the analysis path is unaffected.
def _emit_three_track_learning_on_success(flow: "AnalysisFlow", job_id: str) -> None:
    try:
        from .three_track_wiring import emit_for_completed_job
        emit_for_completed_job(flow, job_id)
    except Exception:
        logging.getLogger(__name__).exception(
            "three-track learning SUCCESS emission failed (fail-soft) "
            "for job_id=%s", job_id,
        )


def _emit_three_track_learning_on_failure(
    flow: "AnalysisFlow", job_id: str, error: BaseException,
) -> None:
    try:
        from .three_track_wiring import emit_for_failed_job
        emit_for_failed_job(flow, job_id, error=error)
    except Exception:
        logging.getLogger(__name__).exception(
            "three-track learning FAILURE emission failed (fail-soft) "
            "for job_id=%s", job_id,
        )


def _is_connection_level_error(exc: BaseException) -> bool:
    """Whether a cached thread-local DB connection must be discarded."""
    sqlstate = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
    if isinstance(sqlstate, str) and sqlstate.startswith("08"):
        return True
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    if any(
        cls.__module__.startswith("psycopg")
        and cls.__name__ in {"OperationalError", "InterfaceError"}
        for cls in type(exc).__mro__
    ):
        return sqlstate is None or (isinstance(sqlstate, str) and sqlstate.startswith("08"))
    if isinstance(exc, sqlite3.OperationalError):
        message = str(exc).lower()
        return any(
            token in message
            for token in ("closed", "locked", "busy", "disk i/o", "unable to open", "connection")
        )
    return False


class AnalysisFlow:
    def __init__(self, path: str | Path | None = None, *, workers_per_stage: int = 1,
                 readonly: bool = False, atomic_batch_store=None):
        self.backend = os.getenv("ANALYSIS_BACKEND", "sqlite").strip().lower()
        self._pg = self.backend == "postgres"
        self.path = _db_path(path)
        self.readonly = readonly
        if not readonly and not self._pg:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.workers_per_stage = max(1, workers_per_stage)
        self._local = threading.local()
        self._connections: list[sqlite3.Connection] = []
        self._connections_lock = threading.Lock()
        self._agos_runtimes: list[Any] = []
        self._agos_runtimes_lock = threading.Lock()
        # Every stage boundary is a safe handoff point. Priority queues preserve
        # manual priority through the complete flow without interrupting work
        # that is already executing.
        self._queues = {stage: queue.PriorityQueue() for stage in STAGES}
        self._queue_sequence = itertools.count()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._timers: list[threading.Timer] = []
        self._adopted: set[str] = set()
        self._atomic_batch_store = atomic_batch_store
        if not readonly and not self._pg:
            # The additive migrations below use inspect-then-ALTER. Serialize
            # construction within this process so concurrent HTTP requests
            # cannot both act on the same stale table_info result.
            # postgres：schema 由受控 migration 預建，跳過 runtime init。
            with _SCHEMA_INIT_LOCK:
                self._init_schema()

    def _readonly_store_missing(self) -> bool:
        return self.readonly and not self.path.exists()

    def _conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            if self._pg:
                from .pg_shim import connect_analysis_flow
                conn = connect_analysis_flow()
                self._local.conn = conn
                with self._connections_lock: self._connections.append(conn)
                return conn
            target: str | Path = self.path
            kwargs: dict[str, Any] = {}
            if self.readonly:
                target = f"file:{self.path}?mode=ro"
                kwargs["uri"] = True
            conn = sqlite3.connect(
                target, timeout=2 if self.readonly else 10,
                isolation_level=None, check_same_thread=False, **kwargs,
            )
            conn.row_factory = sqlite3.Row
            try:
                conn.execute(
                    f"PRAGMA busy_timeout={2000 if self.readonly else 10000}"
                )
                # 雙後端 SQL 以 postgres 拼法為準（#1517 將 MAX 改為 GREATEST）；
                # sqlite 無內建 GREATEST，註冊等價純量函式（PG 語意：略過 NULL，
                # 全 NULL 才回 NULL）讓同一條 SQL 在 sqlite 測試路徑也能執行。
                conn.create_function(
                    "GREATEST", -1,
                    lambda *args: max(
                        (a for a in args if a is not None), default=None
                    ),
                )
                if not self.readonly:
                    # ThreadingHTTPServer may construct several flow instances
                    # concurrently. WAL negotiation is database-global, so
                    # serialize it within this process; other processes remain
                    # bounded by SQLite's connection/busy timeout above.
                    with _WAL_NEGOTIATION_LOCK:
                        conn.execute("PRAGMA journal_mode=WAL")
            except Exception:
                conn.close()
                raise
            self._local.conn = conn
            with self._connections_lock: self._connections.append(conn)
        return conn

    def _init_schema(self) -> None:
        conn = self._conn()
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS analysis_snapshots (
          snapshot_id TEXT PRIMARY KEY, coin TEXT NOT NULL, created_at REAL NOT NULL,
          source_revision TEXT NOT NULL, docs_json TEXT NOT NULL, document_count INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS analysis_jobs (
          job_id TEXT PRIMARY KEY, snapshot_id TEXT NOT NULL, coin TEXT NOT NULL,
          mode TEXT NOT NULL, question TEXT NOT NULL, question_type TEXT NOT NULL,
          state TEXT NOT NULL, current_stage TEXT NOT NULL, retry_count INTEGER NOT NULL DEFAULT 0,
          error TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
          UNIQUE(snapshot_id, coin, mode, question)
        );
        CREATE TABLE IF NOT EXISTS analysis_stage_runs (
          job_id TEXT NOT NULL, stage TEXT NOT NULL, state TEXT NOT NULL,
          queue_entered_at REAL NOT NULL, started_at REAL, finished_at REAL,
          duration_sec REAL, event_count INTEGER NOT NULL DEFAULT 0,
          retry_count INTEGER NOT NULL DEFAULT 0, error TEXT,
          PRIMARY KEY(job_id, stage)
        );
        CREATE TABLE IF NOT EXISTS analysis_results (
          result_id TEXT PRIMARY KEY, job_id TEXT NOT NULL UNIQUE, snapshot_id TEXT NOT NULL,
          coin TEXT NOT NULL, mode TEXT NOT NULL, question TEXT NOT NULL,
          payload_json TEXT NOT NULL, published_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS formal_analysis_accounting_receipts (
          job_id TEXT PRIMARY KEY, provider_operation_id TEXT NOT NULL,
          reservation_id TEXT NOT NULL, max_reserved_cost TEXT NOT NULL,
          actual_cost_micros INTEGER NOT NULL, call_count INTEGER NOT NULL,
          state TEXT NOT NULL CHECK(state IN ('collecting','final')),
          updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS formal_analysis_accounting_calls (
          accounting_token TEXT PRIMARY KEY,
          job_id TEXT NOT NULL,
          actual_cost_micros INTEGER NOT NULL,
          created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS analysis_synthesis_claims (
          snapshot_id TEXT NOT NULL, coin TEXT NOT NULL, claimed_at REAL NOT NULL,
          PRIMARY KEY(snapshot_id, coin)
        );
        CREATE TABLE IF NOT EXISTS analysis_multi_angle_runs (
          snapshot_id TEXT NOT NULL, coin TEXT NOT NULL, submitted_at REAL NOT NULL,
          PRIMARY KEY(snapshot_id, coin)
        );
        CREATE TABLE IF NOT EXISTS analysis_multi_angle_requests (
          caller_hash TEXT NOT NULL, idempotency_key_hash TEXT NOT NULL,
          payload_fingerprint TEXT NOT NULL, request_id TEXT NOT NULL,
          state TEXT NOT NULL, result_json TEXT, error_code TEXT,
          created_at REAL NOT NULL, updated_at REAL NOT NULL, expires_at REAL NOT NULL,
          PRIMARY KEY(caller_hash, idempotency_key_hash)
        );
        CREATE TABLE IF NOT EXISTS analysis_atomic_projection_queue (
          batch_id TEXT PRIMARY KEY, request_json TEXT NOT NULL,
          snapshot_json TEXT NOT NULL,
          locale TEXT NOT NULL, state TEXT NOT NULL,
          result_json TEXT, updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS formal_analysis_projection_queue (
          operation_id TEXT NOT NULL CHECK(length(operation_id) BETWEEN 1 AND 128),
          job_id TEXT NOT NULL CHECK(length(job_id) BETWEEN 1 AND 128),
          result_id TEXT NOT NULL CHECK(length(result_id) BETWEEN 1 AND 128),
          question_id TEXT NOT NULL CHECK(length(question_id) BETWEEN 1 AND 128),
          namespace TEXT NOT NULL CHECK(length(namespace) BETWEEN 1 AND 128),
          scope_locator TEXT NOT NULL CHECK(
            length(scope_locator)=64 AND scope_locator NOT GLOB '*[^0-9a-f]*'
          ),
          caller_key_id TEXT NOT NULL CHECK(length(caller_key_id) BETWEEN 1 AND 128),
          caller_scope_hmac TEXT NOT NULL CHECK(
            length(caller_scope_hmac)=64 AND caller_scope_hmac NOT GLOB '*[^0-9a-f]*'
          ),
          key_key_id TEXT NOT NULL CHECK(length(key_key_id) BETWEEN 1 AND 128),
          key_hmac TEXT NOT NULL CHECK(
            length(key_hmac)=64 AND key_hmac NOT GLOB '*[^0-9a-f]*'
          ),
          coin TEXT NOT NULL, mode TEXT NOT NULL,
          question TEXT NOT NULL CHECK(length(question) BETWEEN 1 AND 1000),
          locale TEXT NOT NULL CHECK(locale IN ('zh-Hant','en')),
          fencing_token INTEGER NOT NULL CHECK(fencing_token BETWEEN 1 AND 9223372036854775807),
          claim_token TEXT,
          claim_expires_at REAL,
          state TEXT NOT NULL CHECK(
            state IN ('pending_authority','pending','claiming','collecting','completed','execution_uncertain')
          ),
          created_at REAL NOT NULL, updated_at REAL NOT NULL,
          PRIMARY KEY(namespace,scope_locator,operation_id),
          UNIQUE(namespace,scope_locator,job_id)
        );
        CREATE INDEX IF NOT EXISTS idx_formal_projection_state
          ON formal_analysis_projection_queue(state,created_at,operation_id);
        CREATE TABLE IF NOT EXISTS formal_analysis_reconciliation_alerts (
          namespace TEXT NOT NULL,
          scope_locator TEXT NOT NULL,
          operation_id TEXT NOT NULL,
          job_id TEXT NOT NULL,
          reservation_id TEXT NOT NULL,
          reason TEXT NOT NULL,
          first_observed_at REAL NOT NULL,
          last_observed_at REAL NOT NULL,
          observation_count INTEGER NOT NULL,
          PRIMARY KEY(namespace,scope_locator,operation_id)
        );
        CREATE TABLE IF NOT EXISTS analysis_atomic_owners (
          job_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL, mode TEXT NOT NULL,
          owner_token TEXT NOT NULL, claimed_at REAL NOT NULL,
          UNIQUE(batch_id,mode)
        );
        CREATE TABLE IF NOT EXISTS analysis_atomic_terminal_failures (
          job_id TEXT PRIMARY KEY, terminal_state TEXT NOT NULL,
          finalized_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_analysis_results_lookup
          ON analysis_results(coin, mode, question, published_at DESC);
        CREATE TABLE IF NOT EXISTS analysis_questions (
          question_id TEXT PRIMARY KEY, coin TEXT NOT NULL, mode TEXT NOT NULL,
          question TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
          created_at REAL NOT NULL, updated_at REAL NOT NULL,
          UNIQUE(coin, mode, question)
        );
        CREATE TABLE IF NOT EXISTS analysis_stage_attempts (
          attempt_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, stage TEXT NOT NULL,
          attempt INTEGER NOT NULL, state TEXT NOT NULL, started_at REAL NOT NULL,
          finished_at REAL NOT NULL, duration_sec REAL NOT NULL,
          retryable INTEGER NOT NULL, error TEXT
        );
        CREATE TABLE IF NOT EXISTS analysis_dead_letters (
          job_id TEXT PRIMARY KEY, stage TEXT NOT NULL, coin TEXT NOT NULL,
          mode TEXT NOT NULL, question TEXT NOT NULL, snapshot_id TEXT NOT NULL,
          attempts INTEGER NOT NULL, error TEXT NOT NULL, failed_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS analysis_retry_queue (
          job_id TEXT NOT NULL, stage TEXT NOT NULL, next_retry_at REAL NOT NULL,
          attempt INTEGER NOT NULL, error TEXT NOT NULL,
          PRIMARY KEY(job_id, stage)
        );
        CREATE TABLE IF NOT EXISTS analysis_conversation (
          message_id TEXT PRIMARY KEY, coin TEXT NOT NULL, mode TEXT NOT NULL,
          role TEXT NOT NULL, content TEXT NOT NULL, question_id TEXT,
          job_id TEXT, snapshot_id TEXT, created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_analysis_conversation_lookup
          ON analysis_conversation(coin, mode, created_at DESC);
        CREATE TABLE IF NOT EXISTS analysis_lineage_events (
          event_id TEXT PRIMARY KEY, event_type TEXT NOT NULL,
          snapshot_id TEXT, job_id TEXT, stage TEXT,
          entity_type TEXT NOT NULL, entity_id TEXT NOT NULL,
          parent_type TEXT, parent_id TEXT, metadata_json TEXT NOT NULL,
          created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_analysis_lineage_job
          ON analysis_lineage_events(job_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_analysis_lineage_snapshot
          ON analysis_lineage_events(snapshot_id, created_at);
        CREATE TRIGGER IF NOT EXISTS analysis_lineage_no_update
          BEFORE UPDATE ON analysis_lineage_events BEGIN
            SELECT RAISE(ABORT, 'analysis_lineage_events is append-only');
          END;
        CREATE TRIGGER IF NOT EXISTS analysis_lineage_no_delete
          BEFORE DELETE ON analysis_lineage_events BEGIN
            SELECT RAISE(ABORT, 'analysis_lineage_events is append-only');
          END;
        """)
        formal_sql_row = conn.execute(
            """SELECT sql FROM sqlite_master
               WHERE type='table' AND name='formal_analysis_projection_queue'"""
        ).fetchone()
        formal_sql = formal_sql_row[0] if formal_sql_row else ""
        if "pending_authority" not in formal_sql:
            conn.execute("BEGIN IMMEDIATE")
            migrated_sql = formal_sql.replace(
                "formal_analysis_projection_queue",
                "formal_analysis_projection_queue_v2",
                1,
            ).replace(
                "state IN ('pending','claiming'",
                "state IN ('pending_authority','pending','claiming'",
            )
            conn.execute(migrated_sql)
            columns_csv = ",".join(
                row[1]
                for row in conn.execute(
                    "PRAGMA table_info(formal_analysis_projection_queue)"
                )
            )
            conn.execute(
                f"""INSERT INTO formal_analysis_projection_queue_v2({columns_csv})
                    SELECT {columns_csv} FROM formal_analysis_projection_queue"""
            )
            conn.execute("DROP TABLE formal_analysis_projection_queue")
            conn.execute(
                """ALTER TABLE formal_analysis_projection_queue_v2
                   RENAME TO formal_analysis_projection_queue"""
            )
            conn.execute(
                """CREATE INDEX idx_formal_projection_state
                   ON formal_analysis_projection_queue(state,created_at,operation_id)"""
            )
            conn.commit()
        # SQLite deployments created before manual priority support need an
        # additive migration.  Defaults preserve the previous scheduled-job
        # semantics for every existing row. BEGIN IMMEDIATE makes the
        # inspect-then-ALTER sequence safe across processes as well as threads:
        # a waiter re-reads table_info only after the active migrator commits.
        conn.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(analysis_jobs)").fetchall()}
        if "origin" not in columns:
            conn.execute("ALTER TABLE analysis_jobs ADD COLUMN origin TEXT NOT NULL DEFAULT 'scheduled'")
        if "priority" not in columns:
            conn.execute(f"ALTER TABLE analysis_jobs ADD COLUMN priority INTEGER NOT NULL DEFAULT {SCHEDULED_PRIORITY}")
        if "atomic_batch_id" not in columns:
            conn.execute("ALTER TABLE analysis_jobs ADD COLUMN atomic_batch_id TEXT")
        if "atomic_mode" not in columns:
            conn.execute("ALTER TABLE analysis_jobs ADD COLUMN atomic_mode TEXT")
        for name in (
            "formal_operation_id", "formal_provider_operation_id",
            "formal_reservation_id", "formal_max_reserved_cost",
        ):
            if name not in columns:
                conn.execute(f"ALTER TABLE analysis_jobs ADD COLUMN {name} TEXT")
        formal_columns = {
            row[1]
            for row in conn.execute(
                "PRAGMA table_info(formal_analysis_projection_queue)"
            ).fetchall()
        }
        if "claim_token" not in formal_columns:
            conn.execute(
                "ALTER TABLE formal_analysis_projection_queue ADD COLUMN claim_token TEXT"
            )
        if "claim_expires_at" not in formal_columns:
            conn.execute(
                "ALTER TABLE formal_analysis_projection_queue ADD COLUMN claim_expires_at REAL"
            )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_analysis_jobs_priority ON analysis_jobs(state,priority,created_at)")
        request_columns = {
            row[1]
            for row in conn.execute(
                "PRAGMA table_info(analysis_multi_angle_requests)"
            ).fetchall()
        }
        if "idempotency_key" in request_columns and "idempotency_key_hash" not in request_columns:
            conn.execute(
                """ALTER TABLE analysis_multi_angle_requests
                   RENAME COLUMN idempotency_key TO idempotency_key_hash"""
            )
            for row in conn.execute(
                """SELECT caller_hash,idempotency_key_hash
                   FROM analysis_multi_angle_requests"""
            ).fetchall():
                conn.execute(
                    """UPDATE analysis_multi_angle_requests
                       SET idempotency_key_hash=?
                       WHERE caller_hash=? AND idempotency_key_hash=?""",
                    (
                        hashlib.sha256(
                            row["idempotency_key_hash"].encode("utf-8")
                        ).hexdigest(),
                        row["caller_hash"],
                        row["idempotency_key_hash"],
                    ),
                )
        conn.execute("DROP INDEX IF EXISTS idx_analysis_multi_angle_request_id")
        conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_analysis_multi_angle_request_id
               ON analysis_multi_angle_requests(request_id)"""
        )
        projection_columns = {
            row[1]
            for row in conn.execute(
                "PRAGMA table_info(analysis_atomic_projection_queue)"
            ).fetchall()
        }
        if "snapshot_json" not in projection_columns:
            conn.execute(
                """ALTER TABLE analysis_atomic_projection_queue
                   ADD COLUMN snapshot_json TEXT NOT NULL DEFAULT '{}'"""
            )
        conn.commit()
        TrustFeatureStore.ensure_schema(conn)
        # Backfill the dialogue surface for databases created before conversation
        # memory existed. Deterministic IDs make this migration restart-safe.
        conn.execute("""
          INSERT OR IGNORE INTO analysis_conversation
          SELECT 'message-seed-' || question_id,coin,mode,'user',question,question_id,NULL,NULL,created_at
          FROM analysis_questions
        """)
        for row in conn.execute(
            "SELECT job_id,coin,mode,snapshot_id,payload_json,published_at FROM analysis_results",
        ).fetchall():
            try:
                content = json.loads(row["payload_json"]).get("report", {}).get("market_judgment") or "分析完成"
            except (TypeError, json.JSONDecodeError):
                content = "分析完成"
            conn.execute(
                "INSERT OR IGNORE INTO analysis_conversation VALUES(?,?,?,?,?,?,?,?,?)",
                (f"message-{row['job_id']}", row["coin"], row["mode"], "hermes", content,
                 None, row["job_id"], row["snapshot_id"], row["published_at"]),
            )

    def _append_lineage(
        self, event_type: str, *, entity_type: str, entity_id: str,
        snapshot_id: str | None = None, job_id: str | None = None,
        stage: str | None = None, parent_type: str | None = None,
        parent_id: str | None = None, metadata: dict[str, Any] | None = None,
    ) -> str:
        event_id = f"lineage-{uuid.uuid4().hex[:20]}"
        self._conn().execute(
            "INSERT INTO analysis_lineage_events VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (event_id, event_type, snapshot_id, job_id, stage, entity_type, entity_id,
             parent_type, parent_id,
             json.dumps(metadata or {}, ensure_ascii=False, sort_keys=True), time.time()),
        )
        return event_id

    def lineage(self, *, job_id: str | None = None, snapshot_id: str | None = None,
                limit: int = 500) -> list[dict[str, Any]]:
        if not job_id and not snapshot_id:
            raise ValueError("job_id or snapshot_id is required")
        clauses, params = [], []
        if job_id:
            clauses.append("job_id=?"); params.append(job_id)
        if snapshot_id:
            clauses.append("snapshot_id=?"); params.append(snapshot_id)
        params.append(max(1, min(limit, 2000)))
        rows = self._conn().execute(
            f"SELECT * FROM analysis_lineage_events WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at,event_id LIMIT ?", params,
        ).fetchall()
        output = []
        for row in rows:
            item = dict(row)
            item["metadata"] = json.loads(item.pop("metadata_json"))
            output.append(item)
        return output

    def register_question(self, coin: str, mode: str, question: str, *, enqueue: bool = True,
                          origin: str = "scheduled") -> tuple[str, str | None]:
        """Persist an active question and enqueue it against the latest committed snapshot."""
        coin, mode, question = coin.strip().upper(), mode.strip(), question.strip()
        if coin not in COIN_POOL or mode not in QUESTION_TYPES:
            raise ValueError("unsupported coin or mode")
        if not question or len(question) > 1000:
            raise ValueError("question must contain 1..1000 characters")
        if (
            origin != "manual"
            and question.casefold().startswith(RELEASE_CANARY_PREFIX.casefold())
        ):
            raise ValueError("production release canary prefix is reserved")
        # Old release canaries are the only legacy manual rows whose origin is
        # unambiguous without a schema change: the verifier owns this reserved
        # prefix, and scheduled registration above rejects it.  Do not guess for
        # arbitrary historical text; an active scheduled question without an
        # enqueued job is otherwise indistinguishable from an old manual row and
        # must remain counted fail-closed.
        existing = self._conn().execute(
            """
            SELECT count(*) FROM analysis_questions AS q
            WHERE q.coin=? AND q.mode=? AND q.active=1
              AND q.question NOT LIKE ?
            """,
            (coin, mode, f"{RELEASE_CANARY_PREFIX}%"),
        ).fetchone()[0]
        known = self._conn().execute(
            "SELECT active FROM analysis_questions WHERE coin=? AND mode=? AND question=?",
            (coin, mode, question),
        ).fetchone()
        if (
            origin != "manual"
            and existing >= 20
            and (known is None or known["active"] == 0)
        ):
            raise ValueError("active question limit reached")
        now = time.time()
        question_id = "question-" + hashlib.sha256(f"{coin}\0{mode}\0{question}".encode()).hexdigest()[:20]
        active = 0 if origin == "manual" else 1
        self._conn().execute("""
            INSERT INTO analysis_questions VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(coin,mode,question) DO UPDATE SET
                active=GREATEST(analysis_questions.active, excluded.active),
                updated_at=excluded.updated_at
        """, (question_id, coin, mode, question, active, now, now))
        message_id = "message-" + hashlib.sha256(
            f"user\0{question_id}\0{int(now)}".encode(),
        ).hexdigest()[:20]
        self._conn().execute(
            "INSERT OR IGNORE INTO analysis_conversation VALUES(?,?,?,?,?,?,?,?,?)",
            (message_id, coin, mode, "user", question, question_id, None, None, now),
        )
        snap = self._conn().execute(
            "SELECT snapshot_id FROM analysis_snapshots WHERE coin=? ORDER BY created_at DESC LIMIT 1", (coin,),
        ).fetchone()
        job_id = self.enqueue_job(snap[0], mode, question, origin=origin) if snap and enqueue else None
        return question_id, job_id

    def submit_manual(self, coin: str, mode: str, question: str,
                      *, locale: str = DEFAULT_NARRATIVE_LOCALE) -> tuple[str, str | None]:
        """Create a high-priority, snapshot-isolated job for an explicit user run.

        This deliberately does not consult the Hermes autonomy toggle: that
        toggle controls scheduled refresh creation only.  The normal snapshot
        ingestion and downstream pipeline remain subject to their existing
        source, Bedrock and cost controls.

        `locale` (N11) selects the narrative output language and rides on the
        in-memory stage package only — see `enqueue_job`.
        """
        # Validate and persist the intent before collecting live sources.  Bad
        # input must never trigger a chargeable/network ingestion attempt.
        coin, mode, question = coin.strip().upper(), mode.strip(), question.strip()
        question_id, _ = self.register_question(
            coin, mode, question, enqueue=False, origin="manual"
        )
        locale = normalize_locale(locale)
        canonical_key = f"{coin}\0{mode}\0{question}"
        with _manual_dedup_lock(self.path, canonical_key):
            existing = self._conn().execute("""
              SELECT job_id FROM analysis_jobs
              WHERE coin=? AND mode=? AND question=? AND origin='manual'
              AND state IN ('queued','running','completed') AND created_at>=?
              ORDER BY created_at DESC LIMIT 1
            """, (coin, mode, question, time.time() - MANUAL_DEDUP_WINDOW_SEC)).fetchone()
            if existing:
                existing_job_id = existing["job_id"]
                # N11: `analysis_jobs` has UNIQUE(snapshot_id, coin, mode,
                # question) with no `locale` column (schema change is CDO
                # scope, not touched here). Reusing this row is correct for
                # dedup purposes, but if the caller asked for a *different*
                # locale than whatever this job last published, blindly
                # returning it silently serves a stale-language report — the
                # exact N11 production bug. Re-drive the same job through the
                # pipeline instead so the reused row picks up the requested
                # locale. Locale is tracked durably via `analysis_lineage_events`
                # (see `_locale_for_job`), not in-process state, because the
                # daemon that actually executes the stages runs in a
                # *different OS process* (`run_analysis_flow.py --daemon`)
                # from whichever process called `submit_manual`.
                if self._locale_for_job(existing_job_id) == locale:
                    return question_id, existing_job_id
                self._append_lineage(
                    "job_relocalized", entity_type="analysis_job", entity_id=existing_job_id,
                    job_id=existing_job_id, metadata={"locale": locale},
                )
                self._conn().execute(
                    "UPDATE analysis_jobs SET state='queued',current_stage=?,error=NULL,updated_at=? WHERE job_id=?",
                    (STAGES[0], time.time(), existing_job_id),
                )
                self._checkpoint(existing_job_id, STAGES[0], "queued")
                self._put_package(STAGES[0], {"job_id": existing_job_id, "locale": locale})
                self._adopted.add(existing_job_id)
                return question_id, existing_job_id
            snapshot_id = self.create_snapshot(coin, query=question)
            job_id = self.enqueue_job(snapshot_id, mode, question, origin="manual",
                                      locale=locale)
            if job_id is None:
                existing = self._conn().execute(
                    "SELECT job_id FROM analysis_jobs WHERE snapshot_id=? AND coin=? AND mode=? AND question=?",
                    (snapshot_id, coin, mode, question),
                ).fetchone()
                job_id = existing["job_id"] if existing else None
            return question_id, job_id

    def plan_formal_manual(
        self, coin: str, mode: str, question: str, *, locale: str,
        fresh: bool, operation_id: str, identity: FormalRunIdentity,
    ) -> dict[str, str | None]:
        """Plan an independent formal intent without creating a snapshot.

        The returned created identity is deterministic from the already durable
        operation identity.  Callers MUST bind their shared outbox before
        invoking :meth:`enqueue_formal_projection`.  This local dark projection
        deliberately does not implement cross-key 300-second content reuse;
        that decision requires the B2 shared-authority content transaction.
        """
        coin, mode, question = coin.strip().upper(), mode.strip(), question.strip()
        if coin not in COIN_POOL or mode not in QUESTION_TYPES:
            raise ValueError("unsupported coin or mode")
        if not question or len(question) > 1000:
            raise ValueError("question must contain 1..1000 characters")
        locale = normalize_locale(locale)
        if not isinstance(fresh, bool):
            raise ValueError("fresh must be boolean")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9._:-]{0,127}", operation_id):
            raise ValueError("invalid operation id")
        if not isinstance(identity, FormalRunIdentity):
            raise TypeError("identity must be a validated formal-run identity")
        question_id, job_id, result_id = _formal_projection_ids(
            identity, operation_id, coin, mode, question
        )
        return {
            "disposition": "fresh-created" if fresh else "created",
            "question_id": question_id,
            "job_id": job_id,
            "result_id": result_id,
        }

    def enqueue_formal_projection(
        self, coin: str, mode: str, question: str, *, locale: str, job_id: str,
        operation_id: str, identity: FormalRunIdentity, fencing_token: int,
        pending_authority: bool = False,
    ) -> tuple[str, str]:
        """Durably enqueue a local projection without collecting or dispatching.

        This is the recovery boundary after the shared authority's dispatch
        claim.  A separate reconciler owns external collection; the HTTP
        process never crosses that unknown-result boundary.  ``question_id`` in
        this dedicated queue is the caller-scope-bound external formal alias;
        formal intent creation deliberately does not write the unscoped legacy
        ``analysis_questions`` registry or consume its global active-question
        quota.
        """
        coin, mode, question = coin.strip().upper(), mode.strip(), question.strip()
        if coin not in COIN_POOL or mode not in QUESTION_TYPES:
            raise ValueError("unsupported coin or mode")
        if not question or len(question) > 1000:
            raise ValueError("question must contain 1..1000 characters")
        locale = normalize_locale(locale)
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9._:-]{0,127}", operation_id):
            raise ValueError("invalid operation id")
        if not isinstance(identity, FormalRunIdentity):
            raise TypeError("identity must be a validated formal-run identity")
        if (
            isinstance(fencing_token, bool)
            or not isinstance(fencing_token, int)
            or not 1 <= fencing_token <= 9_223_372_036_854_775_807
        ):
            raise ValueError("fencing token must be a positive integer")
        question_id, expected_job_id, result_id = _formal_projection_ids(
            identity, operation_id, coin, mode, question
        )
        if job_id != expected_job_id:
            raise ValueError("job id is not deterministic for scoped operation")
        now = time.time()
        conn = self._conn()
        expected = (
            job_id, result_id, question_id, identity.namespace, identity.scope_locator,
            identity.caller_scope_hmac.key_id, identity.caller_scope_hmac.digest,
            identity.key_hmac.key_id, identity.key_hmac.digest,
            coin, mode, question, locale, fencing_token,
        )
        fields = (
            "job_id", "result_id", "question_id", "namespace", "scope_locator",
            "caller_key_id", "caller_scope_hmac", "key_key_id", "key_hmac",
            "coin", "mode", "question", "locale", "fencing_token",
        )
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                """SELECT * FROM formal_analysis_projection_queue
                   WHERE namespace=? AND scope_locator=? AND operation_id=?""",
                (identity.namespace, identity.scope_locator, operation_id),
            ).fetchone()
            if existing is not None:
                if (
                    existing["state"] not in _FORMAL_INTENT_STATES
                    or tuple(existing[field] for field in fields) != expected
                ):
                    raise MultiAngleAuthorityError(
                        "formal deterministic projection conflicts with durable intent"
                    )
                if (
                    not pending_authority
                    and existing["state"] == "pending_authority"
                    and existing["claim_token"] is None
                ):
                    conn.execute(
                        """UPDATE formal_analysis_projection_queue
                           SET state='pending',updated_at=?
                           WHERE namespace=? AND scope_locator=? AND operation_id=?
                             AND state='pending_authority' AND claim_token IS NULL""",
                        (now, identity.namespace, identity.scope_locator, operation_id),
                    )
                conn.commit()
                return question_id, job_id
            initial_state = "pending_authority" if pending_authority else "pending"
            conn.execute(
                """INSERT INTO formal_analysis_projection_queue
                   (operation_id,job_id,result_id,question_id,namespace,scope_locator,
                    caller_key_id,caller_scope_hmac,key_key_id,key_hmac,
                    coin,mode,question,locale,fencing_token,state,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (operation_id, *expected, initial_state, now, now),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return question_id, job_id

    def cancel_staged_formal_projection(
        self, *, identity: FormalRunIdentity, operation_id: str
    ) -> None:
        self._conn().execute(
            """DELETE FROM formal_analysis_projection_queue
               WHERE namespace=? AND scope_locator=? AND operation_id=?
                 AND state='pending_authority' AND claim_token IS NULL""",
            (identity.namespace, identity.scope_locator, operation_id),
        )

    def reconcile_staged_formal_projections(self, store, budget=None) -> int:
        """Activate only staged payloads whose shared bind is authoritative."""
        rows = self._conn().execute(
            """SELECT * FROM formal_analysis_projection_queue
               WHERE state='pending_authority' AND claim_token IS NULL
               ORDER BY created_at,operation_id LIMIT 100"""
        ).fetchall()
        activated = 0
        for raw in rows:
            row = dict(raw)
            identity = FormalRunIdentity(
                namespace=row["namespace"],
                scope_locator=row["scope_locator"],
                caller_scope_hmac=HmacValue(
                    row["caller_key_id"], row["caller_scope_hmac"]
                ),
                key_hmac=HmacValue(row["key_key_id"], row["key_hmac"]),
            )
            resolution = store.dispatch_resolution(
                identity=identity, fencing_token=int(row["fencing_token"])
            )
            if resolution == "pending":
                cursor = self._conn().execute(
                    """UPDATE formal_analysis_projection_queue
                       SET state='pending',updated_at=?
                       WHERE namespace=? AND scope_locator=? AND operation_id=?
                         AND state='pending_authority' AND claim_token IS NULL""",
                    (time.time(), row["namespace"], row["scope_locator"], row["operation_id"]),
                )
                activated += cursor.rowcount
                continue
            if resolution in {"claimed", "uncertain", "completed"}:
                logging.getLogger(__name__).critical(
                    "formal reservation retained for reconciliation: "
                    "operation=%s resolution=%s",
                    row["operation_id"],
                    resolution,
                )
                continue
            # Never race an in-flight HTTP owner. After two lease intervals,
            # fence the acquired authority terminal before releasing a token.
            if budget is None or time.time() - float(row["created_at"]) < 60:
                continue
            reservation_id = "br_" + hashlib.sha256(
                str(row["operation_id"]).encode()
            ).hexdigest()[:32]
            reservation = budget.lookup(reservation_id)
            if reservation is None:
                continue
            now = datetime.now(UTC)
            try:
                store.fail_terminal(
                    identity=identity,
                    fencing_token=int(row["fencing_token"]),
                    response=TerminalSafeResponse(
                        status=503,
                        code="reservation_reconciled_before_dispatch",
                        schema_version="error/v1",
                        body={
                            "ok": False,
                            "data": None,
                            "error": {
                                "code": "reservation_reconciled_before_dispatch"
                            },
                        },
                        replay_headers={},
                    ),
                    now=now,
                    expires_at=now + timedelta(hours=24),
                )
            except Exception:
                # Bind/dispatch may have won the fence. Retain capacity and
                # retry from freshly observed authority state next cycle.
                continue
            budget.release(reservation)
            self.cancel_staged_formal_projection(
                identity=identity, operation_id=str(row["operation_id"])
            )
        return activated

    def claim_formal_projection(self, *, lease_seconds: int = 30) -> dict[str, object] | None:
        """Claim one local intent without crossing the shared dispatch boundary."""
        if lease_seconds <= 0:
            raise ValueError("claim lease must be positive")
        conn = self._conn()
        now = time.time()
        claim_token = secrets.token_hex(16)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """SELECT * FROM formal_analysis_projection_queue
                   WHERE state='pending'
                      OR (state IN ('claiming','collecting') AND claim_expires_at<=?)
                   ORDER BY CASE state WHEN 'claiming' THEN 0 ELSE 1 END,
                            created_at, operation_id
                   LIMIT 1""",
                (now,),
            ).fetchone()
            if row is None:
                conn.commit()
                return None
            cursor = conn.execute(
                """UPDATE formal_analysis_projection_queue
                   SET state=CASE WHEN state='pending' THEN 'claiming' ELSE state END,
                       claim_token=?, claim_expires_at=?, updated_at=?
                   WHERE namespace=? AND scope_locator=? AND operation_id=?
                     AND (
                       state='pending'
                       OR (state IN ('claiming','collecting') AND claim_expires_at<=?)
                     )""",
                (
                    claim_token,
                    now + lease_seconds,
                    now,
                    row["namespace"],
                    row["scope_locator"],
                    row["operation_id"],
                    now,
                ),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                return None
            conn.commit()
            claimed = dict(row)
            claimed["state"] = "claiming" if row["state"] == "pending" else row["state"]
            claimed["claim_token"] = claim_token
            claimed["claim_expires_at"] = now + lease_seconds
            return claimed
        except Exception:
            conn.rollback()
            raise

    def set_formal_projection_state(
        self,
        *,
        namespace: str,
        scope_locator: str,
        operation_id: str,
        expected: str,
        state: str,
        claim_token: str,
        alert_reason: str | None = None,
    ) -> None:
        if expected not in _FORMAL_INTENT_STATES or state not in _FORMAL_INTENT_STATES:
            raise ValueError("invalid formal projection transition")
        if state == "execution_uncertain" and not alert_reason:
            raise ValueError("uncertain formal projection requires an alert reason")
        conn = self._conn()
        now = time.time()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                """UPDATE formal_analysis_projection_queue SET state=?, updated_at=?
                   WHERE namespace=? AND scope_locator=? AND operation_id=? AND state=?
                     AND claim_token=?""",
                (
                    state,
                    now,
                    namespace,
                    scope_locator,
                    operation_id,
                    expected,
                    claim_token,
                ),
            )
            if cursor.rowcount != 1:
                raise MultiAngleAuthorityError(
                    "formal projection transition lost authority"
                )
            if state == "execution_uncertain":
                row = conn.execute(
                    """SELECT job_id FROM formal_analysis_projection_queue
                       WHERE namespace=? AND scope_locator=? AND operation_id=?""",
                    (namespace, scope_locator, operation_id),
                ).fetchone()
                reservation_id = "br_" + hashlib.sha256(
                    operation_id.encode()
                ).hexdigest()[:32]
                conn.execute(
                    """INSERT INTO formal_analysis_reconciliation_alerts
                       (namespace,scope_locator,operation_id,job_id,reservation_id,
                        reason,first_observed_at,last_observed_at,observation_count)
                       VALUES(?,?,?,?,?,?,?,?,1)
                       ON CONFLICT(namespace,scope_locator,operation_id) DO UPDATE SET
                         reason=excluded.reason,
                         last_observed_at=excluded.last_observed_at,
                         observation_count=
                           formal_analysis_reconciliation_alerts.observation_count+1""",
                    (
                        namespace,
                        scope_locator,
                        operation_id,
                        str(row["job_id"]),
                        reservation_id,
                        str(alert_reason),
                        now,
                        now,
                    ),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def formal_reconciliation_alerts(self) -> list[dict[str, object]]:
        """Return durable operator-visible lineage for retained reservations."""
        return [
            dict(row)
            for row in self._conn().execute(
                """SELECT * FROM formal_analysis_reconciliation_alerts
                   ORDER BY first_observed_at,operation_id"""
            ).fetchall()
        ]

    def _atomic_store(self):
        if self._atomic_batch_store is not None:
            return self._atomic_batch_store
        from .multi_angle_batch_store import (
            DynamoDBAtomicMultiAngleBatchStore,
            SQLiteAtomicMultiAngleBatchStore,
        )
        from .runtime_control import is_production_environment

        config_version = os.getenv(
            "TRUSTFORGE_ATOMIC_BATCH_CONFIG_VERSION", ""
        ).strip()
        if is_production_environment():
            table = os.getenv("TRUSTFORGE_ATOMIC_BATCH_TABLE", "").strip()
            region = os.getenv("AWS_REGION", "").strip()
            shared_db = os.getenv(
                "TRUSTFORGE_SHARED_ANALYSIS_DB_PATH", ""
            ).strip()
            if (
                not table
                or not region
                or not config_version
                or not budget_guard.atomic_batch_exclusive_enabled()
                or not shared_db
                or Path(shared_db).resolve() != self.path.resolve()
            ):
                raise MultiAngleAuthorityError(
                    "production atomic batch authority/exclusive shared projection "
                    "storage is not configured"
                )
            try:
                import boto3

                store = DynamoDBAtomicMultiAngleBatchStore(
                    client=boto3.client("dynamodb", region_name=region),
                    table_name=table,
                )
            except Exception as exc:
                raise MultiAngleAuthorityError(
                    "production atomic batch authority is unavailable"
                ) from exc
        else:
            config_version = config_version or "local-v1"
            store = SQLiteAtomicMultiAngleBatchStore(str(self.path))
            day = datetime.now(UTC).date().isoformat()
            raw_remaining = os.getenv(
                "TRUSTFORGE_ATOMIC_BATCH_LOCAL_REMAINING_USD", "1000"
            )
            try:
                remaining = Decimal(raw_remaining)
                store.ensure_budget(
                    day=day,
                    remaining_usd=remaining,
                    config_version=config_version,
                )
            except Exception as exc:
                raise MultiAngleAuthorityError(
                    "local atomic batch authority bootstrap failed"
                ) from exc
        self._atomic_batch_store = store
        return store

    def _materialize_atomic_batch(
        self,
        *,
        coin: str,
        locale: str,
        snapshot_id: str,
        batch_id: str,
        authority_job_ids: tuple[str, ...],
    ) -> dict[str, Any]:
        """Project one authority manifest into SQLite, all five or zero."""
        if len(authority_job_ids) != len(MODES):
            raise MultiAngleAuthorityError("authority manifest does not contain five jobs")
        planned = [
            (mode, MODES[mode][1].format(coin=coin), job_id)
            for mode, job_id in zip(MODES, authority_job_ids, strict=True)
        ]
        conn = self._conn()
        now = time.time()
        try:
            conn.execute("BEGIN IMMEDIATE")
            snapshot = conn.execute(
                "SELECT coin FROM analysis_snapshots WHERE snapshot_id=?", (snapshot_id,)
            ).fetchone()
            if snapshot is None or snapshot["coin"] != coin:
                raise MultiAngleAuthorityError(
                    "authority snapshot is unavailable for worker projection"
                )
            existing = conn.execute(
                """SELECT job_id,mode,atomic_batch_id FROM analysis_jobs
                   WHERE atomic_batch_id=?""",
                (batch_id,),
            ).fetchall()
            if existing:
                observed = {
                    (row["mode"], row["job_id"], row["atomic_batch_id"]) for row in existing
                }
                expected = {
                    (mode, job_id, batch_id) for mode, _question, job_id in planned
                }
                if observed != expected:
                    raise MultiAngleAuthorityError(
                        "atomic worker projection is incomplete or inconsistent"
                    )
            else:
                pending = conn.execute(
                    "SELECT count(*) FROM analysis_jobs WHERE state IN ('queued','running')"
                ).fetchone()[0]
                if pending + len(planned) > QUEUE_CAPACITY:
                    raise MultiAngleCapacityError(
                        f"佇列剩餘容量不足，五角度需同時保留 {len(planned)} 個位置"
                    )
                conn.execute(
                    """INSERT OR IGNORE INTO analysis_multi_angle_runs
                       (snapshot_id,coin,submitted_at) VALUES(?,?,?)""",
                    (snapshot_id, coin, now),
                )
                for mode, mode_question, job_id in planned:
                    qtype = QUESTION_TYPES[mode]
                    conn.execute(
                        """INSERT INTO analysis_jobs(
                             job_id,snapshot_id,coin,mode,question,question_type,
                             state,current_stage,retry_count,error,created_at,updated_at,
                             origin,priority,atomic_batch_id,atomic_mode
                           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            job_id, snapshot_id, coin, mode, mode_question, qtype.value,
                            "queued", STAGES[0], 0, None, now, now, "manual",
                            MANUAL_PRIORITY, batch_id, mode,
                        ),
                    )
                    self._checkpoint(job_id, STAGES[0], "queued")
                    self._append_lineage(
                        "job_enqueued", entity_type="analysis_job", entity_id=job_id,
                        snapshot_id=snapshot_id, job_id=job_id,
                        parent_type="atomic_batch", parent_id=batch_id,
                        metadata={
                            "coin": coin, "mode": mode, "question_type": qtype.value,
                            "origin": "manual", "priority": MANUAL_PRIORITY,
                            "locale": locale, "atomic_budget": True,
                        },
                    )
                self._append_lineage(
                    "multi_angle_submitted", entity_type="multi_angle_run",
                    entity_id=f"ma-{snapshot_id}", snapshot_id=snapshot_id,
                    parent_type="atomic_batch", parent_id=batch_id,
                    metadata={"coin": coin, "locale": locale, "batch_id": batch_id},
                )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        job_ids = {
            mode: job_id
            for mode, _question, job_id in planned
        }
        for mode, mode_question, job_id in planned:
            try:
                self.register_question(coin, mode, mode_question, enqueue=False)
                self._put_package(
                    STAGES[0],
                    {"job_id": job_id, "priority": MANUAL_PRIORITY, "locale": locale},
                )
                self._adopted.add(job_id)
            except Exception:
                logging.getLogger(__name__).warning(
                    "atomic multi-angle dispatch will be recovered for %s",
                    job_id,
                    exc_info=True,
                )
        return {
            "snapshot_id": snapshot_id,
            "job_ids": job_ids,
            "coin": coin,
            "batch_id": batch_id,
        }

    def _submit_multi_angle_atomic(
        self,
        coin: str,
        question: str,
        *,
        locale: str,
        caller_id: str,
        idempotency_key: str,
        admission_check: Callable[[], None] | None,
    ) -> dict[str, Any]:
        from .multi_angle_batch_store import (
            AtomicBatchRequest,
            BatchConflictError,
            BatchStoreBackendError,
            BatchStoreIntegrityError,
        )

        if admission_check is not None:
            admission_check()
        caller_hash = hashlib.sha256(caller_id.encode()).hexdigest()
        key_hash = hashlib.sha256(idempotency_key.encode()).hexdigest()
        fingerprint = hashlib.sha256(
            json.dumps(
                {"coin": coin, "question": question, "locale": locale},
                ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ).encode()
        ).hexdigest()
        batch_id = "ma-" + hashlib.sha256(
            f"{caller_hash}:{key_hash}".encode()
        ).hexdigest()[:24]
        now = int(time.time())
        day = datetime.fromtimestamp(now, UTC).date().isoformat()
        config_version = os.getenv(
            "TRUSTFORGE_ATOMIC_BATCH_CONFIG_VERSION", ""
        ).strip() or "local-v1"
        try:
            batch_cost = (
                Decimal(str(budget_guard.multi_angle_angle_max_cost_usd()))
                * len(MODES)
            ).quantize(Decimal("0.000001"), rounding=ROUND_CEILING)
        except (ValueError, ArithmeticError) as exc:
            raise MultiAngleAuthorityError(
                "multi-angle cost authority configuration is invalid"
            ) from exc
        store = self._atomic_store()
        probe = AtomicBatchRequest(
            batch_id=batch_id, caller_hash=caller_hash,
            idempotency_key_hash=key_hash, request_fingerprint=fingerprint,
            coin=coin, snapshot_id=f"snap-pending-{batch_id}",
            day=day, batch_cost_usd=batch_cost,
            config_version=config_version, created_at=now,
        )
        try:
            replay = store.find_replay(probe)
        except BatchConflictError as exc:
            raise MultiAngleIdempotencyConflictError(str(exc)) from exc
        except (BatchStoreBackendError, BatchStoreIntegrityError) as exc:
            logging.getLogger(__name__).error(
                "multi_angle_authority_unavailable phase=find_replay error_type=%s",
                type(exc).__name__,
            )
            raise MultiAngleAuthorityError(str(exc)) from exc
        if replay is not None:
            return self._materialize_atomic_batch(
                coin=coin, locale=locale, snapshot_id=str(replay.snapshot_id),
                batch_id=replay.batch_id, authority_job_ids=replay.job_ids,
            )

        pending = self._conn().execute(
            "SELECT count(*) FROM analysis_jobs WHERE state IN ('queued','running')"
        ).fetchone()[0]
        if pending + len(MODES) > QUEUE_CAPACITY:
            raise MultiAngleCapacityError(
                f"佇列剩餘容量不足，五角度需同時保留 {len(MODES)} 個位置"
            )
        before = {
            row[0] for row in self._conn().execute(
                "SELECT snapshot_id FROM analysis_snapshots"
            ).fetchall()
        }
        content_snapshot_id = self.create_snapshot(coin, query=question)
        created_snapshots = (
            {content_snapshot_id} if content_snapshot_id not in before else set()
        )
        # Each admitted authority batch owns an immutable projection snapshot.
        # Copying the content-addressed snapshot avoids the legacy
        # UNIQUE(snapshot,coin,mode,question) key collapsing distinct paid
        # batches while retaining the exact source revision/docs.
        snapshot_id = (
            f"snap-{coin.lower()}-"
            f"{hashlib.sha256(batch_id.encode()).hexdigest()[:16]}"
        )
        if snapshot_id != content_snapshot_id:
            source = self._conn().execute(
                """SELECT source_revision,docs_json,document_count
                   FROM analysis_snapshots WHERE snapshot_id=?""",
                (content_snapshot_id,),
            ).fetchone()
            cursor = self._conn().execute(
                "INSERT OR IGNORE INTO analysis_snapshots VALUES(?,?,?,?,?,?)",
                (
                    snapshot_id, coin, time.time(), source["source_revision"],
                    source["docs_json"], source["document_count"],
                ),
            )
            if cursor.rowcount:
                created_snapshots.add(snapshot_id)
        request = dataclasses.replace(probe, snapshot_id=snapshot_id)
        request_json = json.dumps(
            {
                **dataclasses.asdict(request),
                "batch_cost_usd": str(request.batch_cost_usd),
            },
            sort_keys=True,
        )
        snapshot_row = self._conn().execute(
            "SELECT * FROM analysis_snapshots WHERE snapshot_id=?", (snapshot_id,)
        ).fetchone()
        snapshot_json = json.dumps(dict(snapshot_row), sort_keys=True)
        self._conn().execute(
            """INSERT INTO analysis_atomic_projection_queue
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT (batch_id) DO UPDATE SET
                 request_json=EXCLUDED.request_json, snapshot_json=EXCLUDED.snapshot_json,
                 locale=EXCLUDED.locale, state=EXCLUDED.state,
                 result_json=EXCLUDED.result_json, updated_at=EXCLUDED.updated_at""",
            (
                batch_id, request_json, snapshot_json, locale,
                "pending_authority", None, time.time(),
            ),
        )
        authority_succeeded = False
        try:
            result = store.create_batch(request)
            if not result.admitted:
                self._conn().execute(
                    "DELETE FROM analysis_atomic_projection_queue WHERE batch_id=?",
                    (batch_id,),
                )
                raise MultiAngleBudgetError(
                    "authoritative budget cannot admit five-angle batch"
                )
            authority_succeeded = True
            resolved_snapshot = str(result.snapshot_id)
            result_json = json.dumps(
                {
                    "batch_id": result.batch_id,
                    "snapshot_id": resolved_snapshot,
                    "job_ids": list(result.job_ids),
                },
                sort_keys=True,
            )
            self._conn().execute(
                """UPDATE analysis_atomic_projection_queue
                   SET state='admitted',result_json=?,updated_at=?
                   WHERE batch_id=?""",
                (result_json, time.time(), batch_id),
            )
            if resolved_snapshot != snapshot_id:
                for created_snapshot in created_snapshots:
                    self._conn().execute(
                        """DELETE FROM analysis_snapshots WHERE snapshot_id=?
                           AND NOT EXISTS(
                             SELECT 1 FROM analysis_jobs WHERE snapshot_id=?
                           )""",
                        (created_snapshot, created_snapshot),
                    )
            materialized = self._materialize_atomic_batch(
                coin=coin, locale=locale, snapshot_id=resolved_snapshot,
                batch_id=result.batch_id, authority_job_ids=result.job_ids,
            )
            for created_snapshot in created_snapshots - {resolved_snapshot}:
                self._conn().execute(
                    """DELETE FROM analysis_snapshots WHERE snapshot_id=?
                       AND NOT EXISTS(
                         SELECT 1 FROM analysis_jobs WHERE snapshot_id=?
                       )""",
                    (created_snapshot, created_snapshot),
                )
            self._conn().execute(
                "DELETE FROM analysis_atomic_projection_queue WHERE batch_id=?",
                (batch_id,),
            )
            return materialized
        except BatchConflictError as exc:
            raise MultiAngleIdempotencyConflictError(str(exc)) from exc
        except (BatchStoreBackendError, BatchStoreIntegrityError) as exc:
            logging.getLogger(__name__).error(
                "multi_angle_authority_unavailable phase=create_batch error_type=%s",
                type(exc).__name__,
            )
            raise MultiAngleAuthorityError(str(exc)) from exc
        finally:
            if not authority_succeeded:
                for created_snapshot in created_snapshots:
                    self._conn().execute(
                        """DELETE FROM analysis_snapshots WHERE snapshot_id=?
                           AND NOT EXISTS(
                             SELECT 1 FROM analysis_jobs WHERE snapshot_id=?
                           )""",
                        (created_snapshot, created_snapshot),
                    )

    def submit_multi_angle(
        self,
        coin: str,
        question: str,
        *,
        locale: str = DEFAULT_NARRATIVE_LOCALE,
        caller_id: str | None = None,
        idempotency_key: str | None = None,
        admission_check: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """建立同一個 snapshot，同時跑五角度（#809）。

        回傳 {snapshot_id, job_ids: {mode: job_id}, coin}。
        五角度共用同一份 immutable source snapshot（解決 G-MA-2）。
        """
        coin = coin.strip().upper()
        if coin not in COIN_POOL:
            raise ValueError(f"unsupported coin: {coin}")
        question = question.strip()
        locale = normalize_locale(locale)
        if caller_id is not None or idempotency_key is not None:
            if not caller_id or not idempotency_key:
                raise ValueError("caller_id and idempotency_key must be provided together")
            return self._submit_multi_angle_atomic(
                coin, question, locale=locale, caller_id=caller_id,
                idempotency_key=idempotency_key, admission_check=admission_check,
            )
        conn = self._conn()
        request_claim: tuple[str, str] | None = None
        if caller_id is not None or idempotency_key is not None:
            if not caller_id or not idempotency_key:
                raise ValueError("caller_id and idempotency_key must be provided together")
            caller_hash = hashlib.sha256(caller_id.encode("utf-8")).hexdigest()
            idempotency_key_hash = hashlib.sha256(
                idempotency_key.encode("utf-8")
            ).hexdigest()
            payload_fingerprint = hashlib.sha256(
                json.dumps(
                    {"coin": coin, "question": question, "locale": locale},
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            now = time.time()
            request_id = f"ma-request-{uuid.uuid4().hex[:20]}"
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    """SELECT payload_fingerprint,request_id,state,result_json,expires_at
                       FROM analysis_multi_angle_requests
                       WHERE caller_hash=? AND idempotency_key_hash=?""",
                    (caller_hash, idempotency_key_hash),
                ).fetchone()
                if existing is not None and existing["expires_at"] > now:
                    if existing["payload_fingerprint"] != payload_fingerprint:
                        raise MultiAngleIdempotencyConflictError(
                            "Idempotency-Key 已用於不同的五角度請求"
                        )
                    if existing["state"] == "completed" and existing["result_json"]:
                        result = json.loads(existing["result_json"])
                        conn.execute("COMMIT")
                        return result
                    if existing["state"] == "processing":
                        raise MultiAngleRequestInProgressError(existing["request_id"])
                active_payload = conn.execute(
                    """SELECT request_id,state,result_json,expires_at
                       FROM analysis_multi_angle_requests
                       WHERE caller_hash=? AND payload_fingerprint=? AND expires_at>?
                         AND (
                           state='processing'
                           OR (state='completed' AND updated_at>=?)
                         )
                       ORDER BY updated_at DESC LIMIT 1""",
                    (caller_hash, payload_fingerprint, now, now - 30),
                ).fetchone()
                if active_payload is not None:
                    alias_state = active_payload["state"]
                    alias_result = active_payload["result_json"]
                    conn.execute(
                        """INSERT INTO analysis_multi_angle_requests(
                             caller_hash,idempotency_key_hash,payload_fingerprint,
                             request_id,state,result_json,error_code,created_at,
                             updated_at,expires_at
                           ) VALUES(?,?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(caller_hash,idempotency_key_hash) DO UPDATE SET
                             payload_fingerprint=excluded.payload_fingerprint,
                             request_id=excluded.request_id,state=excluded.state,
                             result_json=excluded.result_json,error_code=NULL,
                             created_at=excluded.created_at,updated_at=excluded.updated_at,
                             expires_at=excluded.expires_at""",
                        (
                            caller_hash, idempotency_key_hash, payload_fingerprint,
                            active_payload["request_id"], alias_state, alias_result,
                            None, now, now, active_payload["expires_at"],
                        ),
                    )
                    if active_payload["state"] == "completed" and active_payload["result_json"]:
                        result = json.loads(active_payload["result_json"])
                        conn.execute("COMMIT")
                        return result
                    conn.execute("COMMIT")
                    raise MultiAngleRequestInProgressError(active_payload["request_id"])
                conn.execute(
                    "DELETE FROM analysis_multi_angle_requests WHERE expires_at<=?",
                    (now,),
                )
                conn.execute(
                    """INSERT INTO analysis_multi_angle_requests(
                         caller_hash,idempotency_key_hash,payload_fingerprint,request_id,state,
                         result_json,error_code,created_at,updated_at,expires_at
                       ) VALUES(?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(caller_hash,idempotency_key_hash) DO UPDATE SET
                         payload_fingerprint=excluded.payload_fingerprint,
                         request_id=excluded.request_id,state='processing',
                         result_json=NULL,error_code=NULL,created_at=excluded.created_at,
                         updated_at=excluded.updated_at,expires_at=excluded.expires_at""",
                    (
                        caller_hash, idempotency_key_hash, payload_fingerprint, request_id,
                        "processing", None, None, now, now, now + 86400,
                    ),
                )
                conn.execute("COMMIT")
                request_claim = (caller_hash, idempotency_key_hash)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            try:
                if admission_check is not None:
                    admission_check()
            except Exception:
                conn.execute(
                    """DELETE FROM analysis_multi_angle_requests
                       WHERE caller_hash=? AND request_id=?""",
                    (request_claim[0], request_id),
                )
                raise
        # 快速容量預檢放在資料收集/建立 snapshot 之前，避免明知不可能原子
        # 入列時留下孤兒 snapshot。真正防 race 的檢查仍在下方 IMMEDIATE tx。
        pending = conn.execute(
            "SELECT count(*) FROM analysis_jobs WHERE state IN ('queued','running')"
        ).fetchone()[0]
        if pending + len(MODES) > QUEUE_CAPACITY:
            if request_claim is not None:
                conn.execute(
                    """UPDATE analysis_multi_angle_requests
                       SET state='failed',error_code='capacity_unavailable',updated_at=?
                       WHERE caller_hash=? AND request_id=?""",
                    (time.time(), request_claim[0], request_id),
                )
            raise MultiAngleCapacityError(
                f"佇列剩餘容量不足，五角度需同時保留 {len(MODES)} 個位置"
            )

        # 無副作用 admission check：只確認目前可觀測的 spent + in-flight
        # reservations 尚容得下五次呼叫，不在 submit 跨 process 預扣額度。
        # 每個 worker 真正呼叫時仍各自走既有原子 fail-closed guard。
        if not budget_guard.request_budget_available(len(MODES)):
            if request_claim is not None:
                conn.execute(
                    """UPDATE analysis_multi_angle_requests
                       SET state='failed',error_code='budget_unavailable',updated_at=?
                       WHERE caller_hash=? AND request_id=?""",
                    (time.time(), request_claim[0], request_id),
                )
            raise MultiAngleBudgetError("目前可觀測預算不足以啟動五角度分析")
        snapshot_id: str | None = None
        try:
            snapshot_id = self.create_snapshot(coin, query=question)
            planned: list[tuple[str, str, str]] = []
            for mode, (_qtype, template) in MODES.items():
                mode_question = template.format(coin=coin)
                planned.append((mode, mode_question, f"flow-{uuid.uuid4().hex[:16]}"))

            now = time.time()
            conn.execute("BEGIN IMMEDIATE")
            pending = conn.execute(
                "SELECT count(*) FROM analysis_jobs WHERE state IN ('queued','running')"
            ).fetchone()[0]
            if pending + len(planned) > QUEUE_CAPACITY:
                raise MultiAngleCapacityError(
                    f"佇列剩餘容量不足，五角度需同時保留 {len(planned)} 個位置"
                )
            conn.execute(
                "INSERT INTO analysis_multi_angle_runs(snapshot_id,coin,submitted_at) VALUES(?,?,?)",
                (snapshot_id, coin, now),
            )
            for mode, mode_question, job_id in planned:
                qtype = QUESTION_TYPES[mode]
                cur = conn.execute(
                    """INSERT OR IGNORE INTO analysis_jobs(
                         job_id,snapshot_id,coin,mode,question,question_type,state,current_stage,
                         retry_count,error,created_at,updated_at,origin,priority
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (job_id, snapshot_id, coin, mode, mode_question, qtype.value,
                     "queued", STAGES[0], 0, None, now, now, "manual", MANUAL_PRIORITY),
                )
                if not cur.rowcount:
                    raise MultiAngleCapacityError("五角度工作已存在，未建立部分重複工作")
                self._checkpoint(job_id, STAGES[0], "queued")
                self._append_lineage(
                    "job_enqueued", entity_type="analysis_job", entity_id=job_id,
                    snapshot_id=snapshot_id, job_id=job_id,
                    parent_type="snapshot", parent_id=snapshot_id,
                    metadata={"coin": coin, "mode": mode,
                              "question_type": qtype.value, "origin": "manual",
                              "priority": MANUAL_PRIORITY, "locale": locale},
                )
            job_ids = {mode: job_id for mode, _question, job_id in planned}
            self._append_lineage(
                "multi_angle_submitted", entity_type="multi_angle_run",
                entity_id=f"ma-{snapshot_id}", snapshot_id=snapshot_id,
                metadata={"coin": coin, "job_ids": job_ids, "locale": locale},
            )
            result = {"snapshot_id": snapshot_id, "job_ids": job_ids, "coin": coin}
            if request_claim is not None:
                conn.execute(
                    """UPDATE analysis_multi_angle_requests
                       SET state='completed',result_json=?,error_code=NULL,updated_at=?
                       WHERE caller_hash=? AND request_id=?""",
                    (
                        json.dumps(result, ensure_ascii=False, sort_keys=True),
                        time.time(),
                        request_claim[0],
                        request_id,
                    ),
                )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            if snapshot_id is not None:
                conn.execute(
                    "DELETE FROM analysis_snapshots WHERE snapshot_id=? "
                    "AND NOT EXISTS(SELECT 1 FROM analysis_jobs WHERE snapshot_id=?)",
                    (snapshot_id, snapshot_id),
                )
            if request_claim is not None:
                conn.execute(
                    """UPDATE analysis_multi_angle_requests
                       SET state='failed',error_code='submission_failed',updated_at=?
                       WHERE caller_hash=? AND request_id=?""",
                    (time.time(), request_claim[0], request_id),
                )
            raise

        for mode, mode_question, job_id in planned:
            try:
                self.register_question(coin, mode, mode_question, enqueue=False)
            except Exception:
                logging.getLogger(__name__).warning(
                    "multi-angle question registry failed for durable job %s",
                    job_id,
                    exc_info=True,
                )
            # SQLite queue/checkpoint 是跨 process source of truth；in-memory
            # package 只是同 process 快路徑。快路徑失敗時保留 durable queued
            # state，daemon 的 reconcile/restart 會接手，不可回滾成部分 DB jobs。
            try:
                self._put_package(
                    STAGES[0],
                    {"job_id": job_id, "priority": MANUAL_PRIORITY, "locale": locale},
                )
                self._adopted.add(job_id)
            except Exception:
                logging.getLogger(__name__).warning(
                    "multi-angle in-memory dispatch failed; durable daemon will recover %s",
                    job_id,
                    exc_info=True,
                )
        return result

    def multi_angle_status(self, coin: str, snapshot_id: str | None = None) -> dict[str, Any] | None:
        """回傳指定幣種的最新 multi-angle synthesis 結果。

        支援指定 snapshot_id 或取最新。readonly safe。
        """
        if self._readonly_store_missing():
            return None
        coin = coin.strip().upper()
        if snapshot_id:
            row = self._conn().execute(
                "SELECT payload_json FROM analysis_results "
                "WHERE snapshot_id=? AND coin=? AND mode='multi_angle' "
                "ORDER BY published_at DESC LIMIT 1",
                (snapshot_id, coin),
            ).fetchone()
        else:
            row = self._conn().execute(
                "SELECT payload_json FROM analysis_results "
                "WHERE coin=? AND mode='multi_angle' "
                "ORDER BY published_at DESC LIMIT 1",
                (coin,),
            ).fetchone()
        if row is None:
            return None
        return json.loads(row["payload_json"])

    def _maybe_trigger_synthesis(self, snapshot_id: str, coin: str) -> bool:
        """檢查同 snapshot 五角度是否全部完成，觸發 synthesis（#809）。

        由 _stage_report_delivery 在 COMMIT 後 fail-soft 呼叫。
        最後完成的 job 觸發此函式。Synthesis 是確定性演算法，不呼叫 LLM。
        """
        conn = self._conn()
        submitted = conn.execute(
            "SELECT 1 FROM analysis_multi_angle_runs WHERE snapshot_id=? AND coin=?",
            (snapshot_id, coin),
        ).fetchone()
        if not submitted:
            return False
        completed = conn.execute(
            "SELECT DISTINCT mode FROM analysis_results WHERE snapshot_id=? AND coin=?",
            (snapshot_id, coin),
        ).fetchall()
        completed_modes = {row["mode"] for row in completed}
        if not set(MODES.keys()) <= completed_modes:
            return False
        # 避免重複觸發
        existing = conn.execute(
            "SELECT 1 FROM analysis_results WHERE snapshot_id=? AND coin=? AND mode='multi_angle'",
            (snapshot_id, coin),
        ).fetchone()
        if existing:
            return False
        # 原子取得 synthesis claim，避免兩個最後完成的 worker 都呼叫 LLM、
        # 重複寫 lineage。未完成或失敗時會釋放 claim，允許後續重試。
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM analysis_synthesis_claims "
                "WHERE snapshot_id=? AND coin=? AND claimed_at<?",
                (snapshot_id, coin, time.time() - STALE_RUNNING_JOB_THRESHOLD_SECONDS),
            )
            claim = conn.execute(
                "INSERT OR IGNORE INTO analysis_synthesis_claims VALUES(?,?,?)",
                (snapshot_id, coin, time.time()),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        if not claim.rowcount:
            return False
        try:
            return self._complete_claimed_synthesis(snapshot_id, coin)
        except Exception:
            conn.execute(
                "DELETE FROM analysis_synthesis_claims WHERE snapshot_id=? AND coin=?",
                (snapshot_id, coin),
            )
            raise

    def _complete_claimed_synthesis(self, snapshot_id: str, coin: str) -> bool:
        """完成已取得唯一 claim 的合成；任何例外由 caller 釋放 claim。"""
        conn = self._conn()
        from .multi_angle import (
            angle_result_from_payload,
            narrate_synthesis,
            narration_fallback,
            synthesize_angles,
        )
        angles = []
        for mode in MODES:
            row = conn.execute(
                "SELECT payload_json, job_id, question FROM analysis_results "
                "WHERE snapshot_id=? AND coin=? AND mode=? "
                "ORDER BY published_at DESC LIMIT 1",
                (snapshot_id, coin, mode),
            ).fetchone()
            if row:
                angles.append(angle_result_from_payload(
                    mode,
                    row["payload_json"],
                    job_id=row["job_id"],
                    question=row["question"],
                ))
        if len(angles) < len(MODES):
            raise RuntimeError("multi-angle inputs disappeared after synthesis claim")
        report = synthesize_angles(angles, coin, snapshot_id)
        narration = narration_fallback(report)
        # Feature switch 關閉時完全不進 live gate、不預留成本、不建立 client。
        # Resolver 預設開啟，且 env 是 Admin 無法覆蓋的 emergency kill switch。
        from .admin_config import multi_angle_narration_enabled_resolved
        narration_enabled, _ = multi_angle_narration_enabled_resolved()
        if narration_enabled:
            try:
                narration_log = ExecutionLog(run_id=f"ma-{snapshot_id}")
                with _bedrock_live_attempt(narration_log) as live:
                    client = _resolve_analysis_client(offline=not live)
                    narration = narrate_synthesis(report, client, narration_log)
            except Exception:
                narration = narration_fallback(report)
        now = time.time()
        result_id = f"result-ma-{snapshot_id}"
        payload = report.to_dict()
        if narration and narration != report.synthesis_summary:
            payload["narration"] = narration
        try:
            conn.execute(
                "INSERT INTO analysis_results VALUES(?,?,?,?,?,?,?,?)",
                (result_id, f"ma-{snapshot_id}", snapshot_id, coin, "multi_angle",
                 "五角度綜合評估", json.dumps(payload, ensure_ascii=False), now),
            )
        except sqlite3.IntegrityError:
            return False
        self._append_lineage(
            "multi_angle_synthesized", entity_type="multi_angle_result",
            entity_id=result_id, snapshot_id=snapshot_id,
            metadata={"consensus": report.consensus, "conflicts_count": len(report.conflicts),
                      "evidence_independence": report.evidence_independence},
        )
        return True

    def question_context(self, coin: str, mode: str, question: str, *, limit: int = 5) -> dict[str, Any]:
        """Retrieve semantically similar prior questions and their published answers.

        Character bigrams deliberately support Chinese without an opaque embedding
        service. Results are real SQLite memories and retain snapshot/run lineage.
        """
        coin, mode, question = coin.upper(), mode.strip(), question.strip()
        if coin not in COIN_POOL or mode not in QUESTION_TYPES or not question:
            raise ValueError("valid coin, mode and question required")
        if self._readonly_store_missing():
            return {"query": question, "matches": [], "conversation": [], "retrieval": "sqlite_char_bigram_v1"}
        rows = self._conn().execute("""
          SELECT q.question_id,q.coin,q.mode,q.question,q.updated_at,
                 r.snapshot_id,r.job_id,r.payload_json,r.published_at
          FROM analysis_questions q
          LEFT JOIN analysis_results r ON r.result_id=(
            SELECT r2.result_id FROM analysis_results r2
            WHERE r2.coin=q.coin AND r2.mode=q.mode AND r2.question=q.question
            ORDER BY r2.published_at DESC LIMIT 1
          )
          WHERE q.active=1 AND q.question NOT LIKE ?
          ORDER BY q.updated_at DESC LIMIT 300
        """, (f"{RELEASE_CANARY_PREFIX}%",)).fetchall()
        candidates: list[dict[str, Any]] = []
        for row in rows:
            similarity = _question_similarity(question, row["question"])
            if row["coin"] == coin:
                similarity += 0.12
            if row["mode"] == mode:
                similarity += 0.08
            if similarity <= 0.08:
                continue
            judgment = None
            if row["payload_json"]:
                try:
                    judgment = json.loads(row["payload_json"]).get("report", {}).get("market_judgment")
                except (TypeError, json.JSONDecodeError):
                    pass
            candidates.append({
                "question_id": row["question_id"], "coin": row["coin"], "mode": row["mode"],
                "question": row["question"], "similarity": round(min(similarity, 1.0), 4),
                "answer": judgment, "snapshot_id": row["snapshot_id"], "job_id": row["job_id"],
                "published_at": row["published_at"],
                "source_tier": "historical_non_evidentiary",
            })
        candidates.sort(key=lambda item: (item["similarity"], item["published_at"] or 0), reverse=True)
        conversation = [dict(row) for row in self._conn().execute("""
          SELECT message_id,role,content,question_id,job_id,snapshot_id,created_at
          FROM analysis_conversation WHERE coin=? AND mode=?
          ORDER BY created_at DESC LIMIT 12
        """, (coin, mode)).fetchall()]
        conversation.reverse()
        return {"query": question, "matches": candidates[:max(1, min(limit, 10))],
                "conversation": conversation, "retrieval": "sqlite_char_bigram_v1"}

    def enqueue_job(self, snapshot_id: str, mode: str, question: str, *, origin: str = "scheduled",
                    locale: str = DEFAULT_NARRATIVE_LOCALE, job_id: str | None = None,
                    formal_metadata: dict[str, str] | None = None) -> str | None:
        """`locale`（N11）：敘事輸出語系，只掛在**行程內的 stage package** 上，
        不進 `analysis_jobs` 資料表（schema 異動歸 CDO，本次不碰）。因此
        daemon 重啟後由 `_restart_from_snapshot()` 重跑的工作會回到預設中文
        ——這是已知且刻意的降級，不是靜默錯誤。"""
        row = self._conn().execute("SELECT coin FROM analysis_snapshots WHERE snapshot_id=?", (snapshot_id,)).fetchone()
        if row is None or mode not in QUESTION_TYPES:
            raise ValueError("unknown snapshot or mode")
        if origin not in {"manual", "scheduled"}:
            raise ValueError("unsupported analysis job origin")
        qtype = QUESTION_TYPES[mode]
        priority = MANUAL_PRIORITY if origin == "manual" else SCHEDULED_PRIORITY
        required_formal_fields = {
            "operation_id", "provider_operation_id",
            "reservation_id", "max_reserved_cost",
        }
        if formal_metadata is not None and set(formal_metadata) != required_formal_fields:
            raise ValueError("formal job metadata is incomplete")
        # Idempotency must be checked before capacity.  Otherwise a full queue
        # prevents refresh_once() from revisiting the same immutable snapshot
        # and filling matrix entries that did not fit during the previous pass.
        existing = self._conn().execute(
            """SELECT job_id,formal_operation_id,formal_provider_operation_id,
                      formal_reservation_id,formal_max_reserved_cost
               FROM analysis_jobs
               WHERE snapshot_id=? AND coin=? AND mode=? AND question=?""",
            (snapshot_id, row["coin"], mode, question),
        ).fetchone()
        if existing is not None:
            if formal_metadata is not None:
                expected = (
                    job_id,
                    formal_metadata["operation_id"],
                    formal_metadata["provider_operation_id"],
                    formal_metadata["reservation_id"],
                    formal_metadata["max_reserved_cost"],
                )
                actual = (
                    existing["job_id"],
                    existing["formal_operation_id"],
                    existing["formal_provider_operation_id"],
                    existing["formal_reservation_id"],
                    existing["formal_max_reserved_cost"],
                )
                if actual != expected:
                    raise MultiAngleAuthorityError(
                        "formal job conflicts with existing analysis content"
                    )
                return existing["job_id"]
            return None
        pending = self._conn().execute(
            "SELECT count(*) FROM analysis_jobs WHERE state IN ('queued','running')",
        ).fetchone()[0]
        if pending >= QUEUE_CAPACITY:
            return None
        job_id, now = job_id or f"flow-{uuid.uuid4().hex[:16]}", time.time()
        collision = self._conn().execute(
            """SELECT snapshot_id,coin,mode,question,formal_operation_id,
                      formal_provider_operation_id,formal_reservation_id,
                      formal_max_reserved_cost
               FROM analysis_jobs WHERE job_id=?""",
            (job_id,),
        ).fetchone()
        if collision is not None:
            raise MultiAngleAuthorityError("analysis job id collision")
        cur = self._conn().execute(
            """INSERT OR IGNORE INTO analysis_jobs(
                 job_id,snapshot_id,coin,mode,question,question_type,state,current_stage,retry_count,error,
                 created_at,updated_at,origin,priority
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (job_id, snapshot_id, row["coin"], mode, question, qtype.value, "queued", STAGES[0], 0, None,
             now, now, origin, priority),
        )
        if not cur.rowcount:
            return None
        if formal_metadata is not None:
            self._conn().execute(
                """UPDATE analysis_jobs SET formal_operation_id=?,
                   formal_provider_operation_id=?,formal_reservation_id=?,
                   formal_max_reserved_cost=? WHERE job_id=?""",
                (
                    formal_metadata["operation_id"],
                    formal_metadata["provider_operation_id"],
                    formal_metadata["reservation_id"],
                    formal_metadata["max_reserved_cost"],
                    job_id,
                ),
            )
        self._checkpoint(job_id, STAGES[0], "queued")
        self._append_lineage(
            "job_enqueued", entity_type="analysis_job", entity_id=job_id,
            snapshot_id=snapshot_id, job_id=job_id,
            parent_type="snapshot", parent_id=snapshot_id,
            metadata={"coin": row["coin"], "mode": mode, "question_type": qtype.value,
                      "origin": origin, "priority": priority, "locale": normalize_locale(locale)},
        )
        self._put_package(STAGES[0], {"job_id": job_id, "priority": priority,
                                      "locale": normalize_locale(locale)})
        self._adopted.add(job_id)
        return job_id

    def create_snapshot(self, coin: str, *, query: str = "市場信任分析") -> str:
        coin = coin.upper()
        if coin not in COIN_POOL:
            raise ValueError(f"unsupported coin: {coin}")
        # ── Agent OS pre-execution gate for ingestion ──
        audit_run_id = f"snapshot-pending-{uuid.uuid4()}"
        _gate_package = {"job": {"job_id": audit_run_id}}
        if not self._agos_assert_tool_allowed(_gate_package, "ingestion-collect"):
            # Tool blocked — cannot collect, return empty snapshot
            raise PermissionError(
                f"Agent OS blocked ingestion-collect for {coin}: "
                f"tool not registered or requires approval"
            )
        invocation_id = self._agos_begin_tool(
            _gate_package, "ingestion-collect", {"coin": coin, "query": query}
        )
        try:
            docs = collect(query, coin=coin, offline=False)
        except Exception as exc:
            self._agos_complete_tool(
                invocation_id, status="failed", error=str(exc)
            )
            raise
        try:
            raw = [doc_to_dict(doc) for doc in docs]
            encoded = json.dumps(
                raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            revision = hashlib.sha256(encoded.encode()).hexdigest()
            snapshot_id = f"snap-{coin.lower()}-{revision[:16]}"
            if invocation_id is not None:
                self._get_agos_runtime().associate_tool_invocation_run(
                    invocation_id, snapshot_id
                )
            cursor = self._conn().execute(
                "INSERT OR IGNORE INTO analysis_snapshots VALUES(?,?,?,?,?,?)",
                (snapshot_id, coin, time.time(), revision, encoded, len(raw)),
            )
            if cursor.rowcount:
                self._append_lineage(
                    "snapshot_created", entity_type="snapshot",
                    entity_id=snapshot_id, snapshot_id=snapshot_id,
                    metadata={
                        "coin": coin,
                        "source_revision": revision,
                        "document_count": len(raw),
                    },
                )
        except Exception as exc:
            self._agos_complete_tool(
                invocation_id, status="failed", error=str(exc)
            )
            raise
        self._agos_complete_tool(
            invocation_id,
            output=raw,
            status="success",
        )
        return snapshot_id

    def enqueue_matrix(self, snapshot_id: str, *, questions: dict[str, str] | None = None) -> list[str]:
        row = self._conn().execute("SELECT coin FROM analysis_snapshots WHERE snapshot_id=?", (snapshot_id,)).fetchone()
        if row is None:
            raise ValueError("unknown snapshot")
        coin, jobs = row["coin"], []
        for mode, (qtype, template) in MODES.items():
            del qtype
            default = (questions or {}).get(mode) or template.format(coin=coin)
            self.register_question(coin, mode, default, enqueue=False)
            active = self._conn().execute(
                "SELECT question FROM analysis_questions "
                "WHERE coin=? AND mode=? AND active=1 AND question NOT LIKE ? "
                "ORDER BY created_at",
                (coin, mode, f"{RELEASE_CANARY_PREFIX}%"),
            ).fetchall()
            for item in active:
                job_id = self.enqueue_job(snapshot_id, mode, item["question"], origin="scheduled")
                if job_id: jobs.append(job_id)
        return jobs

    def _checkpoint(self, job_id: str, stage: str, state: str, *, started: float | None = None,
                    duration: float | None = None, events: int = 0, error: str | None = None,
                    retry: int = 0) -> None:
        now = time.time()
        self._conn().execute("""
          INSERT INTO analysis_stage_runs(job_id,stage,state,queue_entered_at,started_at,finished_at,duration_sec,event_count,retry_count,error)
          VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(job_id,stage) DO UPDATE SET
          state=excluded.state, started_at=COALESCE(excluded.started_at,analysis_stage_runs.started_at),
          finished_at=excluded.finished_at, duration_sec=excluded.duration_sec,
          event_count=excluded.event_count, retry_count=excluded.retry_count, error=excluded.error
        """, (job_id, stage, state, now, started, now if state in {"completed", "failed"} else None, duration, events, retry, error))
        job_state = (
            "failed"
            if state == "failed"
            else "queued"
            if state == "queued"
            else "completed"
            if state == "completed" and stage == STAGES[-1]
            else "running"
        )
        self._conn().execute("UPDATE analysis_jobs SET state=?,current_stage=?,error=?,updated_at=? WHERE job_id=?",
                             (job_state, stage, error, now, job_id))

    def _put_package(self, stage: str, package: dict[str, Any]) -> None:
        priority = int(package.get("priority", self._job(package["job_id"])["priority"]))
        package["priority"] = priority
        self._queues[stage].put((priority, next(self._queue_sequence), package))

    def _formal_accounting_callback(self, job: sqlite3.Row):
        provider_operation_id = (
            job.get("formal_provider_operation_id")
            if isinstance(job, dict)
            else job["formal_provider_operation_id"]
        )
        if provider_operation_id is None:
            return None

        def record(receipt: dict[str, Any]) -> None:
            cost = Decimal(str(receipt["actual_cost_usd"]))
            micros = int((cost * Decimal("1000000")).to_integral_exact())
            conn = self._conn()
            now = time.time()
            try:
                conn.execute("BEGIN IMMEDIATE")
                inserted = conn.execute(
                    """INSERT OR IGNORE INTO formal_analysis_accounting_calls
                       (accounting_token,job_id,actual_cost_micros,created_at)
                       VALUES(?,?,?,?)""",
                    (
                        str(receipt["accounting_token"]),
                        job["job_id"],
                        micros,
                        now,
                    ),
                )
                if inserted.rowcount != 1:
                    conn.commit()
                    return
                conn.execute(
                    """INSERT INTO formal_analysis_accounting_receipts
                   (job_id,provider_operation_id,reservation_id,max_reserved_cost,
                    actual_cost_micros,call_count,state,updated_at)
                   VALUES(?,?,?,?,?,1,'collecting',?)
                   ON CONFLICT(job_id) DO UPDATE SET
                     actual_cost_micros=
                       formal_analysis_accounting_receipts.actual_cost_micros
                       + excluded.actual_cost_micros,
                     call_count=formal_analysis_accounting_receipts.call_count+1,
                     updated_at=excluded.updated_at""",
                (
                    job["job_id"],
                    provider_operation_id,
                    job["formal_reservation_id"],
                    job["formal_max_reserved_cost"],
                    micros,
                    now,
                ),
            )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        return record

    def dispatch_formal_projection(
        self, row: dict[str, object], provider_operation_id: str
    ) -> None:
        """Durably start a claimed formal job; later stages run asynchronously."""
        job_id = str(row["job_id"])
        existing = self._conn().execute(
            "SELECT * FROM analysis_jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        reservation_id = str(row["reservation_id"])
        maximum = str(row["max_reserved_cost"])
        expected = (
            str(row["coin"]), str(row["mode"]), str(row["question"]),
            str(row["operation_id"]), provider_operation_id, reservation_id, maximum,
        )
        fields = (
            "coin", "mode", "question", "formal_operation_id",
            "formal_provider_operation_id", "formal_reservation_id",
            "formal_max_reserved_cost",
        )
        if existing is not None:
            if tuple(existing[field] for field in fields) != expected:
                raise MultiAngleAuthorityError("formal job identity collision")
            return
        # Shared dispatch authority has already been claimed before this method
        # is entered.  Collection therefore happens exactly once at the
        # unknown-result boundary: any exception/crash is marked uncertain by
        # FormalRunWorker and must be reconciled, never blindly resent.
        snapshot_id = self.create_snapshot(
            str(row["coin"]), query=str(row["question"])
        )
        created = self.enqueue_job(
            snapshot_id,
            str(row["mode"]),
            str(row["question"]),
            origin="manual",
            locale=str(row["locale"]),
            job_id=job_id,
            formal_metadata={
                "operation_id": str(row["operation_id"]),
                "provider_operation_id": provider_operation_id,
                "reservation_id": reservation_id,
                "max_reserved_cost": maximum,
            },
        )
        if created != job_id:
            raise MultiAngleAuthorityError("formal job could not be durably enqueued")

    def reconcile_formal_projection(
        self, provider_operation_id: str
    ) -> tuple[str, Decimal | None]:
        job = self._conn().execute(
            """SELECT job_id,state FROM analysis_jobs
               WHERE formal_provider_operation_id=?""",
            (provider_operation_id,),
        ).fetchone()
        if job is None:
            return "unknown", None
        if job["state"] in {"queued", "running"}:
            return "pending", None
        receipt = self._conn().execute(
            """SELECT actual_cost_micros,state
               FROM formal_analysis_accounting_receipts WHERE job_id=?""",
            (job["job_id"],),
        ).fetchone()
        if job["state"] == "completed" and receipt is not None and receipt["state"] == "final":
            return "completed", Decimal(receipt["actual_cost_micros"]) / Decimal("1000000")
        return "unknown", None

    def start(self) -> None:
        self.recover()
        for stage in STAGES:
            for index in range(self.workers_per_stage):
                self._spawn_worker(stage, index)
        self.adopt_due_retries()

    def _spawn_worker(self, stage: str, index: int) -> None:
        thread = threading.Thread(
            target=self._worker, args=(stage,),
            name=f"hermes-{stage}-{index}", daemon=True,
        )
        thread.start()
        self._threads.append(thread)

    def _restart_from_snapshot(self, job_ids: list[str]) -> int:
        restarted = 0
        for job_id in job_ids:
            self._conn().execute("DELETE FROM analysis_retry_queue WHERE job_id=?", (job_id,))
            self._conn().execute("DELETE FROM analysis_stage_runs WHERE job_id=?", (job_id,))
            self._checkpoint(job_id, STAGES[0], "queued")
            self._put_package(STAGES[0], {"job_id": job_id, "locale": self._locale_for_job(job_id)})
            self._adopted.add(job_id)
            restarted += 1
        return restarted

    def reconcile_runtime(self) -> dict[str, int]:
        """Repair dead workers and durable rows whose in-memory package vanished.

        Intermediate Python objects are intentionally not persisted.  A lost
        package therefore restarts from its immutable snapshot rather than
        pretending the recorded stage can resume with missing state.
        """
        repaired = {"workers": 0, "jobs": 0}
        repaired["atomic_projections"] = self._recover_atomic_projections()
        repaired["atomic_terminals"] = self._recover_atomic_terminals()
        repaired["orphaned_jobs"] = self._recover_orphaned_jobs()
        for stage in STAGES:
            prefix = f"hermes-{stage}-"
            live = [thread for thread in self._threads if thread.name.startswith(prefix) and thread.is_alive()]
            stage_was_unstaffed = not live
            if len(live) < self.workers_per_stage:
                # A running row owned by a dead stage worker has no recoverable
                # in-memory package. Only reset it when no worker for that stage
                # survived, avoiding duplicate work with multi-worker stages.
                if not live:
                    lost = self._conn().execute(
                        "SELECT job_id FROM analysis_stage_runs WHERE stage=? AND state='running'",
                        (stage,),
                    ).fetchall()
                    repaired["jobs"] += self._restart_from_snapshot([row["job_id"] for row in lost])
                for index in range(len(live), self.workers_per_stage):
                    self._spawn_worker(stage, index)
                    repaired["workers"] += 1

            # A durable queued row with an empty process queue is orphaned.  For
            # non-first stages its package cannot be reconstructed in place.
            if stage_was_unstaffed and stage != STAGES[0] and self._queues[stage].empty():
                running = self._conn().execute(
                    "SELECT count(*) FROM analysis_stage_runs WHERE stage=? AND state='running'",
                    (stage,),
                ).fetchone()[0]
                if not running:
                    orphaned = self._conn().execute(
                        "SELECT job_id FROM analysis_stage_runs WHERE stage=? AND state='queued'",
                        (stage,),
                    ).fetchall()
                    repaired["jobs"] += self._restart_from_snapshot([row["job_id"] for row in orphaned])
        repaired["jobs"] += repaired["orphaned_jobs"]
        if repaired["workers"] or repaired["jobs"]:
            logging.warning("Hermes runtime reconciled: %s", repaired)
        repaired["syntheses"] = self._recover_multi_angle_syntheses()
        return repaired

    def _queued_job_ids(self) -> set[str]:
        queued: set[str] = set()
        for q in self._queues.values():
            with q.mutex:
                for _priority, _seq, pkg in list(q.queue):
                    if isinstance(pkg, dict) and pkg.get("job_id"):
                        queued.add(str(pkg["job_id"]))
        return queued

    def _recover_orphaned_jobs(self) -> int:
        """Re-drive durable non-terminal jobs whose in-memory adoption vanished.

        When a stage failure handler itself fails (e.g. retry-queue insert hits a
        transient DB error), the worker discards ``_adopted`` without a live queue
        entry. Restarting from the immutable snapshot avoids resuming a partial
        package and preserves existing #885 atomic claim/slot idempotency. Jobs
        owned by ``_adopted``, sitting in a stage queue, awaiting a future retry,
        or already dead-lettered are never touched.
        """
        rows = self._conn().execute(
            """SELECT job_id FROM analysis_jobs
               WHERE state IN ('queued','running')
                 AND job_id NOT IN (SELECT job_id FROM analysis_dead_letters)
                 AND job_id NOT IN (
                     SELECT job_id FROM analysis_retry_queue WHERE next_retry_at > ?
                 )
               ORDER BY priority ASC, created_at ASC""",
            (time.time(),),
        ).fetchall()
        if not rows:
            return 0
        queued_ids = self._queued_job_ids()
        orphaned = [
            str(row["job_id"])
            for row in rows
            if str(row["job_id"]) not in self._adopted
            and str(row["job_id"]) not in queued_ids
        ]
        if not orphaned:
            return 0
        return self._restart_from_snapshot(orphaned)

    def _recover_atomic_terminals(self) -> int:
        """Replay only locally durable completed results into batch authority."""
        rows = self._conn().execute(
            """SELECT o.job_id,o.batch_id,o.mode,o.owner_token,
                      j.snapshot_id,j.coin
               FROM analysis_atomic_owners o
               JOIN analysis_jobs j USING(job_id)
               JOIN analysis_results r USING(job_id)
               WHERE j.state='completed'"""
        ).fetchall()
        recovered = 0
        if not rows:
            authority = None
        else:
            try:
                authority = self._atomic_store()
            except MultiAngleAuthorityError:
                logging.getLogger(__name__).warning(
                    "atomic_terminal_recovery_skipped authority_unavailable "
                    "completed_rows=%s",
                    len(rows),
                    exc_info=True,
                )
                rows = []
        for row in rows:
            try:
                assert authority is not None
                authority.record_job_terminal(
                    batch_id=row["batch_id"], mode=row["mode"],
                    job_id=row["job_id"], owner_token=row["owner_token"],
                    state="completed",
                )
                settlement = authority.settle_batch(batch_id=row["batch_id"])
                if not settlement.settled:
                    continue
                synthesis_owner = f"synthesis-{uuid.uuid4().hex[:24]}"
                synthesis_completed = False
                if authority.claim_synthesis(
                    batch_id=row["batch_id"], owner_token=synthesis_owner,
                    stale_before=int(
                        time.time() - STALE_RUNNING_JOB_THRESHOLD_SECONDS
                    ),
                ):
                    self._maybe_trigger_synthesis(row["snapshot_id"], row["coin"])
                    synthesis_completed = authority.complete_synthesis(
                        batch_id=row["batch_id"], owner_token=synthesis_owner
                    )
                if synthesis_completed:
                    self._conn().execute(
                        "DELETE FROM analysis_atomic_owners WHERE batch_id=?",
                        (row["batch_id"],),
                    )
                recovered += 1
            except Exception:
                logging.getLogger(__name__).warning(
                    "atomic_terminal_recovery_failed batch_id=%s job_id=%s",
                    row["batch_id"], row["job_id"], exc_info=True,
                )
        failures = self._conn().execute(
            """SELECT d.job_id,d.error FROM analysis_dead_letters d
               JOIN analysis_jobs j USING(job_id)
               LEFT JOIN analysis_atomic_terminal_failures f USING(job_id)
               WHERE j.state='failed' AND j.atomic_batch_id IS NOT NULL
                 AND f.job_id IS NULL"""
        ).fetchall()
        for failure in failures:
            terminal = (
                "timeout" if "stale running job reaped" in failure["error"]
                else "failed"
            )
            try:
                if self._finalize_atomic_failure(failure["job_id"], terminal):
                    recovered += 1
            except Exception:
                logging.getLogger(__name__).warning(
                    "atomic_failure_recovery_failed job_id=%s",
                    failure["job_id"], exc_info=True,
                )
        terminal_batches = self._conn().execute(
            """SELECT DISTINCT o.batch_id
               FROM analysis_atomic_terminal_failures f
               JOIN analysis_atomic_owners o USING(job_id)"""
        ).fetchall()
        for terminal_batch in terminal_batches:
            try:
                settlement_authority = authority or self._atomic_store()
                settlement_authority.settle_batch(
                    batch_id=terminal_batch["batch_id"]
                )
            except Exception:
                logging.getLogger(__name__).warning(
                    "atomic_failure_settlement_recovery_failed batch_id=%s",
                    terminal_batch["batch_id"], exc_info=True,
                )
        return recovered

    def _finalize_atomic_failure(self, job_id: str, state: str) -> bool:
        """Finalize only a durable dead-letter with provable call accounting."""
        if state not in {"failed", "timeout"}:
            raise ValueError("invalid atomic failure state")
        row = self._conn().execute(
            """SELECT j.atomic_batch_id AS batch_id,j.atomic_mode AS mode,
                      o.owner_token
               FROM analysis_jobs j
               JOIN analysis_dead_letters d USING(job_id)
               LEFT JOIN analysis_atomic_owners o USING(job_id)
               WHERE j.job_id=? AND j.state='failed'
                 AND j.atomic_batch_id IS NOT NULL
                 AND j.atomic_mode IS NOT NULL""",
            (job_id,),
        ).fetchone()
        if row is None:
            return False
        authority = self._atomic_store()
        owner_token = row["owner_token"] or _atomic_owner_token(
            row["batch_id"], row["mode"], job_id
        )
        config_version = os.getenv(
            "TRUSTFORGE_ATOMIC_BATCH_CONFIG_VERSION", ""
        ).strip() or "local-v1"
        expected_batch_cost = (
            Decimal(str(budget_guard.multi_angle_angle_max_cost_usd()))
            * len(MODES)
        ).quantize(Decimal("0.000001"), rounding=ROUND_CEILING)
        if row["owner_token"] is None:
            try:
                authority.claim_allocation(
                    batch_id=row["batch_id"], mode=row["mode"], job_id=job_id,
                    owner_token=owner_token, config_version=config_version,
                    expected_amount_usd=expected_batch_cost / len(MODES),
                )
            except Exception:
                # A different authority owner, malformed allocation, or
                # unavailable authority is never permission to steal or release.
                return False
            self._conn().execute(
                """INSERT INTO analysis_atomic_owners
                   (job_id,batch_id,mode,owner_token,claimed_at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(job_id) DO UPDATE SET
                     batch_id=excluded.batch_id,mode=excluded.mode,
                     owner_token=excluded.owner_token
                   WHERE analysis_atomic_owners.owner_token=excluded.owner_token""",
                (job_id, row["batch_id"], row["mode"], owner_token, time.time()),
            )
        projected = self._conn().execute(
            """SELECT batch_id,mode,owner_token FROM analysis_atomic_owners
               WHERE job_id=?""",
            (job_id,),
        ).fetchone()
        if projected is None or tuple(projected) != (
            row["batch_id"], row["mode"], owner_token
        ):
            return False
        statuses = authority.call_accounting_state(
            batch_id=row["batch_id"], mode=row["mode"], job_id=job_id,
            owner_token=owner_token,
        )
        if "uncertain" in statuses.values():
            return False
        for slot, status in statuses.items():
            if status != "available":
                continue
            authority.cancel_call_slot(
                batch_id=row["batch_id"], mode=row["mode"], job_id=job_id,
                owner_token=owner_token, slot=slot,
            )
        authority.record_job_terminal(
            batch_id=row["batch_id"], mode=row["mode"], job_id=job_id,
            owner_token=owner_token, state=state,
        )
        self._conn().execute(
            """INSERT INTO analysis_atomic_terminal_failures
               VALUES(?,?,?)
               ON CONFLICT (job_id) DO UPDATE SET
                 terminal_state=EXCLUDED.terminal_state, finalized_at=EXCLUDED.finalized_at""",
            (job_id, state, time.time()),
        )
        authority.settle_batch(batch_id=row["batch_id"])
        return True

    def _recover_atomic_projections(self) -> int:
        """Recover admitted authority manifests without a client retry.

        This repairs only the local worker projection. Reservation settlement
        remains exclusively #885.
        """
        from .multi_angle_batch_store import AtomicBatchRequest

        rows = self._conn().execute(
            """SELECT batch_id,request_json,snapshot_json,locale,state,result_json
               FROM analysis_atomic_projection_queue ORDER BY updated_at"""
        ).fetchall()
        recovered = 0
        for row in rows:
            try:
                raw_request = json.loads(row["request_json"])
                raw_request["batch_cost_usd"] = Decimal(
                    raw_request["batch_cost_usd"]
                )
                request = AtomicBatchRequest(**raw_request)
                if row["state"] == "pending_authority":
                    result = self._atomic_store().find_replay(request)
                    if result is None:
                        continue
                    result_payload = {
                        "batch_id": result.batch_id,
                        "snapshot_id": result.snapshot_id,
                        "job_ids": list(result.job_ids),
                    }
                    self._conn().execute(
                        """UPDATE analysis_atomic_projection_queue
                           SET state='admitted',result_json=?,updated_at=?
                           WHERE batch_id=?""",
                        (
                            json.dumps(result_payload, sort_keys=True),
                            time.time(),
                            row["batch_id"],
                        ),
                    )
                else:
                    result_payload = json.loads(row["result_json"])
                snapshot = json.loads(row["snapshot_json"])
                existing_snapshot = self._conn().execute(
                    """SELECT coin,source_revision,docs_json,document_count
                       FROM analysis_snapshots WHERE snapshot_id=?""",
                    (snapshot["snapshot_id"],),
                ).fetchone()
                expected_snapshot = (
                    snapshot["coin"], snapshot["source_revision"],
                    snapshot["docs_json"], snapshot["document_count"],
                )
                if (
                    existing_snapshot is not None
                    and tuple(existing_snapshot) != expected_snapshot
                ):
                    raise MultiAngleAuthorityError(
                        "immutable recovery snapshot conflicts with local storage"
                    )
                self._conn().execute(
                    """INSERT OR IGNORE INTO analysis_snapshots
                       VALUES(?,?,?,?,?,?)""",
                    (
                        snapshot["snapshot_id"], snapshot["coin"],
                        snapshot["created_at"], snapshot["source_revision"],
                        snapshot["docs_json"], snapshot["document_count"],
                    ),
                )
                self._materialize_atomic_batch(
                    coin=request.coin,
                    locale=row["locale"],
                    snapshot_id=result_payload["snapshot_id"],
                    batch_id=result_payload["batch_id"],
                    authority_job_ids=tuple(result_payload["job_ids"]),
                )
                self._conn().execute(
                    "DELETE FROM analysis_atomic_projection_queue WHERE batch_id=?",
                    (row["batch_id"],),
                )
                recovered += 1
            except Exception as exc:
                logging.getLogger(__name__).error(
                    "multi_angle_projection_recovery_failed error_type=%s",
                    type(exc).__name__,
                )
        return recovered

    def _recover_multi_angle_syntheses(self) -> int:
        """重啟/巡檢時補做五角度已完成但 crash 遺失的 synthesis。"""
        cutoff = time.time() - STALE_RUNNING_JOB_THRESHOLD_SECONDS
        rows = self._conn().execute(
            """SELECT r.snapshot_id,r.coin
               FROM analysis_multi_angle_runs r
               WHERE NOT EXISTS(
                 SELECT 1 FROM analysis_results x
                 WHERE x.snapshot_id=r.snapshot_id AND x.coin=r.coin AND x.mode='multi_angle'
               )
               AND (SELECT count(DISTINCT x.mode) FROM analysis_results x
                    WHERE x.snapshot_id=r.snapshot_id AND x.coin=r.coin
                    AND x.mode IN ('risk','sentiment','fundamentals','news','catalyst'))=5
               AND NOT EXISTS(
                 SELECT 1 FROM analysis_synthesis_claims c
                 WHERE c.snapshot_id=r.snapshot_id AND c.coin=r.coin AND c.claimed_at>=?
               )""",
            (cutoff,),
        ).fetchall()
        recovered = 0
        for row in rows:
            self._conn().execute(
                "DELETE FROM analysis_synthesis_claims "
                "WHERE snapshot_id=? AND coin=? AND claimed_at<?",
                (row["snapshot_id"], row["coin"], cutoff),
            )
            if self._maybe_trigger_synthesis(row["snapshot_id"], row["coin"]):
                recovered += 1
        return recovered

    def recover(self) -> None:
        # Runtime payloads are deliberately not pickled. Restart from immutable snapshot.
        rows = self._conn().execute("""
          SELECT job_id FROM analysis_jobs WHERE state IN ('queued','running','failed')
          AND job_id NOT IN (SELECT job_id FROM analysis_retry_queue)
          AND job_id NOT IN (SELECT job_id FROM analysis_dead_letters)
          ORDER BY priority ASC, created_at ASC
        """).fetchall()
        for row in rows:
            if row["job_id"] in self._adopted:
                continue
            self._conn().execute("DELETE FROM analysis_stage_runs WHERE job_id=?", (row["job_id"],))
            self._checkpoint(row["job_id"], STAGES[0], "queued")
            self._put_package(STAGES[0], {"job_id": row["job_id"], "locale": self._locale_for_job(row["job_id"])})
            self._adopted.add(row["job_id"])
        self._recover_multi_angle_syntheses()

    def reap_stale_running(self, threshold_seconds: float | None = None) -> int:
        """Recover `state='running'` jobs whose checkpoint stopped advancing.

        `reconcile_runtime()` only detects a *dead* worker thread; it cannot
        see a worker that is still alive but hung (e.g. a blocked network
        call), nor a job left behind by a daemon process that crashed and was
        never restarted. This scans for running jobs whose `updated_at` is
        older than the threshold and routes them through the same
        retry-queue / dead-letter decision `_worker`'s exception handler
        already uses (three attempts, then dead-letter) — the actual
        re-enqueue happens later via the existing `adopt_due_retries()` /
        `_release_retry()` path, not a new mechanism here.
        """
        threshold = STALE_RUNNING_JOB_THRESHOLD_SECONDS if threshold_seconds is None else threshold_seconds
        cutoff = time.time() - threshold
        rows = self._conn().execute("""
          SELECT job_id, current_stage, retry_count FROM analysis_jobs
          WHERE state='running' AND updated_at < ?
          AND job_id NOT IN (SELECT job_id FROM analysis_retry_queue)
          AND job_id NOT IN (SELECT job_id FROM analysis_dead_letters)
        """, (cutoff,)).fetchall()
        reaped = 0
        for row in rows:
            job_id, stage, retry = row["job_id"], row["current_stage"], row["retry_count"] + 1
            error = f"stale running job reaped after {threshold:.0f}s without progress"
            self._conn().execute(
                "INSERT INTO analysis_stage_attempts VALUES(?,?,?,?,?,?,?,?,?,?)",
                (f"attempt-{uuid.uuid4().hex[:16]}", job_id, stage, retry, "failed",
                 time.time(), time.time(), 0.0, 1, error),
            )
            if retry < 3:
                self._conn().execute("UPDATE analysis_jobs SET retry_count=? WHERE job_id=?", (retry, job_id))
                self._conn().execute(
                    "INSERT INTO analysis_retry_queue VALUES(?,?,?,?,?) ON CONFLICT (job_id, stage) DO UPDATE SET next_retry_at=EXCLUDED.next_retry_at, attempt=EXCLUDED.attempt, error=EXCLUDED.error",
                    (job_id, stage, time.time(), retry, error),
                )
                self._checkpoint(job_id, stage, "queued", error=error, retry=retry)
            else:
                job = self._job(job_id)
                self._conn().execute(
                    "INSERT INTO analysis_dead_letters VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT (job_id) DO UPDATE SET stage=EXCLUDED.stage, coin=EXCLUDED.coin, mode=EXCLUDED.mode, question=EXCLUDED.question, snapshot_id=EXCLUDED.snapshot_id, attempts=EXCLUDED.attempts, error=EXCLUDED.error, failed_at=EXCLUDED.failed_at",
                    (job_id, stage, job["coin"], job["mode"], job["question"], job["snapshot_id"],
                     retry, error, time.time()),
                )
                self._checkpoint(job_id, stage, "failed", error=error, retry=retry)
                self._adopted.discard(job_id)
                try:
                    self._finalize_atomic_failure(job_id, "timeout")
                except Exception:
                    logging.getLogger(__name__).warning(
                        "atomic timeout finalization deferred job_id=%s",
                        job_id, exc_info=True,
                    )
            reaped += 1
        if reaped:
            logging.warning("Hermes reaped %d stale running job(s) after %.0fs idle", reaped, threshold)
        return reaped

    def adopt_pending(self) -> int:
        """Adopt jobs inserted by the web process without restarting the daemon."""
        rows = self._conn().execute("""
          SELECT s.job_id FROM analysis_stage_runs s
          JOIN analysis_jobs j USING(job_id)
          WHERE s.stage=? AND s.state='queued' AND j.current_stage=?
          AND s.job_id NOT IN (SELECT job_id FROM analysis_retry_queue)
          ORDER BY j.priority ASC, s.queue_entered_at ASC
        """, (STAGES[0], STAGES[0])).fetchall()
        adopted = 0
        for row in rows:
            job_id = row["job_id"]
            if job_id in self._adopted: continue
            self._adopted.add(job_id)
            self._put_package(STAGES[0], {"job_id": job_id, "locale": self._locale_for_job(job_id)})
            adopted += 1
        return adopted

    def _release_retry(self, job_id: str, stage: str) -> bool:
        cursor = self._conn().execute(
            "DELETE FROM analysis_retry_queue WHERE job_id=? AND stage=? AND next_retry_at<=?",
            (job_id, stage, time.time()),
        )
        if not cursor.rowcount: return False
        self._put_package(STAGES[0], {"job_id": job_id, "locale": self._locale_for_job(job_id)})
        self._adopted.add(job_id)
        return True

    def adopt_due_retries(self) -> int:
        rows = self._conn().execute(
            "SELECT job_id,stage FROM analysis_retry_queue WHERE next_retry_at<=? ORDER BY next_retry_at", (time.time(),),
        ).fetchall()
        return sum(1 for row in rows if self._release_retry(row["job_id"], row["stage"]))

    def _worker(self, stage: str) -> None:
        while not self._stop.is_set():
            try: package = self._queues[stage].get(timeout=.2)
            except queue.Empty: continue
            # Reset per-job locals on every iteration so a failure before _job()
            # can never read an unbound variable or the previous job's row.
            job_id: str | None = None
            job = None
            started = time.time()
            try:
                _, _, package = package
                job_id = package["job_id"]
                self._checkpoint(job_id, stage, "running", started=started)
                job = self._job(job_id)
                if job is None:
                    raise KeyError(job_id)
                self._append_lineage(
                    "stage_started", entity_type="stage_run", entity_id=f"{job_id}:{stage}",
                    snapshot_id=job["snapshot_id"], job_id=job_id, stage=stage,
                    parent_type="analysis_job", parent_id=job_id,
                    metadata={"mode": job["mode"], "question": job["question"]},
                )
                package = getattr(self, f"_stage_{stage}")(package)
                events = len(package.get("log").events) if package.get("log") else 0
                duration = time.time() - started
                self._checkpoint(job_id, stage, "completed", started=started, duration=duration, events=events)
                self._append_lineage(
                    "stage_completed", entity_type="stage_run", entity_id=f"{job_id}:{stage}",
                    snapshot_id=job["snapshot_id"], job_id=job_id, stage=stage,
                    parent_type="analysis_job", parent_id=job_id,
                    metadata={"duration_sec": duration, "event_count": events},
                )
                pos = STAGES.index(stage)
                if pos + 1 < len(STAGES):
                    next_stage = STAGES[pos + 1]; self._checkpoint(job_id, next_stage, "queued")
                    self._put_package(next_stage, package)
                else:
                    self._conn().execute(
                        "UPDATE analysis_jobs SET state='completed',error=NULL,updated_at=? WHERE job_id=?",
                        (time.time(), job_id),
                    )
                    self._adopted.discard(job_id)
                    # Issue #570: three-track learning SUCCESS hook.
                    # Structurally fail-soft — runs strictly after durable
                    # state has landed; the helper never raises into us.
                    _emit_three_track_learning_on_success(self, job_id)
            except Exception as exc:
                self._reset_thread_connection(exc)
                if job_id is None or not isinstance(package, dict):
                    logging.getLogger(__name__).warning(
                        "analysis_flow worker rejected malformed package stage=%s error_type=%s",
                        stage, type(exc).__name__,
                    )
                else:
                    try:
                        retry = int(package.get("retries", {}).get(stage, 0)) + 1
                        package.setdefault("retries", {})[stage] = retry
                        retryable = not isinstance(exc, (ValueError, TypeError, KeyError))
                        duration = time.time() - started
                        snapshot_id = self._safe_snapshot_id_for_job(job_id, job)
                        if snapshot_id is not None:
                            try:
                                self._append_lineage(
                                    "stage_failed", entity_type="stage_attempt",
                                    entity_id=f"{job_id}:{stage}:{retry}", snapshot_id=snapshot_id,
                                    job_id=job_id, stage=stage, parent_type="analysis_job", parent_id=job_id,
                                    metadata={"duration_sec": duration, "retry": retry,
                                              "retryable": retryable, "error_type": type(exc).__name__},
                                )
                            except Exception as lineage_exc:
                                logging.getLogger(__name__).warning(
                                    "analysis_flow stage_failed lineage deferred stage=%s error_type=%s",
                                    stage, type(lineage_exc).__name__,
                                )
                        self._conn().execute(
                            "INSERT INTO analysis_stage_attempts VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (f"attempt-{uuid.uuid4().hex[:16]}", job_id, stage, retry, "failed", started,
                             time.time(), duration, 1 if retryable else 0, str(exc)[:1000]),
                        )
                        if retryable and retry < 3:
                            self._checkpoint(job_id, stage, "queued", started=started, duration=time.time()-started,
                                             error=str(exc)[:1000], retry=retry)
                            self._conn().execute("UPDATE analysis_jobs SET retry_count=retry_count+1 WHERE job_id=?", (job_id,))
                            delay = min(30.0, float(2 ** (retry - 1)))
                            next_retry_at = time.time() + delay
                            self._conn().execute(
                                "INSERT INTO analysis_retry_queue VALUES(?,?,?,?,?) ON CONFLICT (job_id, stage) DO UPDATE SET next_retry_at=EXCLUDED.next_retry_at, attempt=EXCLUDED.attempt, error=EXCLUDED.error",
                                (job_id, stage, next_retry_at, retry, str(exc)[:1000]),
                            )
                            # In-process retries retain intermediate objects. After a daemon
                            # restart adopt_due_retries safely reconstructs from stage 1.
                            retry_package = {
                                **package,
                                "retries": dict(package.get("retries", {})),
                            }

                            def release_in_process(
                                retry_job_id: str = job_id,
                                retry_stage: str = stage,
                                retry_payload: dict = retry_package,
                            ) -> None:
                                try:
                                    cursor = self._conn().execute(
                                        "DELETE FROM analysis_retry_queue WHERE job_id=? AND stage=? AND next_retry_at<=?",
                                        (retry_job_id, retry_stage, time.time()),
                                    )
                                    if cursor.rowcount:
                                        self._put_package(retry_stage, retry_payload)
                                except Exception as timer_exc:
                                    self._reset_thread_connection(timer_exc)
                            timer = threading.Timer(delay, release_in_process)
                            timer.daemon = True; timer.start()
                            self._timers.append(timer)
                        else:
                            self._checkpoint(job_id, stage, "failed", started=started, duration=time.time()-started,
                                             error=str(exc)[:1000], retry=retry)
                            terminal_job = self._job(job_id)
                            if terminal_job is None:
                                raise KeyError(job_id)
                            self._conn().execute(
                                "INSERT INTO analysis_dead_letters VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT (job_id) DO UPDATE SET stage=EXCLUDED.stage, coin=EXCLUDED.coin, mode=EXCLUDED.mode, question=EXCLUDED.question, snapshot_id=EXCLUDED.snapshot_id, attempts=EXCLUDED.attempts, error=EXCLUDED.error, failed_at=EXCLUDED.failed_at",
                                (job_id, stage, terminal_job["coin"], terminal_job["mode"], terminal_job["question"], terminal_job["snapshot_id"],
                                 retry, str(exc)[:1000], time.time()),
                            )
                            self._adopted.discard(job_id)
                            try:
                                terminal = "timeout" if isinstance(exc, TimeoutError) else "failed"
                                self._finalize_atomic_failure(job_id, terminal)
                            except Exception:
                                logging.getLogger(__name__).warning(
                                    "atomic failure finalization deferred job_id=%s",
                                    job_id, exc_info=True,
                                )
                            # Issue #570: three-track learning FAILURE hook.
                            # Structurally Fail-soft — runs strictly after the
                            # dead-letter row has landed; the helper never raises
                            # into us.
                            _emit_three_track_learning_on_failure(self, job_id, exc)
                    except Exception as handler_exc:
                        # Release in-memory adoption so adopt_pending()/_recover_orphaned_jobs()
                        # can re-drive the durable row, and drop a broken cached connection.
                        self._adopted.discard(job_id)
                        self._reset_thread_connection(handler_exc)
                        logging.getLogger(__name__).warning(
                            "analysis_flow worker failure handling deferred stage=%s error_type=%s",
                            stage, type(handler_exc).__name__,
                        )
            finally:
                self._queues[stage].task_done()

    def _job(self, job_id: str) -> sqlite3.Row:
        return self._conn().execute("SELECT * FROM analysis_jobs WHERE job_id=?", (job_id,)).fetchone()

    def _reset_thread_connection(self, exc: BaseException) -> None:
        """Drop this thread's cached DB connection after a connection-level error."""
        if not _is_connection_level_error(exc):
            return
        conn = getattr(self._local, "conn", None)
        if conn is None:
            return
        self._local.conn = None
        if hasattr(conn, "_in_txn"):
            conn._in_txn = False
        try:
            conn.close()
        except Exception:
            pass
        with self._connections_lock:
            if conn in self._connections:
                self._connections.remove(conn)

    def _safe_snapshot_id_for_job(self, job_id: str, job: Any = None) -> str | None:
        """Return ``job_id``'s own snapshot_id, never a previous job's row.

        Returns ``None`` when the job row is unavailable so callers never write
        a mismatched snapshot_id into append-only lineage.
        """
        if job is not None:
            try:
                if job["job_id"] == job_id and job["snapshot_id"]:
                    return str(job["snapshot_id"])
            except (KeyError, IndexError, TypeError):
                pass
        try:
            row = self._job(job_id)
            if row is not None and row["snapshot_id"]:
                return str(row["snapshot_id"])
        except Exception:
            pass
        return None

    def _locale_for_job(self, job_id: str) -> str:
        """N11: `locale` was originally only ever carried on the in-process
        stage `package` dict, which is invisible across process boundaries —
        `run_analysis_flow.py --daemon` is a *separate OS process* from the
        web process that calls `submit_manual`/`enqueue_job`, so any package
        reconstructed purely from `job_id` (recover()/adopt_pending()/
        _release_retry(), all triggered by DB polling, not shared memory)
        silently fell back to DEFAULT_NARRATIVE_LOCALE. This is the actual
        production root cause, not just the manual-dedup window.

        Fix without an `analysis_jobs.locale` column (schema change is CDO
        scope): `analysis_lineage_events.metadata_json` is an existing
        free-form JSON column already written per job (`job_enqueued`,
        `job_relocalized`); we record locale there and read it back here.
        """
        row = self._conn().execute(
            """SELECT metadata_json FROM analysis_lineage_events
               WHERE job_id=? AND event_type IN ('job_enqueued','job_relocalized')
               ORDER BY created_at DESC LIMIT 1""",
            (job_id,),
        ).fetchone()
        if row is None:
            return DEFAULT_NARRATIVE_LOCALE
        try:
            locale = json.loads(row["metadata_json"]).get("locale")
        except (TypeError, json.JSONDecodeError):
            return DEFAULT_NARRATIVE_LOCALE
        return normalize_locale(locale) if locale else DEFAULT_NARRATIVE_LOCALE

    def _stage_source_ingestion(self, package: dict) -> dict:
        job = self._job(package["job_id"])
        snap = self._conn().execute("SELECT * FROM analysis_snapshots WHERE snapshot_id=?", (job["snapshot_id"],)).fetchone()
        package.update(job=job, docs=[doc_from_dict(x) for x in json.loads(snap["docs_json"])], log=ExecutionLog(run_id=job["job_id"]))
        ingestion_lineage_id = self._agos_begin_tool(
            package,
            "ingestion-collect",
            {"snapshot_id": job["snapshot_id"], "lineage_only": True},
        )
        self._agos_complete_tool(
            ingestion_lineage_id,
            output={
                "snapshot_id": job["snapshot_id"],
                "document_count": snap["document_count"],
                "revision": snap["source_revision"],
            },
            status="success",
        )
        package["log"].record("ingestion.collect", params={"coin": job["coin"], "snapshot_id": job["snapshot_id"]}, summary=f"locked {snap['document_count']} documents")
        package["retrieval_context"] = self.question_context(job["coin"], job["mode"], job["question"], limit=5)["matches"]
        package["log"].record(
            "retrieval.question_memory",
            params={"engine": "sqlite_char_bigram_v1", "snapshot_id": job["snapshot_id"]},
            summary=f"retrieved {len(package['retrieval_context'])} historical question contexts; non-evidentiary",
        )
        # ── Agent OS hook: build context manifest at run start ──
        self._agos_build_context(package)
        return package

    def _stage_claim_extraction(self, package: dict) -> dict:
        log = package["log"]
        job = package["job"]
        # ── Agent OS pre-execution gate: check Bedrock authorization ──
        if not self._agos_assert_tool_allowed(
            package, "bedrock-claim-extraction"
        ):
            log.record(
                "agos.tool_blocked",
                params={"tool_id": "bedrock-claim-extraction"},
                summary="Bedrock blocked by Agent OS tool gate; forcing offline",
            )
            client = _resolve_analysis_client(offline=True)
            package["client"] = client
            package["claims"] = client.extract_claims_with_llm(
                package["docs"], log=log, mode=job["mode"], question=job["question"]
            )
            receipt = _claim_extraction_context_receipt(
                mode=job["mode"], question=job["question"], model_invoked=False,
            )
            package["claim_extraction_context"] = receipt
            log.record(
                "bedrock.claim_extraction_context", params=receipt,
                summary="Claim Extraction used offline fallback; model was not invoked",
            )
            return package

        batch_id = job.get("atomic_batch_id") if isinstance(job, dict) else job["atomic_batch_id"]
        batch_allocation = bool(batch_id)
        package["batch_allocation"] = batch_allocation
        uses_llm = _claim_extraction_uses_llm()
        if not uses_llm and not batch_allocation:
            # Non-atomic pure-regex claim extraction (e.g. AgentCore bridge):
            # zero LLM calls, so skip live reservation entirely (#1447 F2).
            # Atomic batches must fall through to claim their allocation and
            # persist a $0 ``cancelled_offline`` receipt (#1447 N1).
            client = _resolve_analysis_client(offline=True)
            package["client"] = client
            package["claims"] = client.extract_claims_with_llm(
                package["docs"], log=log, mode=job["mode"], question=job["question"]
            )
            receipt = _claim_extraction_context_receipt(
                mode=job["mode"], question=job["question"], model_invoked=False,
            )
            package["claim_extraction_context"] = receipt
            log.record(
                "bedrock.claim_extraction_context", params=receipt,
                summary="Claim Extraction used deterministic regex; model was not invoked",
            )
            log.record(
                "bedrock.complete",
                params={"step": 1, "task": "claim_extraction", "llm_active": False},
                summary=f"{len(package['claims'])} claims",
            )
            return package

        if batch_allocation:
            owner_token = package.setdefault(
                "allocation_owner_token",
                _atomic_owner_token(batch_id, job["atomic_mode"], job["job_id"]),
            )
            config_version = os.getenv(
                "TRUSTFORGE_ATOMIC_BATCH_CONFIG_VERSION", ""
            ).strip() or "local-v1"
            expected_batch_cost = (
                Decimal(str(budget_guard.multi_angle_angle_max_cost_usd()))
                * len(MODES)
            ).quantize(Decimal("0.000001"), rounding=ROUND_CEILING)
            try:
                self._atomic_store().claim_allocation(
                    batch_id=batch_id,
                    mode=job["atomic_mode"],
                    job_id=job["job_id"],
                    owner_token=owner_token,
                    config_version=config_version,
                    expected_amount_usd=expected_batch_cost / len(MODES),
                )
                self._conn().execute(
                    """INSERT INTO analysis_atomic_owners
                       (job_id,batch_id,mode,owner_token,claimed_at)
                       VALUES(?,?,?,?,?)
                       ON CONFLICT(job_id) DO UPDATE SET
                         batch_id=excluded.batch_id,mode=excluded.mode,
                         owner_token=excluded.owner_token
                       WHERE analysis_atomic_owners.owner_token=excluded.owner_token""",
                    (
                        job["job_id"], batch_id, job["atomic_mode"],
                        owner_token, time.time(),
                    ),
                )
                self._atomic_store().consume_call_slot(
                    batch_id=batch_id,
                    mode=job["atomic_mode"],
                    job_id=job["job_id"],
                    owner_token=owner_token,
                    config_version=config_version,
                    expected_amount_usd=expected_batch_cost / len(MODES),
                    slot="claim_extraction",
                )
            except Exception as exc:
                raise MultiAngleAuthorityError(
                    "atomic worker allocation/call slot cannot be consumed"
                ) from exc
        package["batch_allocation"] = batch_allocation
        def record_claim_cost(receipt: dict[str, Any]) -> None:
            if not batch_allocation:
                return
            self._atomic_store().record_call_cost(
                batch_id=batch_id, mode=job["atomic_mode"], job_id=job["job_id"],
                owner_token=package["allocation_owner_token"],
                slot="claim_extraction", **{
                    key: receipt[key] for key in (
                        "accounting_token", "ledger_receipt", "actual_cost_usd",
                        "tokens_in", "tokens_out",
                    )
                },
            )

        if batch_allocation:
            log._atomic_accounting_callback = record_claim_cost
        invocation_id = None
        regex_offline_kwargs = {"force_offline": True} if not uses_llm else {}
        try:
            with _bedrock_live_attempt(
                log, batch_allocation=batch_allocation,
                formal_pre_reserved=(
                    job.get("formal_provider_operation_id")
                    if isinstance(job, dict)
                    else job["formal_provider_operation_id"]
                ) is not None,
                on_accounted=self._formal_accounting_callback(job),
                **regex_offline_kwargs,
            ) as live:
                client = _resolve_analysis_client(offline=not live)
                package["client"] = client
                if live:
                    invocation_id = self._agos_begin_tool(
                        package,
                        "bedrock-claim-extraction",
                        {"step": 1, "doc_count": len(package["docs"])},
                    )
                prompt_docs = (
                    _bounded_multi_angle_documents(package["docs"])
                    if batch_allocation else package["docs"]
                )
                if batch_allocation:
                    doc_block = "\n".join(
                        _multi_angle_doc_line(doc) for doc in prompt_docs
                    )
                    if (
                        len(doc_block.encode("utf-8"))
                        > MULTI_ANGLE_DOC_BLOCK_MAX_BYTES
                    ):
                        raise MultiAngleAuthorityError(
                            "claim document block exceeds authority byte cap"
                        )
                package["claims"] = client.extract_claims_with_llm(
                    prompt_docs,
                    log=log,
                    mode=job["mode"],
                    question=job["question"],
                )
                model_invoked = bool(
                    getattr(client, "last_claim_extraction_model_invoked", False)
                )
                receipt = _claim_extraction_context_receipt(
                    mode=job["mode"], question=job["question"],
                    model_invoked=model_invoked,
                )
                package["claim_extraction_context"] = receipt
                log.record(
                    "bedrock.claim_extraction_context", params=receipt,
                    summary=(
                        "Claim Extraction prompt context committed"
                        if model_invoked else "Claim Extraction used offline fallback; model was not invoked"
                    ),
                )
        except Exception as exc:
            self._agos_complete_tool(
                invocation_id, status="failed", error=str(exc)
            )
            raise
        log.record("bedrock.complete", params={"step": 1, "task": "claim_extraction", "llm_active": model_invoked}, summary=f"{len(package['claims'])} claims")
        self._agos_complete_tool(
            invocation_id,
            output=[
                dataclasses.asdict(claim)
                if dataclasses.is_dataclass(claim)
                else claim
                for claim in package["claims"]
            ],
            status="success" if package["claims"] else "failed",
        )
        return package

    def _stage_trust_reasoning(self, package: dict) -> dict:
        from .agent.authoritative_kernel_mapper import run_authoritative_judgment
        from .agent.kernel_mapper import to_kernel_claim
        from .direction_resolution import resolve_direction

        finite = [d.ts for d in package["docs"] if math.isfinite(d.ts)]
        now = min(max(finite, default=time.time()), time.time())
        stance = build_stance_fn(stance_client=None, stance_remaining_time_fn=package["log"].remaining)
        # `offline` 反映 Step1（`_stage_claim_extraction`）決定的真實 live 狀態，
        # 不再寫死 True——`stance_client=None` 本來就不會真的打 Bedrock 分類，
        # 這裡只影響 DS EM 離線 fallback 是否觸發（見 `score()` docstring）。
        direction = resolve_direction(
            tuple(to_kernel_claim(claim) for claim in package["claims"]),
            coin=package["job"]["coin"],
            pit_epoch=now,
        )
        (
            package["kernel_output"],
            package["scored"],
            package["brief"],
            package["kernel_judgment"],
        ) = run_authoritative_judgment(
            package["claims"],
            pit_epoch=now,
            coin=package["job"]["coin"],
            query=package["job"]["question"],
            direction=direction,
            stance_fn=stance,
            offline=package["client"].offline,
        )
        package["stance"] = stance
        package["log"].record(
            "judgment.derive",
            params={
                "judgment_source": "trustforge_core.run_kernel",
                "contract_version": package["kernel_output"].contract_version,
            },
            summary=f"kernel scored {len(package['scored'])} claims",
        )
        return package

    def _stage_evidence_assembly(self, package: dict) -> dict:
        job = package["job"]
        client = package["client"]
        log = package["log"]

        def _build_report():
            return build_report(
                job["question"], job["coin"], QuestionType(job["question_type"]), package["brief"],
                client=client, log=log, stance_fn=package["stance"], scored=package["scored"],
                kernel_judgment=package["kernel_judgment"],
                locale=package.get("locale", DEFAULT_NARRATIVE_LOCALE),
                run_scope_id=job["job_id"],
            )

        narrative_tool_id = "bedrock-narrative-generation"
        narrative_allowed = self._agos_assert_tool_allowed(
            package, narrative_tool_id
        )
        batch_allocation = bool(package.get("batch_allocation"))
        if narrative_allowed and batch_allocation:
            config_version = os.getenv(
                "TRUSTFORGE_ATOMIC_BATCH_CONFIG_VERSION", ""
            ).strip() or "local-v1"
            expected_batch_cost = (
                Decimal(str(budget_guard.multi_angle_angle_max_cost_usd()))
                * len(MODES)
            ).quantize(Decimal("0.000001"), rounding=ROUND_CEILING)
            try:
                self._atomic_store().consume_call_slot(
                    batch_id=job["atomic_batch_id"], mode=job["atomic_mode"],
                    job_id=job["job_id"],
                    owner_token=package["allocation_owner_token"],
                    config_version=config_version,
                    expected_amount_usd=expected_batch_cost / len(MODES),
                    slot="evidence_narrative",
                )
            except Exception as exc:
                raise MultiAngleAuthorityError(
                    "atomic narrative call slot cannot be consumed"
                ) from exc

        def record_narrative_cost(receipt: dict[str, Any]) -> None:
            self._atomic_store().record_call_cost(
                batch_id=job["atomic_batch_id"], mode=job["atomic_mode"],
                job_id=job["job_id"],
                owner_token=package["allocation_owner_token"],
                slot="evidence_narrative", **{
                    key: receipt[key] for key in (
                        "accounting_token", "ledger_receipt", "actual_cost_usd",
                        "tokens_in", "tokens_out",
                    )
                },
            )

        if not narrative_allowed:
            log.record(
                "agos.tool_blocked",
                params={"tool_id": narrative_tool_id},
                summary="Narrative Bedrock blocked by Agent OS tool gate; forcing offline",
            )
            client = _sync_client_offline(client, offline=True)
            package["client"] = client
            package["report"], package["evidence"] = _build_report()
        elif (
            client.offline
            and not batch_allocation
            and getattr(client, "supports_llm_claim_extraction", True)
        ):
            # Step1 已判離線（未 live 資格 / 預留失敗）：Step3 narrative 不會
            # 憑空變成 live，維持離線、不需要再走一次閘。
            # 例外：Step1 走純 regex（如 AgentCore bridge）時 `client.offline=True`
            # 不代表 Step3 敘事無 live 額度，仍須進入下方獨立 live 閘判定 (#1447 F2)。
            package["report"], package["evidence"] = _build_report()
        else:
            # Step3（`build_report` 內的 narrative 呼叫，Bedrock #2）跟 Step1
            # 是兩次獨立真呼叫，中間隔著佇列等待——重新走一次獨立的 live 閘 +
            # 預留，反映呼叫當下最新的 cap 狀態，不沿用 Step1 當時已過期的判定
            # （避免這段等待期間才發生的「已達每日上限」被繞過）。
            if batch_allocation:
                log._atomic_accounting_callback = record_narrative_cost
                # Pure-regex Step 1 leaves client.offline=True without denying
                # narrative admission; do not lock Step 3 offline for it (#1447 N1).
                log._force_atomic_offline = client.offline and _claim_extraction_uses_llm()
            with _bedrock_live_attempt(
                log, batch_allocation=batch_allocation,
                formal_pre_reserved=(
                    job.get("formal_provider_operation_id")
                    if isinstance(job, dict)
                    else job["formal_provider_operation_id"]
                ) is not None,
                on_accounted=self._formal_accounting_callback(job),
            ) as live:
                client = _sync_client_offline(client, offline=not live)
                package["client"] = client
                invocation_id = (
                    self._agos_begin_tool(
                        package,
                        narrative_tool_id,
                        {"step": 3, "question_type": job["question_type"]},
                    )
                    if live
                    else None
                )
                try:
                    package["report"], package["evidence"] = _build_report()
                except Exception as exc:
                    self._agos_complete_tool(
                        invocation_id, status="failed", error=str(exc)
                    )
                    raise
                else:
                    evidence_refs = [
                        str(ref)
                        for item in package["evidence"]
                        for ref in [getattr(item, "source_url", None)]
                        if ref
                    ]
                    self._agos_complete_tool(
                        invocation_id,
                        output={
                            "report": (
                                dataclasses.asdict(package["report"])
                                if dataclasses.is_dataclass(package["report"])
                                else package["report"]
                            ),
                            "evidence_count": len(package["evidence"]),
                        },
                        evidence_refs=evidence_refs,
                        status="success",
                    )
        # ── Agent OS: mark evidence-eligible memories as actually used ──
        self._agos_mark_evidence_used(package)
        return package

    def _stage_report_delivery(self, package: dict) -> dict:
        job, log = package["job"], package["log"]
        # Reuse the public API's established presentation aggregates so a stored
        # pre-analysis snapshot has exactly the same contract as /api/analyze.
        from .agent.orchestrator import aggregate_trust_by_kind
        evidence = package["evidence"]
        memory_counts = self._agos_memory_counts(job["job_id"])
        payload = {"version": VERSION, "report": dataclasses.asdict(package["report"]),
                   "evidence": [public_evidence_dict(e) for e in evidence],
                   "trust_radar": aggregate_trust_by_kind(evidence),
                   "trust_components_aggregate": aggregate_trust_components(evidence),
                   "price_provenance": price_provenance_data(evidence),
                   "agent_os_memory_counts": memory_counts,
                   "retrieval_context": package.get("retrieval_context", []),
                    "execution": log.manifest(), "execution_log": to_public_events(log.events), "snapshot_id": job["snapshot_id"],
                   "mode": job["mode"], "question": job["question"],
                   "claim_extraction_context": package.get(
                       "claim_extraction_context",
                       _claim_extraction_context_receipt(
                           mode=job["mode"], question=job["question"], model_invoked=False,
                       ),
                   )}
        payload["report"]["memory_lineage"] = memory_counts
        # #1426：持久化前蓋上血緣章——報告可回溯 run（job）、snapshot、
        # scoring version 與 Evidence ids；商用發佈另以
        # `report_lineage.require_report_lineage` 強制齊備。
        attach_report_lineage(
            payload["report"],
            run_id=job["job_id"],
            snapshot_id=job["snapshot_id"],
            evidence_ids=extract_evidence_ids(evidence),
        )
        now = time.time()
        self._conn().execute("BEGIN IMMEDIATE")
        try:
            self._conn().execute("INSERT INTO analysis_results VALUES(?,?,?,?,?,?,?,?) ON CONFLICT (result_id) DO UPDATE SET job_id=EXCLUDED.job_id, snapshot_id=EXCLUDED.snapshot_id, coin=EXCLUDED.coin, mode=EXCLUDED.mode, question=EXCLUDED.question, payload_json=EXCLUDED.payload_json, published_at=EXCLUDED.published_at",
                                 (f"result-{job['job_id']}", job["job_id"], job["snapshot_id"], job["coin"], job["mode"], job["question"], json.dumps(payload, ensure_ascii=False), now))
            self._append_lineage(
                "result_published", entity_type="analysis_result",
                entity_id=f"result-{job['job_id']}", snapshot_id=job["snapshot_id"],
                job_id=job["job_id"], stage="report_delivery",
                parent_type="analysis_job", parent_id=job["job_id"],
                metadata={"report_schema_version": payload["report"].get("schema_version"),
                          "evidence_count": len(evidence)},
            )
            trusts = [float(item.trust) for item in evidence]
            TrustFeatureStore(connection=self._conn(), initialize=False).put_many(
                feature_set="analysis_trust.v1", entity_key=job["coin"],
                features={
                    "calibrated_confidence": payload["report"].get("calibrated_confidence", 0.0),
                    "raw_confidence": payload["report"].get("confidence", 0.0),
                    "evidence_count": len(evidence),
                    "average_evidence_trust": sum(trusts) / len(trusts) if trusts else 0.0,
                    "independent_source_count": len({item.source for item in evidence}),
                },
                event_time=now, available_at=now, snapshot_id=job["snapshot_id"],
                run_id=job["job_id"], source_reference=f"result-{job['job_id']}",
            )
            answer = payload["report"].get("market_judgment") or "分析完成"
            self._conn().execute(
                "INSERT INTO analysis_conversation VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT (message_id) DO UPDATE SET coin=EXCLUDED.coin, mode=EXCLUDED.mode, role=EXCLUDED.role, content=EXCLUDED.content, question_id=EXCLUDED.question_id, job_id=EXCLUDED.job_id, snapshot_id=EXCLUDED.snapshot_id, created_at=EXCLUDED.created_at",
                (f"message-{job['job_id']}", job["coin"], job["mode"], "hermes", answer,
                 None, job["job_id"], job["snapshot_id"], now),
            )
            self._conn().execute("UPDATE analysis_jobs SET state='completed',updated_at=? WHERE job_id=?", (now, job["job_id"]))
            if job["formal_provider_operation_id"] is not None:
                self._conn().execute(
                    """INSERT INTO formal_analysis_accounting_receipts
                       (job_id,provider_operation_id,reservation_id,max_reserved_cost,
                        actual_cost_micros,call_count,state,updated_at)
                       VALUES(?,?,?,?,0,0,'final',?)
                       ON CONFLICT(job_id) DO UPDATE SET state='final',updated_at=excluded.updated_at""",
                    (
                        job["job_id"],
                        job["formal_provider_operation_id"],
                        job["formal_reservation_id"],
                        job["formal_max_reserved_cost"],
                        now,
                    ),
                )
            self._conn().execute("COMMIT")
        except Exception:
            self._conn().execute("ROLLBACK"); raise
        if job["atomic_batch_id"]:
            try:
                authority = self._atomic_store()
                authority.record_job_terminal(
                    batch_id=job["atomic_batch_id"], mode=job["atomic_mode"],
                    job_id=job["job_id"],
                    owner_token=package["allocation_owner_token"],
                    state="completed",
                )
                settlement = authority.settle_batch(
                    batch_id=job["atomic_batch_id"]
                )
                if settlement.settled and settlement.synthesis_claimed:
                    synthesis_owner = f"synthesis-{uuid.uuid4().hex[:24]}"
                    synthesis_completed = False
                    if authority.claim_synthesis(
                        batch_id=job["atomic_batch_id"],
                        owner_token=synthesis_owner,
                        stale_before=int(
                            time.time() - STALE_RUNNING_JOB_THRESHOLD_SECONDS
                        ),
                    ):
                        self._maybe_trigger_synthesis(
                            job["snapshot_id"], job["coin"]
                        )
                        synthesis_completed = authority.complete_synthesis(
                            batch_id=job["atomic_batch_id"],
                            owner_token=synthesis_owner,
                        )
                    if synthesis_completed:
                        self._conn().execute(
                            "DELETE FROM analysis_atomic_owners WHERE batch_id=?",
                            (job["atomic_batch_id"],),
                        )
            except Exception as exc:
                raise MultiAngleAuthorityError(
                    "atomic terminal/settlement authority failed"
                ) from exc
        else:
            # Legacy batches retain their local claim until atomic migration.
            try:
                self._maybe_trigger_synthesis(job["snapshot_id"], job["coin"])
            except Exception:
                logging.getLogger(__name__).warning(
                    "multi-angle synthesis trigger failed (fail-soft) "
                    "for snapshot=%s coin=%s",
                    job["snapshot_id"], job["coin"], exc_info=True,
                )
        # ── Agent OS hook: finalize lineage at run end ──
        self._agos_finalize(package)
        return package

    # ─── Agent OS Integration Hooks ──────────────────────────────────────

    def _agos_build_context(self, package: dict) -> None:
        """Build Agent OS context manifest at run start (fail-soft).

        Performs:
          1. Memory retrieval — maps question context to formal memory refs
          2. Skill selection — discovers and freezes active analysis skills
          3. Context manifest — builds immutable manifest with all refs
        """
        try:
            from .agos_runtime import AgosRuntime, agos_enabled
            if not agos_enabled():
                return
            job = package["job"]
            runtime = self._get_agos_runtime()
            runtime._ensure_init()

            # 1. Memory retrieval: register retrieval_context as formal memory
            memory_refs = None
            if runtime._retrieval_adapter and package.get("retrieval_context"):
                items = [
                    {"content": str(ctx.get("question", "")), "published_at": ctx.get("timestamp")}
                    for ctx in package["retrieval_context"]
                ]
                if items:
                    memory_refs = runtime._retrieval_adapter.retrieve_from_source(
                        items,
                        run_id=job["job_id"],
                        source_provider="question_context_history",
                        kind="episodic",
                        reason="question_context_retrieval",
                        promote_to_evidence=False,
                    )

            # 2. Skill selection: discover active analysis skills
            skill_ids = None
            if runtime._skill_loader:
                active_skills = runtime._skill_loader.discover(family="analysis")
                if active_skills:
                    skill_ids = [s.skill_id for s in active_skills]

            # 3. Tool inventory: list registered tools for this run
            tool_ids = None
            if runtime._tool_registry:
                tools = runtime._tool_registry.list_tools()
                tool_ids = [t.tool_id for t in tools]

            # 4. Policy refs: capture active outer-policy revisions
            policy_refs = None
            try:
                from .skills import resolve_active_skills
                active_policies = resolve_active_skills()
                if active_policies:
                    policy_refs = [
                        {"policy_id": f"outer-{p['family']}", "revision_hash": p["revision"]}
                        for p in active_policies
                    ]
            except Exception:
                pass  # fail-soft: policies unavailable doesn't block

            # 5. Build context manifest
            manifest = runtime.build_context(
                job["job_id"],
                question=job["question"],
                snapshot_ref=job["snapshot_id"],
                memory_refs=memory_refs,
                skill_ids=skill_ids,
                tool_ids=tool_ids,
                policy_refs=policy_refs,
            )
            if manifest:
                package["agos_manifest"] = manifest
                package["log"].record(
                    "agos.context_manifest",
                    params={
                        "manifest_id": manifest.manifest_id,
                        "content_hash": manifest.content_hash,
                        "memory_count": len(manifest.included_refs.memory_refs),
                        "skill_count": len(manifest.included_refs.skill_refs),
                        "tool_count": len(manifest.included_refs.tool_refs),
                    },
                    summary=(
                        f"Agent OS context: {len(manifest.included_refs.memory_refs)} memories, "
                        f"{len(manifest.included_refs.skill_refs)} skills, "
                        f"{len(manifest.included_refs.tool_refs)} tools "
                        f"({manifest.token_used}/{manifest.token_budget} tokens)"
                    ),
                )
        except Exception as e:
            logging.getLogger(__name__).warning("Agent OS context build failed (fail-soft): %s", e)

    def _agos_finalize(self, package: dict) -> None:
        """Finalize Agent OS lineage at run end (fail-soft)."""
        try:
            from .agos_runtime import agos_enabled
            if not agos_enabled():
                return
            job = package["job"]
            runtime = self._get_agos_runtime()
            runtime.finalize_run(job["job_id"])
        except Exception as e:
            logging.getLogger(__name__).warning("Agent OS finalize failed (fail-soft): %s", e)

    def _get_agos_runtime(self) -> "AgosRuntime":
        """Return a thread-local runtime for thread-bound SQLite repositories."""
        runtime = getattr(self._local, "agos_runtime", None)
        if runtime is None:
            from .agos_runtime import AgosRuntime
            runtime = AgosRuntime()
            self._local.agos_runtime = runtime
            with self._agos_runtimes_lock:
                self._agos_runtimes.append(runtime)
        return runtime

    def _agos_begin_tool(self, package: dict, tool_id: str, args: dict) -> str | None:
        """Persist a pending receipt before an allowed external execution."""
        from .agos_runtime import agos_enabled

        if not agos_enabled():
            return None
        job = package.get("job")
        if not job:
            raise RuntimeError(f"cannot audit tool {tool_id}: run identity missing")
        invocation_id = self._get_agos_runtime().record_tool_invocation(
            job["job_id"], tool_id, args
        )
        if invocation_id is None:
            raise RuntimeError(
                f"cannot execute allowed tool {tool_id}: invocation receipt "
                "could not be persisted"
            )
        return invocation_id

    def _agos_complete_tool(
        self,
        invocation_id: str | None,
        *,
        output: Any = None,
        status: str,
        error: str | None = None,
        evidence_refs: list[str] | None = None,
    ) -> None:
        """Bind the actual result to its receipt; audit errors are observable."""
        if invocation_id is None:
            return
        self._get_agos_runtime().complete_tool_invocation(
            invocation_id,
            output=output,
            status=status,
            error=error,
            evidence_refs=evidence_refs,
        )

    def _agos_assert_tool_allowed(self, package: dict, tool_id: str) -> bool:
        """Pre-execution gate: check if tool is allowed to run.

        Returns True if tool may execute, False if blocked.
        When AGOS is disabled, always returns True (backward-compatible).
        When AGOS is enabled but tool is unknown/high-risk → blocks.
        Any internal error blocks execution (fail-closed).
        """
        try:
            from .agos_runtime import agos_enabled
            if not agos_enabled():
                return True
            runtime = self._get_agos_runtime()
            runtime._ensure_init()
            if runtime._tool_registry is None:
                # Registry failed to init → fail-closed
                logging.getLogger(__name__).warning(
                    "Agent OS tool registry unavailable; blocking tool %s (fail-closed)", tool_id
                )
                return False
            if not runtime._tool_registry.is_known(tool_id):
                # Unknown tool → blocked (but fail-soft for pipeline:
                # log warning, don't crash the entire analysis)
                logging.getLogger(__name__).warning(
                    "Agent OS: tool %s not registered, execution blocked", tool_id
                )
                return False
            # Check if requires approval (high-risk)
            if runtime._tool_registry.requires_approval(tool_id):
                logging.getLogger(__name__).warning(
                    "Agent OS: tool %s requires approval, execution blocked", tool_id
                )
                return False
            return True
        except Exception as e:
            logging.getLogger(__name__).warning(
                "Agent OS tool gate error (fail-closed, blocking): %s", e
            )
            return False

    def _agos_memory_counts(self, run_id: str) -> dict[str, int]:
        """Disclose persisted memory lineage without inferring usage."""
        empty = {"historical": 0, "evidence": 0, "used_as_evidence": 0}
        try:
            from .agos_runtime import agos_enabled
            if not agos_enabled():
                return empty
            return self._get_agos_runtime().memory_counts(run_id)
        except Exception as e:
            logging.getLogger(__name__).warning(
                "Agent OS memory count disclosure failed: %s", e
            )
            return empty

    def _agos_mark_evidence_used(self, package: dict) -> None:
        """Mark memory entries that were actually consumed by Trust scoring.

        Correlates the final Evidence list (from build_report/scoring) with
        memory entries via content_hash. Only memories whose content matches
        an actual Evidence item are marked as used_as_evidence — not all
        eligible memories in the manifest.
        """
        try:
            from .agos_runtime import agos_enabled
            if not agos_enabled():
                return
            job = package.get("job")
            evidence_list = package.get("evidence")
            manifest = package.get("agos_manifest")
            if not job or not evidence_list or not manifest:
                return
            runtime = self._get_agos_runtime()
            if runtime._memory_repo is None:
                return

            # Build set of content hashes from actual Evidence items
            evidence_hashes = set()
            for ev in evidence_list:
                # Evidence objects have content_reference field
                ref = getattr(ev, "content_reference", None) or ""
                if ref:
                    from .memory_os import memory_content_hash
                    evidence_hashes.add(memory_content_hash(ref))

            # Only mark memories whose hash matches actual evidence
            for mref in manifest.included_refs.memory_refs:
                if not mref.get("evidence_eligible"):
                    continue
                entry = runtime._memory_repo.get(mref["memory_id"])
                if entry and entry.content_hash in evidence_hashes:
                    runtime._memory_repo.mark_used_as_evidence(
                        entry.memory_id, job["job_id"]
                    )
        except Exception as e:
            logging.getLogger(__name__).warning(
                "Agent OS mark_used_as_evidence failed (fail-soft): %s", e
            )

    def status(self) -> dict[str, Any]:
        if self._readonly_store_missing():
            return {"agent": "hermes", "state": "continuous",
                    "stages": [{"id": stage, "queued": 0, "current": None, "next_retry_at": None} for stage in STAGES],
                    "queue": {"pending": 0, "capacity": QUEUE_CAPACITY, "backpressure": False},
                    "dead_letter_count": 0, "updated_at": iso_utc(time.time()),
                    "retry_dlq": {"retry_queue": [], "dead_letters": [], "stage_durations": [],
                                  "updated_at": iso_utc(time.time())}}
        stages = []
        for stage in STAGES:
            running = self._conn().execute("""SELECT j.coin,j.mode,j.question,j.snapshot_id,j.origin,j.priority,s.started_at,s.retry_count,s.error
              FROM analysis_stage_runs s JOIN analysis_jobs j USING(job_id) WHERE s.stage=? AND s.state='running' ORDER BY s.started_at LIMIT 1""", (stage,)).fetchone()
            queued = self._conn().execute("SELECT count(*) FROM analysis_stage_runs WHERE stage=? AND state='queued'", (stage,)).fetchone()[0]
            retry = self._conn().execute(
                "SELECT min(next_retry_at) FROM analysis_retry_queue WHERE stage=?", (stage,),
            ).fetchone()[0]
            stages.append({"id": stage, "queued": queued, "current": dict(running) if running else None,
                           "next_retry_at": retry})
        dead = self._conn().execute("SELECT count(*) FROM analysis_dead_letters").fetchone()[0]
        pending = self._conn().execute(
            "SELECT count(*) FROM analysis_jobs WHERE state IN ('queued','running')",
        ).fetchone()[0]
        queued_manual = self._conn().execute(
            "SELECT count(*) FROM analysis_jobs WHERE state IN ('queued','running') AND origin='manual'",
        ).fetchone()[0]
        return {"agent": "hermes", "state": "continuous", "stages": stages,
                "queue": {"pending": pending, "capacity": QUEUE_CAPACITY,
                          "backpressure": pending >= QUEUE_CAPACITY,
                          "manual_pending": queued_manual},
                "dead_letter_count": dead, "updated_at": iso_utc(time.time()),
                "retry_dlq": self.retry_dlq_telemetry()}

    def retry_dlq_telemetry(self, *, limit: int = 50) -> dict[str, Any]:
        """Queue/retry/DLQ telemetry for commercial analysis packages (#1430).

        Failed packages must stay observable instead of disappearing: this
        exposes the durable retry queue and dead-letter store with
        run/snapshot/mode/question dimensions, plus per-stage duration and
        failure aggregates. Each section is bounded by ``limit``. Raw error
        text is included here; the public API path redacts it through
        ``_public_analysis_diagnostics``.
        """
        if self._readonly_store_missing():
            return {"retry_queue": [], "dead_letters": [], "stage_durations": [],
                    "updated_at": iso_utc(time.time())}
        bound = max(1, min(limit, 200))
        retry_rows = [dict(row) for row in self._conn().execute(
            """SELECT r.job_id, r.stage, r.next_retry_at, r.attempt, r.error,
                      j.coin, j.mode, j.question, j.snapshot_id, j.origin,
                      j.state AS job_state
               FROM analysis_retry_queue r JOIN analysis_jobs j USING(job_id)
               ORDER BY r.next_retry_at LIMIT ?""", (bound,),
        ).fetchall()]
        dead_rows = [dict(row) for row in self._conn().execute(
            """SELECT job_id, stage, coin, mode, question, snapshot_id,
                      attempts, error, failed_at
               FROM analysis_dead_letters
               ORDER BY failed_at DESC LIMIT ?""", (bound,),
        ).fetchall()]
        durations = [dict(row) for row in self._conn().execute(
            """SELECT stage, count(*) AS runs,
                      avg(CASE WHEN duration_sec IS NOT NULL THEN duration_sec END) AS avg_duration_sec,
                      max(CASE WHEN duration_sec IS NOT NULL THEN duration_sec END) AS max_duration_sec,
                      sum(CASE WHEN state='failed' THEN 1 ELSE 0 END) AS failures,
                      sum(retry_count) AS retries
               FROM analysis_stage_runs GROUP BY stage ORDER BY stage""",
        ).fetchall()]
        return {"retry_queue": retry_rows, "dead_letters": dead_rows,
                "stage_durations": durations, "updated_at": iso_utc(time.time())}

    def job_status(self, job_id: str) -> dict[str, Any] | None:
        """Return one durable job and its atomically published report, if ready."""
        if self._readonly_store_missing():
            return None
        job = self._conn().execute("SELECT * FROM analysis_jobs WHERE job_id=?", (job_id,)).fetchone()
        if job is None:
            return None
        item = dict(job)
        result = self._conn().execute(
            "SELECT payload_json FROM analysis_results WHERE job_id=?", (job_id,),
        ).fetchone()
        item["result"] = json.loads(result["payload_json"]) if result else None
        ahead = self._conn().execute("""
          SELECT count(*) FROM analysis_jobs
          WHERE state='queued' AND current_stage=?
          AND (priority < ? OR (priority=? AND created_at < ?))
        """, (item["current_stage"], item["priority"], item["priority"], item["created_at"])).fetchone()[0]
        item["queue_position"] = ahead + 1 if item["state"] == "queued" else None
        return item

    def journey(self, *, limit: int = 50) -> dict[str, Any]:
        if self._readonly_store_missing():
            return {"jobs": [], "dead_letters": [], "updated_at": iso_utc(time.time())}
        jobs = [dict(row) for row in self._conn().execute(
            "SELECT * FROM analysis_jobs ORDER BY updated_at DESC LIMIT ?", (max(1, min(limit, 200)),),
        ).fetchall()]
        # Avoid the former 2N+2 query pattern (202 queries for the dashboard's
        # limit=100). Under polling, several callers could hold hundreds of
        # SQLite statements/connections long enough to trigger a retry storm.
        # Fetch both child collections in two bounded set queries instead.
        stages_by_job: dict[str, list[dict[str, Any]]] = {job["job_id"]: [] for job in jobs}
        attempts_by_job: dict[str, list[dict[str, Any]]] = {job["job_id"]: [] for job in jobs}
        if jobs:
            ids = list(stages_by_job)
            placeholders = ",".join("?" for _ in ids)
            for row in self._conn().execute(
                f"SELECT * FROM analysis_stage_runs WHERE job_id IN ({placeholders}) "
                "ORDER BY job_id,queue_entered_at", ids,
            ).fetchall():
                stages_by_job[row["job_id"]].append(dict(row))
            for row in self._conn().execute(
                f"SELECT * FROM analysis_stage_attempts WHERE job_id IN ({placeholders}) "
                "ORDER BY job_id,started_at", ids,
            ).fetchall():
                attempts_by_job[row["job_id"]].append(dict(row))
        for job in jobs:
            job["stages"] = stages_by_job[job["job_id"]]
            job["attempts"] = attempts_by_job[job["job_id"]]
        dead = [dict(row) for row in self._conn().execute(
            "SELECT * FROM analysis_dead_letters ORDER BY failed_at DESC LIMIT ?", (max(1, min(limit, 200)),),
        ).fetchall()]
        return {"jobs": jobs, "dead_letters": dead, "updated_at": iso_utc(time.time())}

    def improvement_history(self, *, limit: int = 500) -> dict[str, Any]:
        """Bounded durable measurements for the outer-framework proposal loop."""
        jobs = self._conn().execute(
            "SELECT coin,mode,question,state,retry_count,created_at,updated_at FROM analysis_jobs ORDER BY updated_at DESC LIMIT ?",
            (max(1, min(limit, 2000)),),
        ).fetchall()
        stages = self._conn().execute("""
          SELECT stage,count(*) runs,
                 avg(CASE WHEN duration_sec IS NOT NULL THEN duration_sec END) avg_duration_sec,
                 max(CASE WHEN duration_sec IS NOT NULL THEN duration_sec END) max_duration_sec,
                 sum(CASE WHEN state='failed' THEN 1 ELSE 0 END) failures,
                 sum(retry_count) retries
          FROM analysis_stage_runs GROUP BY stage ORDER BY stage
        """).fetchall()
        questions = [row[0] for row in self._conn().execute(
            "SELECT question FROM analysis_questions "
            "WHERE active=1 AND question NOT LIKE ? "
            "ORDER BY updated_at DESC LIMIT ?",
            (f"{RELEASE_CANARY_PREFIX}%", max(1, min(limit, 2000))),
        ).fetchall()]
        similar_pairs = 0
        compared_pairs = 0
        for index, question in enumerate(questions):
            for prior in questions[max(0, index - 20):index]:
                compared_pairs += 1
                if _question_similarity(question, prior) >= 0.72:
                    similar_pairs += 1
        return {
            "job_count": len(jobs),
            "completed_jobs": sum(1 for row in jobs if row["state"] == "completed"),
            "failed_jobs": sum(1 for row in jobs if row["state"] == "failed"),
            "retried_jobs": sum(1 for row in jobs if row["retry_count"] > 0),
            "active_question_count": len(questions),
            "compared_question_pairs": compared_pairs,
            "similar_question_pairs": similar_pairs,
            "similar_question_rate": round(similar_pairs / compared_pairs, 4) if compared_pairs else 0.0,
            "stages": [dict(row) for row in stages],
        }

    def requeue_dead_letter(self, job_id: str) -> bool:
        row = self._conn().execute("SELECT 1 FROM analysis_dead_letters WHERE job_id=?", (job_id,)).fetchone()
        if row is None: return False
        atomic_terminal = self._conn().execute(
            """SELECT 1 FROM analysis_atomic_terminal_failures
               WHERE job_id=?""",
            (job_id,),
        ).fetchone()
        if atomic_terminal is not None:
            return False
        self._conn().execute("BEGIN IMMEDIATE")
        try:
            self._conn().execute("DELETE FROM analysis_dead_letters WHERE job_id=?", (job_id,))
            self._conn().execute("DELETE FROM analysis_retry_queue WHERE job_id=?", (job_id,))
            self._conn().execute("DELETE FROM analysis_stage_runs WHERE job_id=?", (job_id,))
            self._conn().execute("UPDATE analysis_jobs SET state='queued',current_stage=?,retry_count=0,error=NULL,updated_at=? WHERE job_id=?",
                                 (STAGES[0], time.time(), job_id))
            self._conn().execute("COMMIT")
        except Exception:
            self._conn().execute("ROLLBACK"); raise
        self._checkpoint(job_id, STAGES[0], "queued")
        return True

    def prune(self, *, snapshot_days: int = 30, job_days: int = 30, result_days: int = 90) -> dict[str, int]:
        now = time.time(); counts: dict[str, int] = {}
        # Never delete a snapshot referenced by an active job or retained result.
        result_cutoff, job_cutoff, snapshot_cutoff = now-result_days*86400, now-job_days*86400, now-snapshot_days*86400
        counts["attempts"] = self._conn().execute(
            "DELETE FROM analysis_stage_attempts WHERE finished_at < ?", (job_cutoff,),
        ).rowcount
        counts["results"] = self._conn().execute("DELETE FROM analysis_results WHERE published_at < ?", (result_cutoff,)).rowcount
        old_jobs = [row[0] for row in self._conn().execute(
            "SELECT job_id FROM analysis_jobs WHERE updated_at < ? AND state IN ('completed','failed')", (job_cutoff,),
        ).fetchall()]
        for job_id in old_jobs:
            self._conn().execute("DELETE FROM analysis_stage_runs WHERE job_id=?", (job_id,))
            self._conn().execute("DELETE FROM analysis_dead_letters WHERE job_id=?", (job_id,))
            self._conn().execute("DELETE FROM analysis_retry_queue WHERE job_id=?", (job_id,))
            self._conn().execute("DELETE FROM analysis_jobs WHERE job_id=?", (job_id,))
        counts["jobs"] = len(old_jobs)
        counts["snapshots"] = self._conn().execute("""
          DELETE FROM analysis_snapshots WHERE created_at < ?
          AND snapshot_id NOT IN (SELECT snapshot_id FROM analysis_jobs)
          AND snapshot_id NOT IN (SELECT snapshot_id FROM analysis_results)
        """, (snapshot_cutoff,)).rowcount
        self._conn().execute("PRAGMA wal_checkpoint(PASSIVE)")
        return counts

    def latest(self, coin: str, mode: str, question: str | None = None) -> dict | None:
        if self._readonly_store_missing():
            return None
        sql = "SELECT payload_json FROM analysis_results WHERE coin=? AND mode=?"
        params: list[Any] = [coin.upper(), mode]
        if question:
            sql += " AND question=?"; params.append(question.strip())
        row = self._conn().execute(sql + " ORDER BY published_at DESC LIMIT 1", params).fetchone()
        if row is None and question:
            # Fallback: 精確 question 沒匹配到時，退回只用 coin+mode 取最新結果
            row = self._conn().execute(
                "SELECT payload_json FROM analysis_results WHERE coin=? AND mode=? ORDER BY published_at DESC LIMIT 1",
                [coin.upper(), mode],
            ).fetchone()
        return json.loads(row[0]) if row else None

    def refresh_once(self) -> list[str]:
        """Snapshot every coin and incrementally fill its idempotent analysis matrix.

        Revisiting an unchanged snapshot is intentional: when the durable queue is
        full, later refreshes enqueue the matrix entries that previously could not
        fit.  Existing jobs are protected by the database uniqueness constraint.
        """
        jobs: list[str] = []
        for coin in COIN_POOL:
            try:
                snapshot_id = self.create_snapshot(coin)
            except Exception:
                logging.exception("Hermes snapshot refresh failed for %s; other coins continue", coin)
                continue
            jobs.extend(self.enqueue_matrix(snapshot_id))
        return jobs

    def drain_status(self) -> dict[str, int | float | None]:
        """Return read-only unfinished work counts for a bounded one-shot drain."""
        conn = self._conn()
        pending_jobs = int(conn.execute(
            "SELECT count(*) FROM analysis_jobs WHERE state IN ('queued','running')"
        ).fetchone()[0])
        retry_row = conn.execute(
            "SELECT count(*), min(next_retry_at) FROM analysis_retry_queue"
        ).fetchone()
        return {
            "pending_jobs": pending_jobs,
            "retry_queued": int(retry_row[0] or 0),
            "unfinished_tasks": sum(q.unfinished_tasks for q in self._queues.values()),
            "live_timers": sum(1 for timer in self._timers if timer.is_alive()),
            "next_retry_at": float(retry_row[1]) if retry_row[1] is not None else None,
        }

    def join(self, timeout: float | None = None) -> bool:
        """Wait for stage queues to drain; return ``False`` if ``timeout`` expires.

        ``timeout=None`` preserves the original unbounded ``Queue.join()`` behavior.
        """
        if timeout is None:
            for stage in STAGES: self._queues[stage].join()
            return True
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            pending = [q for q in self._queues.values() if q.unfinished_tasks]
            if not pending:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            with pending[0].all_tasks_done:
                if pending[0].unfinished_tasks:
                    pending[0].all_tasks_done.wait(timeout=min(0.1, remaining))

    def stop(self) -> None:
        self._stop.set()
        for timer in self._timers: timer.cancel()
        self._timers.clear()
        for thread in self._threads: thread.join(timeout=1)
        self.close()

    def close(self) -> None:
        with self._agos_runtimes_lock:
            agos_runtimes, self._agos_runtimes = self._agos_runtimes, []
        for runtime in agos_runtimes:
            try:
                runtime.close()
            except Exception:
                pass
        self._local.agos_runtime = None
        with self._connections_lock:
            connections, self._connections = self._connections, []
        for conn in connections:
            try: conn.close()
            except sqlite3.Error: pass
        self._local.conn = None

    def __enter__(self) -> "AnalysisFlow":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def __del__(self):
        try: self.close()
        except Exception: pass
