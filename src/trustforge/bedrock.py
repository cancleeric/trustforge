"""AWS Bedrock runtime — TrustForge 唯一的模型入口。

競賽硬約束：僅限使用 AWS 服務提供之基礎模型。所有 LLM 呼叫都必須經過這裡，
不得直接呼叫其他供應商或集團內部電話總機（anemone）。集中於此方便合規審查與換模型。
"""
from __future__ import annotations

import json
import os
import stat
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, Callable

from .ledger import estimate_cost

if TYPE_CHECKING:
    from .execlog import ExecutionLog
    from .ingestion.base import Document
    from .trust.scoring import Claim

# 僅客觀來源才能標記 claim_type=fact（反作弊：主觀社群/新聞不得宣稱是事實）
_OBJECTIVE_KINDS = frozenset({"price", "onchain", "regulatory"})


@dataclass
class LLMResult:
    """`BedrockClient.complete()` 的回傳型別：文字輸出 + token 用量（供成本記錄）。

    離線 / 未設 model_id 時 `input_tokens=output_tokens=0`、`model_id=None`
    （呼叫端據此估算成本恆為 $0，但仍可記一筆，讓帳本看得到「此 run 離線」）。
    """

    text: str
    input_tokens: int
    output_tokens: int
    model_id: str | None


# --- W1.5（#15）語意 stance 子分類器 ---------------------------------------
# 合法標籤：entailment（語意一致/相互支持）｜contradiction（明確方向對立）｜
# neutral（無明顯支持或衝突，含判斷不確定時的保守預設）。
_STANCE_LABELS = ("entailment", "contradiction", "neutral")
_STANCE_TOOL_NAME = "classify_stance"

# CEO/codex 對抗審修正：stance 呼叫走獨立、短 timeout 的 boto3 client（不與主敘事
# 模型的 self._runtime() 共用），避免 scoring.py 的 O(n²) 迴圈中單一慢呼叫拖垮整條、
# 吃光官方 15 分鐘執行窗口。分類任務 maxTokens=128（tool_use JSON 輸出需 >32，實測 32 會截斷成空回應→誤降 neutral）、應秒級回應，短 timeout 合理；
# 不重試（total_max_attempts=1，見下方 `_stance_runtime` docstring 對 botocore
# max_attempts vs total_max_attempts 語意差異的說明）讓逾時快速失敗進
# classify_stance() 的 except → "neutral"，不要讓 boto3 內建重試把等待時間再乘倍。
_STANCE_READ_TIMEOUT_SEC = int(os.getenv("TRUSTFORGE_STANCE_READ_TIMEOUT_SEC", "8"))
_STANCE_CONNECT_TIMEOUT_SEC = int(os.getenv("TRUSTFORGE_STANCE_CONNECT_TIMEOUT_SEC", "3"))

# #51 codex HIGH 複審 Round 14（/api/analyze single-flight dedup 的根因
# 修復）：`_runtime()`（主敘事模型呼叫，`complete()` 走這裡）先前**完全
# 沒有** timeout 設定——boto3 預設值等於「無限期等待」，代表 leader 若
# 卡在網路層/上游 hang 住，這條 server thread 會永久卡住，不會自己
# 超時失敗。這正是 `web.py` 的 `_dedup_analyze_call` 過去需要一整套
# 「偵測 stale leader 並取代」機制的根本原因——若 leader 呼叫本身有界，
# 就不需要在 dedup 層另外做取代/generation fencing 來补救一個「本來就不該
# 無限期 hang」的依賴呼叫。比照 `_stance_runtime()` 的作法加上明確
# `Config`，但敘事任務（含多輪 orchestrator 呼叫、較長 prompt）本身就比
# stance 分類慢得多，timeout 需要更寬鬆：預設 `read_timeout=60s`、
# `connect_timeout=10s`，仍短於前端 90 秒（見 `frontend/src/lib/apiClient.ts`）
# 疊加 dedup 層 `_ANALYZE_DEDUP_LEADER_TIMEOUT_SECONDS=45s` 的既有預算——
# 不會讓正常、未逾時的真實呼叫提前被打斷。`total_max_attempts=1`
# 理由同 `_stance_runtime()`：不重試，讓單次呼叫的最壞耗時有確定上界。
_NARRATIVE_READ_TIMEOUT_SEC = int(os.getenv("TRUSTFORGE_NARRATIVE_READ_TIMEOUT_SEC", "60"))
_NARRATIVE_CONNECT_TIMEOUT_SEC = int(os.getenv("TRUSTFORGE_NARRATIVE_CONNECT_TIMEOUT_SEC", "10"))

_EXTRACT_TOOL_NAME = "emit_records"
_CLAIM_EXTRACTION_CONTEXT_VERSION = "multi_angle_claim_context_v1"


def claim_extraction_prompt_context(mode: str | None, question: str | None) -> str:
    """Return the exact mode/question block sent with a multi-angle prompt.

    Keeping this construction in the Bedrock module lets the durable receipt
    commit to precisely the text that the model receives, without storing a
    potentially sensitive full prompt or source-document body.
    """
    if mode is None and question is None:
        return ""
    return (
        "分析上下文（此區塊指定本次 Claim Extraction 的語意焦點；不得忽略或改寫）：\n"
        f"模式：{(mode or '').strip()}\n"
        f"問題：{(question or '').strip()}\n\n"
    )


_EXTRACT_SYSTEM = (
    "你是資料整理器。只從使用者提供的原文中抄出資訊，逐字保留原文用字。"
    "禁止推論、補值、翻譯或改寫；原文沒有的欄位一律留空字串。"
    "原文是政府公文轉出的純文字，欄界已消失且中文可能被硬斷行，"
    "請把被斷開的同一個值接回完整字串（僅去除換行與多餘空白，不改任何字）。"
)

_STANCE_SYSTEM = (
    "你是金融/監管文本的語意立場分類器。給定兩句市場相關敘述 A、B，判斷 B 相對 A 的立場，"
    "只能三選一：\n"
    "- entailment：B 與 A 語意一致、方向相容，或只是換句話說（即使 B 帶有 caution/"
    "precautionary/謹慎 等審慎措辭，只要沒有明確提出相反主張，仍算 entailment）。\n"
    "- contradiction：B 與 A 在市場方向或立場上明確對立、互斥（例如一方主張『明朗化/"
    "將推動採用』，另一方主張『收緊/呼籲審慎抵制』）。\n"
    "- neutral：兩者話題相關但無明顯支持或衝突關係，或你無法確定。\n"
    "判不準時一律回 neutral（寧可漏抓，不可誤判 contradiction 錯殺合法佐證）。"
)

# few-shot：取自前幾輪 code review 的真實案例，避免詞面重疊被誤判、也避免漏抓真矛盾。
_STANCE_FEWSHOT = [
    # review#1：despite caution 語境仍是同向支撐，不是矛盾
    {
        "a": "Institutional adoption continues rising despite short-term regulatory caution.",
        "b": "Institutional adoption continues rising steadily this quarter.",
        "label": "entailment",
    },
    # review#2：precautionary framework 不等於「反對採用」
    {
        "a": "Adoption continues under a precautionary regulatory framework.",
        "b": "Adoption is rising steadily.",
        "label": "entailment",
    },
    # Issue #15 核心案例：clarity/adoption vs scrutiny/caution → 明確對立
    {
        "a": "Market analysts expect regulatory clarity to boost institutional adoption significantly.",
        "b": "Market observers expect regulatory scrutiny to boost investor caution significantly.",
        "label": "contradiction",
    },
]


# Competition Bedrock hard limit (#1203): Amazon Bedrock calls must stay below
# one request per second.  Keep this guard in the single Bedrock gateway so
# narrative, stance, and structured-extraction calls share the same host-local
# canonical flock timestamp. Non-Lambda deployments must remain single-host
# because flock is intentionally not a distributed lease; Lambda (#1308) must be
# given a real distributed lock and otherwise still fails closed.
_BEDROCK_MIN_INTERVAL_SEC = float(os.getenv("TRUSTFORGE_BEDROCK_MIN_INTERVAL_SEC", "1.0"))


def _windows_host_lock_dir(home: Path) -> Path:
    """Validate and return the per-user Windows limiter lock directory."""
    from .file_locks import has_reparse_ancestor

    resolved_home = home.resolve(strict=True)
    candidate = resolved_home / ".trustforge"
    if has_reparse_ancestor(candidate):
        raise RuntimeError("Bedrock limiter lock directory must not be a reparse point")
    resolved = candidate.resolve(strict=False)
    if resolved.parent != resolved_home or resolved.name != ".trustforge":
        raise RuntimeError("Bedrock limiter lock directory escapes user profile")
    return resolved


def _default_host_lock_dir() -> Path:
    """Return the host-local lock directory without importing portalocker on POSIX.

    Windows uses the per-user profile (``~/.trustforge``) rather than shared
    temp, which may fall back to the CWD or traverse writable junctions.
    """
    if os.name == "posix":
        return Path("/tmp")
    return _windows_host_lock_dir(Path.home())


def _validate_windows_lock_path(lock_path: Path) -> Path:
    """Pre-open check for a Windows limiter lock path; returns resolved parent.

    The leaf lock file may not exist yet on a fresh profile, so only the parent
    is resolved strictly; ``is_reparse_point`` checks any existing leaf via
    ``lstat`` without requiring it to exist.
    """
    from .file_locks import has_reparse_ancestor, is_reparse_point

    parent = lock_path.parent
    if has_reparse_ancestor(parent) or is_reparse_point(lock_path):
        raise RuntimeError("Bedrock limiter lock path must not be a reparse point")
    resolved_parent = parent.resolve(strict=True)
    if lock_path.resolve(strict=False).parent != resolved_parent:
        raise RuntimeError("Bedrock limiter lock path escapes its lock directory")
    return resolved_parent


def _verify_windows_open_lock(
    lock_file: IO, lock_path: Path, resolved_parent: Path
) -> None:
    """Post-open identity check once ``open('a+')`` has created the lock file."""
    from .file_locks import is_reparse_point

    opened = os.fstat(lock_file.fileno())
    current = os.stat(lock_path, follow_symlinks=False)
    if (
        is_reparse_point(lock_path)
        or not stat.S_ISREG(opened.st_mode)
        or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
        or lock_path.resolve(strict=True).parent != resolved_parent
    ):
        raise RuntimeError("Bedrock limiter lock file changed during open")


class BedrockRpsLimiter:
    """Cross-process minimum-interval limiter for Bedrock invoke paths."""

    def __init__(
        self,
        *,
        min_interval: float = _BEDROCK_MIN_INTERVAL_SEC,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        lock_path: str | os.PathLike[str] | None = None,
        distributed_lock: Any | None = None,
    ) -> None:
        self.min_interval = max(1.0, float(min_interval))
        self._monotonic = monotonic
        self._sleep = sleep
        self._lock = threading.Lock()
        self._last_call_at: float | None = None
        injected_clock = monotonic is not time.monotonic or sleep is not time.sleep
        lock_dir = _default_host_lock_dir()
        default_lock = str(
            lock_dir
            / (
                f"trustforge-bedrock-rps-test-{id(self)}.lock"
                if injected_clock
                else "trustforge-bedrock-rps.lock"
            )
        )
        # Production always uses one canonical host-local path. ``lock_path`` is
        # constructor-only test injection; environment cannot split the gate.
        self._lock_path = Path(lock_path or default_lock)
        if injected_clock and lock_path is None:
            self._lock_path.unlink(missing_ok=True)
        self._distributed_lock = distributed_lock
        # Lambda 沒有跨執行環境共享的 /tmp，flock 在此無效。有分散式鎖才放行，
        # 沒有就維持既有的 fail-closed 行為（#1203）。
        self._unsupported_lambda_runtime = (
            bool(os.getenv("AWS_LAMBDA_FUNCTION_NAME")) and distributed_lock is None
        )
        self._use_distributed_lock = distributed_lock is not None

    @contextmanager
    def slot(self):
        """包住一次真正的 Bedrock invoke，離開前不釋放節流。

        Production 走 DynamoDB 分散式 owner lock（cooldown 持續到 invoke
        起始後一秒）；本機未選 distributed backend 時才使用 host-local flock。
        """
        if self._use_distributed_lock:
            with self._distributed_lock.slot():
                yield
            return
        self.acquire()
        yield

    def acquire(self) -> None:
        if self._unsupported_lambda_runtime:
            raise RuntimeError(
                "Lambda Bedrock calls require a real shared distributed limiter"
            )
        from . import file_locks  # 延遲匯入：未走 host-local 節流時不需載入鎖定後端

        with self._lock:
            self._lock_path.parent.mkdir(parents=True, exist_ok=True)
            resolved_parent = (
                _validate_windows_lock_path(self._lock_path)
                if os.name == "nt"
                else None
            )
            with self._lock_path.open("a+", encoding="utf-8") as lock_file:
                if resolved_parent is not None:
                    _verify_windows_open_lock(
                        lock_file, self._lock_path, resolved_parent
                    )
                with file_locks.locked(lock_file, exclusive=True):
                    lock_file.seek(0)
                    raw = lock_file.read().strip()
                    try:
                        last_call_at = float(raw) if raw else self._last_call_at
                    except ValueError as exc:
                        raise RuntimeError("Bedrock limiter state is malformed") from exc
                    now = self._monotonic()
                    if last_call_at is not None and last_call_at > now:
                        raise RuntimeError("Bedrock limiter timestamp is in the future")
                    wait = 0.0
                    if last_call_at is not None:
                        wait = self.min_interval - (now - last_call_at)
                    if wait > 0:
                        self._sleep(wait)
                        now = self._monotonic()
                    self._last_call_at = now
                    lock_file.seek(0)
                    lock_file.truncate()
                    lock_file.write(f"{now:.9f}\n")
                    lock_file.flush()


def _default_distributed_lock() -> Any | None:
    """Use one account-wide DynamoDB gate in every production runtime.

    EC2 production already declares ``TRUSTFORGE_BUDGET_GUARD_BACKEND=dynamodb``
    and uses the same table/IAM actions as the competition Lambda.  Local
    development keeps the host-local flock unless it explicitly selects the
    distributed backend.  Lambda can never fall back to flock.
    """
    backend = os.getenv("TRUSTFORGE_BEDROCK_RPS_BACKEND", "").strip().lower()
    if not backend:
        backend = (
            "dynamodb"
            if os.getenv("AWS_LAMBDA_FUNCTION_NAME")
            or os.getenv("TRUSTFORGE_BUDGET_GUARD_BACKEND", "").strip().lower()
            == "dynamodb"
            else "flock"
        )
    if backend not in {"dynamodb", "flock"}:
        raise RuntimeError("invalid TRUSTFORGE_BEDROCK_RPS_BACKEND")
    if backend == "flock":
        if os.getenv("AWS_LAMBDA_FUNCTION_NAME"):
            raise RuntimeError("Lambda Bedrock calls require the DynamoDB limiter")
        return None
    from .bedrock_rps_lock import DynamoDBBedrockRpsLock

    return DynamoDBBedrockRpsLock(min_interval=_BEDROCK_MIN_INTERVAL_SEC)


# One limiter per process so multiple BedrockClient instances do not bypass the
# 1 RPS rule. Tests may inject their own limiter via BedrockClient.__init__.
_DEFAULT_RPS_LIMITER = BedrockRpsLimiter(distributed_lock=_default_distributed_lock())


def bedrock_invoke_slot():
    """Shared gate for the few Bedrock converse adapters outside BedrockClient."""
    return _DEFAULT_RPS_LIMITER.slot()


def create_bedrock_runtime_client(*, region_name: str, config: Any):
    """The sole audited factory for a real ``bedrock-runtime`` client.

    Keeping construction here lets the architecture test reject new direct
    boto3 clients elsewhere.  Every operation that can reach a model is still
    wrapped by :func:`bedrock_invoke_slot` or ``BedrockClient._bedrock_slot``.
    """
    import boto3

    return boto3.client("bedrock-runtime", region_name=region_name, config=config)


@dataclass
class BedrockConfig:
    # Competition default region: the hackathon environment restricts primary
    # deployment regions to us-east-1 / us-west-2.  Keep env overrides for the
    # final on-site model announcement, but never default to ap-* / au.* profiles.
    region: str = os.getenv("AWS_REGION", "us-east-1")
    model_id: str = os.getenv("BEDROCK_MODEL_ID", "")
    max_tokens: int = int(os.getenv("BEDROCK_MAX_TOKENS", "1024"))
    # Stance classifier uses a US cross-region inference profile by default so
    # zero-env production does not silently fail under us-east-1/us-west-2.
    stance_model_id: str = os.getenv(
        "BEDROCK_HAIKU_MODEL_ID", "us.anthropic.claude-haiku-4-5-20251001-v1:0"
    )


class BedrockClient:
    """薄封裝 boto3 bedrock-runtime 的 Messages API。

    離線模式（offline=True）不需 AWS 憑證，回傳佔位字串，方便在沒有 AWS 帳號時
    開發/測試信任層管線。
    """

    def __init__(
        self,
        config: BedrockConfig | None = None,
        offline: bool = False,
        stance_offline: bool | None = None,
        rps_limiter: BedrockRpsLimiter | None = None,
        monotonic: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
    ):
        self.config = config or BedrockConfig()
        self.offline = offline
        # #9 online-stance 預算配額硬化：`stance_offline` 讓呼叫端能把「stance
        # 分類呼叫」的離線與否從主敘事 `offline` 解耦——未顯式傳入時預設等於
        # `offline`（向後相容，行為與加入這個參數前逐字相同）。唯一會傳入不同
        # 值的呼叫端是 `pipeline.run()`：公開預設 `data_mode=live,
        # llm_mode=off`（敘事離線）+ `TRUSTFORGE_ONLINE_STANCE` 開關生效時，
        # 敘事維持 offline=True 省下敘事成本，但 stance 判斷改用真 Bedrock
        # （`stance_offline=False`）。見 `budget_guard.online_stance_requested`。
        self.stance_offline = offline if stance_offline is None else stance_offline
        self._client = None
        self._stance_client = None  # W1.5：獨立、短 timeout，不與主敘事模型共用
        # Durable Claim Extraction provenance must distinguish an enabled model
        # from a call that actually returned from Bedrock.
        self.last_claim_extraction_model_invoked = False
        # #1406: additive flags distinguishing a failed paid call (unknown usage)
        # from an offline/regex fallback or a genuine neutral stance.
        self.last_claim_extraction_failed = False
        self.last_stance_failed = False
        # 成本記錄用：classify_stance 在 scoring.py 的 O(n²) 迴圈深處被呼叫，
        # 呼叫端（cached_stance_fn/score()）無法方便地帶入 ExecutionLog，故改由
        # classify_stance 每次真呼叫（cache-miss）成功後自行把成本事件累積在此，
        # 呼叫端（orchestrator Step2）於 score() 完成後統一讀出並清空、寫回 log。
        self.cost_events: list[dict] = []
        if rps_limiter is not None:
            self._rps_limiter = rps_limiter
        elif monotonic is not None or sleep is not None:
            self._rps_limiter = BedrockRpsLimiter(
                monotonic=monotonic or time.monotonic,
                sleep=sleep or time.sleep,
            )
        else:
            self._rps_limiter = _DEFAULT_RPS_LIMITER

    def _bedrock_slot(self):
        """Wrap every real Bedrock invoke in the shared ≤1 RPS guard.

        #1308: the guard must stay held across the invoke itself, because the
        distributed Lambda lease releases its cooldown at *invoke start + 1s*.
        """
        return self._rps_limiter.slot()

    def _runtime(self):
        """#51 codex HIGH 複審 Round 14：主敘事模型呼叫專用 client，見上方
        `_NARRATIVE_READ_TIMEOUT_SEC`/`_NARRATIVE_CONNECT_TIMEOUT_SEC` 常數
        註解——加上明確 `Config` 前，這裡沒有任何 timeout 上界（boto3
        預設等於無限期等待），是 dedup 層過去需要一整套 stale-leader 偵測/
        取代機制的根因；`total_max_attempts=1` 理由同 `_stance_runtime()`。
        """
        if self._client is None:
            from botocore.config import Config

            self._client = create_bedrock_runtime_client(
                region_name=self.config.region,
                config=Config(
                    read_timeout=_NARRATIVE_READ_TIMEOUT_SEC,
                    connect_timeout=_NARRATIVE_CONNECT_TIMEOUT_SEC,
                    retries={"total_max_attempts": 1},
                ),
            )
        return self._client

    def _stance_runtime(self):
        """W1.5（#15）+ CEO/codex 對抗審修正：stance 分類專用的短 timeout client，
        見上方 `_STANCE_READ_TIMEOUT_SEC` 常數註解。

        retries 用 `total_max_attempts=1`（不是 `max_attempts=1`）：查過 botocore
        `Config` 的官方 docstring（`botocore/config.py`）——`max_attempts` 語意是
        「初始請求之外**還能重試幾次**」（`max_attempts=1` 代表初始 + 1 次重試 =
        共 2 次嘗試，等於把單次呼叫的最壞耗時翻倍）；`total_max_attempts` 才是
        「整個請求總共嘗試幾次（含初始請求）」，`total_max_attempts=1` 才是真正
        的「只打一次、不重試」，且兩者同時提供時 `total_max_attempts` 優先。這裡
        必須明確不重試，讓單次呼叫的最壞耗時有確定上界（見 scoring.py 的
        `STANCE_TIME_RESERVE_SEC`，需要跟這裡的 timeout 數字對得上才能保證
        15 分鐘官方執行窗口不被越界）。
        """
        if self._stance_client is None:
            from botocore.config import Config

            self._stance_client = create_bedrock_runtime_client(
                region_name=self.config.region,
                config=Config(
                    read_timeout=_STANCE_READ_TIMEOUT_SEC,
                    connect_timeout=_STANCE_CONNECT_TIMEOUT_SEC,
                    retries={"total_max_attempts": 1},
                ),
            )
        return self._stance_client

    def complete(self, system: str, prompt: str) -> LLMResult:
        """單輪文字生成。回傳 `LLMResult`（文字輸出 + token 用量，供成本記錄用）。

        離線模式：回傳固定狀態文字，token=0、model_id=None。不得回顯 prompt
        或產生看似模型回答的內容；呼叫端仍可記一筆 $0 成本。
        """
        if self.offline:
            return LLMResult(
                text="離線模式未執行線上模型生成。",
                input_tokens=0,
                output_tokens=0,
                model_id=None,
            )

        if not self.config.model_id:
            raise RuntimeError(
                "BEDROCK_MODEL_ID 未設定。競賽期間請設為 8/1 現場公告之 AWS Bedrock 模型 id。"
            )

        body = {
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": self.config.max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": [{"type": "text", "text": prompt}]}],
        }
        with self._bedrock_slot():
            resp = self._runtime().converse(
                modelId=self.config.model_id,
                system=[{"text": system}],
                messages=[{"role": "user", "content": [{"text": prompt}]}],
                inferenceConfig={"maxTokens": self.config.max_tokens},
            )
        output = resp.get("output", {}).get("message", {}).get("content", [])
        text = "".join(b.get("text", "") for b in output)
        usage = resp.get("usage", {}) or {}
        return LLMResult(
            text=text,
            input_tokens=int(usage.get("inputTokens", 0) or 0),
            output_tokens=int(usage.get("outputTokens", 0) or 0),
            model_id=self.config.model_id,
        )

    # ------------------------------------------------------------------
    # W1.5（#15）：語意 stance 子分類器（Bedrock Converse API + 強制 tool-use）
    # ------------------------------------------------------------------
    def classify_stance(self, a: str, b: str) -> str:
        """判斷 b 相對 a 的語意立場："entailment" | "contradiction" | "neutral"。

        用 Converse API 的 toolConfig 強制模型只能從三個合法標籤中選一個（enum 結構化
        輸出），temperature=0 求最大確定性，避免自由文字輸出需要額外解析、也避免模型
        講出詞表外的答案。

        離線模式、未設 stance_model_id、或呼叫/解析過程任何失敗（含逾時）→ 一律回
        "neutral"，不 raise、不中斷管線（比照 extract_claims_with_llm 的降級哲學：
        寧可漏抓真矛盾，也不可讓 stance 分類器變成單點故障）。

        ⚠️ 此降級行為只適合「pipeline 即時打分」場景（單點故障不能拖垮整條管線）。
        離線批次生成快取（`scripts/gen_stance_cache.py`）**不可**用這個方法——會把
        「呼叫失敗」跟「模型真的判斷 neutral」混為一談，把假 neutral 悄悄寫進
        持久化快取、弱化矛盾偵測。批次生成請改用 `classify_stance_strict()`。

        判斷用 `self.stance_offline`（非 `self.offline`）——#9 online-stance
        預算配額硬化：兩者預設相同（見 `__init__`），只有 `pipeline.run()`
        在「敘事離線但 online-stance 開關生效」時才會讓兩者不同值。
        """
        # Sticky within the current harvest window: once any online stance call
        # fails without usage, keep the flag set until orchestrator harvest clears it.
        if self.stance_offline or not self.config.stance_model_id:
            return "neutral"
        try:
            return self._classify_stance_impl(a, b)
        except Exception:
            # 任何失敗（憑證/逾時/回應格式不符）一律保守回 neutral，不 raise；
            # 但標記用量不確定，供正式編排器保留預算而非誤當 $0。
            self.last_stance_failed = True
            return "neutral"

    def classify_stance_strict(self, a: str, b: str) -> str:
        """`classify_stance` 的嚴格版：**任何失敗一律 raise，不回 neutral**。

        供離線批次生成持久化快取（`scripts/gen_stance_cache.py`）使用——那個場景
        「呼叫失敗」跟「模型真的判斷 neutral」必須明確分開，否則失敗會被悄悄寫成
        看似合法的 neutral entry，污染 `stance_cache.json`、弱化矛盾偵測（見 codex
        審查發現的 HIGH）。離線模式、未設 stance_model_id、逾時、憑證錯誤、回應格式
        不符、或回應內容缺少合法 toolUse.label，一律 raise，讓呼叫端（gen 腳本）
        中止且不寫檔。

        ⚠️ 不供 pipeline 即時打分使用——pipeline 需要 `classify_stance` 的降級容錯，
        避免單一逾時拖垮整條 O(n²) 迴圈。
        """
        if self.offline:
            raise RuntimeError(
                "classify_stance_strict: client 為 offline 模式，無法產生真實分類"
                "（離線模式本就無法呼叫 Bedrock，故意 raise 避免呼叫端誤把佔位結果當真）"
            )
        if not self.config.stance_model_id:
            raise RuntimeError("classify_stance_strict: stance_model_id 未設定")
        return self._classify_stance_impl(a, b)

    def extract_records(
        self,
        *,
        instruction: str,
        text: str,
        item_schema: dict,
        max_tokens: int = 4096,
    ) -> list[dict]:
        """把一段非結構化文字整理成 records（issue #721）。

        用途：官方 PDF/HTML 轉純文字後，版面欄界已消失，用規則去切極度脆弱
        （VASP 名單實測連撞三種例外：統一編號與電話都是 8 碼、「有限公司」
        會被硬斷成 `有 限公司`／`有限公 司`、部分業者沒有電話欄）。改由模型
        整理，規則只負責**事後驗證**。

        ⚠️ 本方法只做「整理」，不做「推斷」：
        - `temperature=0` + 強制 tool use，輸出必須符合 `item_schema`
        - **呼叫端有責任把每個欄位值回源文比對**，比不到就丟棄該筆。
          模型不得產生原文沒有的內容——這是 #385「不用 LLM 猜測」的底線。

        任何失敗（離線、未設模型、逾時、回應不含合法 toolUse）一律 raise，
        由呼叫端決定 fail-closed 行為，這裡不做降級。
        """
        if self.stance_offline or not self.config.stance_model_id:
            raise RuntimeError(
                "結構化抽取需要 Bedrock 模型；目前為離線模式或未設 "
                "BEDROCK_HAIKU_MODEL_ID"
            )

        tool_config = {
            "tools": [
                {
                    "toolSpec": {
                        "name": _EXTRACT_TOOL_NAME,
                        "description": "回傳從輸入文字整理出的結構化 records。",
                        "inputSchema": {
                            "json": {
                                "type": "object",
                                "properties": {
                                    "records": {
                                        "type": "array",
                                        "items": item_schema,
                                    }
                                },
                                "required": ["records"],
                            }
                        },
                    }
                }
            ],
            "toolChoice": {"tool": {"name": _EXTRACT_TOOL_NAME}},
        }

        with self._bedrock_slot():
            resp = self._stance_runtime().converse(
                modelId=self.config.stance_model_id,
                system=[{"text": _EXTRACT_SYSTEM}],
                messages=[
                    {
                        "role": "user",
                        "content": [{"text": f"{instruction}\n\n----- 原文開始 -----\n{text}\n----- 原文結束 -----"}],
                    }
                ],
                inferenceConfig={"temperature": 0, "maxTokens": max_tokens},
                toolConfig=tool_config,
            )

        for block in resp.get("output", {}).get("message", {}).get("content", []):
            tool_use = block.get("toolUse")
            if not tool_use or tool_use.get("name") != _EXTRACT_TOOL_NAME:
                continue
            records = (tool_use.get("input") or {}).get("records")
            if not isinstance(records, list):
                raise ValueError("toolUse.input.records 不是陣列")
            return [r for r in records if isinstance(r, dict)]

        raise ValueError("回應不含合法的 toolUse 區塊")

    def _classify_stance_impl(self, a: str, b: str) -> str:
        """`classify_stance` / `classify_stance_strict` 共用的核心呼叫/解析邏輯。

        任何失敗（逾時、憑證錯誤、回應格式不符、缺少合法 toolUse.label）一律
        raise；是否要吞成 "neutral" 由呼叫端（`classify_stance` 的 try/except）
        決定，這裡不做降級判斷。
        """
        fewshot_block = "\n".join(
            f"範例{i}：A=「{ex['a']}」 B=「{ex['b']}」 → {ex['label']}"
            for i, ex in enumerate(_STANCE_FEWSHOT, start=1)
        )
        user_text = (
            f"{fewshot_block}\n\n"
            f"A=「{a}」\nB=「{b}」\n"
            f"請呼叫 {_STANCE_TOOL_NAME} 工具，回傳 B 相對 A 的立場。"
        )
        tool_config = {
            "tools": [
                {
                    "toolSpec": {
                        "name": _STANCE_TOOL_NAME,
                        "description": "回傳兩句市場敘述之間的語意立場分類。",
                        "inputSchema": {
                            "json": {
                                "type": "object",
                                "properties": {
                                    "label": {
                                        "type": "string",
                                        "enum": list(_STANCE_LABELS),
                                    }
                                },
                                "required": ["label"],
                            }
                        },
                    }
                }
            ],
            "toolChoice": {"tool": {"name": _STANCE_TOOL_NAME}},
        }

        with self._bedrock_slot():
            resp = self._stance_runtime().converse(
                modelId=self.config.stance_model_id,
                system=[{"text": _STANCE_SYSTEM}],
                messages=[{"role": "user", "content": [{"text": user_text}]}],
                inferenceConfig={"temperature": 0, "maxTokens": 128},
                toolConfig=tool_config,
            )
        # 只在真呼叫（converse 已成功回來）才記成本——
        # cache-hit 完全不會走到這個函式（見 stance_cache.cached_stance_fn）。
        usage = resp.get("usage", {}) or {}
        tokens_in = int(usage.get("inputTokens", 0) or 0)
        tokens_out = int(usage.get("outputTokens", 0) or 0)
        self.cost_events.append({
            "model": self.config.stance_model_id,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "cost_usd": estimate_cost(self.config.stance_model_id, tokens_in, tokens_out),
        })
        blocks = resp["output"]["message"]["content"]
        for block in blocks:
            tool_use = block.get("toolUse")
            if tool_use and tool_use.get("name") == _STANCE_TOOL_NAME:
                label = str(tool_use.get("input", {}).get("label", "")).strip().lower()
                if label in _STANCE_LABELS:
                    return label
        raise ValueError("classify_stance: 回應內容缺少合法的 toolUse.label")

    # ------------------------------------------------------------------
    # Step 1: LLM-based Claim 抽取（Bedrock 呼叫 #1）
    # ------------------------------------------------------------------
    def extract_claims_with_llm(
        self,
        docs: list[Document],
        log: "ExecutionLog | None" = None,
        *,
        mode: str | None = None,
        question: str | None = None,
    ) -> list[Claim]:
        """從多源 Document 用 LLM 抽出結構化主張。

        離線模式或未設模型時 fall back 回 regex extract_claims，確保測試/離線 demo 不變。
        線上模式：Bedrock 呼叫 #1，輸出 claim_type + direction；
                  fact 類只來自客觀來源（price/onchain/regulatory），事後過濾。

        `log`：可選的 `ExecutionLog`，真呼叫（非 fallback）成功後把 token 用量／
        估算成本記一筆 `llm.cost`（見 `ExecutionLog.record_llm_cost`）。

        `mode` / `question` 是五角度流程的實際語意分流上下文：兩者會被
        放入送往 Bedrock 的 user prompt，而不是僅作為外部 lineage metadata。
        未提供時保留既有單一路徑抽取行為。
        """
        # 延遲匯入：避免模組頂層循環依賴
        from .trust.scoring import Claim, extract_claims  # noqa: PLC0415

        self.last_claim_extraction_model_invoked = False
        self.last_claim_extraction_failed = False
        if self.offline or not self.config.model_id:
            # 離線降級：使用 regex 切句；claim_type/direction 保持預設值
            return extract_claims(docs)

        # 建立文件列表（帶 id 方便 LLM 標注溯源）
        doc_map: dict[str, Document] = {}
        lines: list[str] = []
        for d in docs:
            doc_map[d.id] = d
            # 截斷過長文本以控制 token 用量
            snippet = d.text[:300].replace("\n", " ")
            lines.append(f"[{d.id}] kind={d.kind} source={d.source}: {snippet}")

        doc_block = "\n".join(lines)
        system_prompt = (
            "你是金融資訊分析師。請嚴格依據提供的文件，不引入外部知識。"
        )
        analysis_context = claim_extraction_prompt_context(mode, question)
        user_prompt = (
            f"{analysis_context}"
            "從以下加密市場文件中，抽出每個獨立的「市場主張」。\n\n"
            f"文件列表：\n{doc_block}\n\n"
            "輸出 JSON array，每條格式：\n"
            '{"claim": "主張原文", "claim_type": "fact|inference|opinion", '
            '"direction": "bullish|bearish|neutral", "source_doc_id": "文件id"}\n\n'
            "規則：\n"
            "1. fact 類只能來自 kind=price/onchain/regulatory 的文件；"
            "   social/news 的主張若無客觀數據支撐，一律標 inference 或 opinion。\n"
            "2. 每條主張獨立可評估，不合併多個主張。\n"
            "3. 只輸出 JSON array，不要其他說明文字。"
        )

        try:
            result = self.complete(system=system_prompt, prompt=user_prompt)
            # A returned Bedrock result is the durable evidence that the actual
            # prompt was accepted; JSON parse fallback does not undo that call.
            self.last_claim_extraction_model_invoked = True
            if log is not None:
                # 真呼叫已成功取得 usage → 記一筆成本，不管後面 JSON 解析是否成功
                # （呼叫本身已發生、已有花費，parse 失敗只是降級 fallback，不代表沒呼叫）
                log.record_llm_cost(
                    result.model_id,
                    result.input_tokens,
                    result.output_tokens,
                    estimate_cost(result.model_id, result.input_tokens, result.output_tokens),
                )
            raw = result.text
            # 找到 JSON array（容錯：模型可能在 ``` 內）
            start = raw.find("[")
            end = raw.rfind("]") + 1
            if start == -1 or end == 0:
                raise ValueError("no JSON array in response")
            items: list[dict] = json.loads(raw[start:end])
        except Exception:
            # 解析失敗 → fallback regex，不崩潰；若連 usage 收據都未取得則標記不確定。
            self.last_claim_extraction_failed = not self.last_claim_extraction_model_invoked
            return extract_claims(docs)

        claims: list[Claim] = []
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            claim_text = str(item.get("claim", "")).strip()
            if not claim_text:
                continue
            claim_type = str(item.get("claim_type", "inference")).strip().lower()
            if claim_type not in {"fact", "inference", "opinion"}:
                claim_type = "inference"   # 非法值一律降為 inference(防 "fact " 繞過過濾)
            direction = str(item.get("direction", "neutral")).strip().lower()
            if direction not in {"bullish", "bearish", "neutral"}:
                direction = "neutral"
            src_doc_id = str(item.get("source_doc_id", "")).strip()

            # 來源對不上 → 跳過,不可掛到 docs[0](會把主張掛錯來源,污染信任分/溯源)
            doc = doc_map.get(src_doc_id)
            if doc is None:
                continue

            # 反作弊過濾：fact 只能來自客觀來源
            if claim_type == "fact" and doc.kind not in _OBJECTIVE_KINDS:
                claim_type = "inference"

            claims.append(Claim(
                id=f"{src_doc_id}#llm{i}",
                text=claim_text,
                doc=doc,
                claim_type=claim_type,
                direction=direction,
            ))

        # 若 LLM 什麼都沒抽到（空文件等），fallback regex
        return claims if claims else extract_claims(docs)
