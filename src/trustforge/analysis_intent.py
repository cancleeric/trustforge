"""DB-free open-intent compiler and answer-coverage contracts.

The public question is compiled into typed operations.  LLM output is treated as
untrusted input: it may propose a plan, but this module's closed registry and
validation rules decide what can execute.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Callable, Iterable, Mapping
import re
import unicodedata


class IntentValidationError(ValueError):
    """The proposed intent cannot be executed safely or truthfully."""


@dataclass(frozen=True)
class Capability:
    name: str
    output: str
    allowed_targets: frozenset[str]
    min_targets: int = 0
    max_targets: int | None = None
    dependencies: tuple[str, ...] = ()
    requires_llm: bool = False
    incurs_external_cost: bool = False


CAPABILITY_REGISTRY: dict[str, Capability] = {
    "sentiment_analysis": Capability(
        name="sentiment_analysis",
        output="sentiment",
        allowed_targets=frozenset({"news", "social"}),
        min_targets=1,
        max_targets=1,
    ),
    "compare": Capability(
        name="compare",
        output="alignment",
        allowed_targets=frozenset({"news_sentiment", "social_sentiment", "asset"}),
        min_targets=2,
    ),
    "freshness_assessment": Capability(
        name="freshness_assessment",
        output="freshness",
        allowed_targets=frozenset({"news", "social", "price", "onchain", "regulatory"}),
        min_targets=1,
    ),
    "manipulation_risk": Capability(
        name="manipulation_risk",
        output="manipulation_risk",
        allowed_targets=frozenset({"news", "social"}),
        min_targets=1,
    ),
    "market_synthesis": Capability(
        name="market_synthesis",
        output="market_summary",
        allowed_targets=frozenset({"price", "onchain", "news", "social", "regulatory"}),
    ),
    "hypothesis_test": Capability(
        name="hypothesis_test",
        output="hypothesis_verdict",
        allowed_targets=frozenset({"evidence"}),
        min_targets=1,
    ),
    "asset_analysis": Capability(
        name="asset_analysis",
        output="asset_report",
        allowed_targets=frozenset({"asset"}),
        min_targets=1,
        max_targets=1,
    ),
    "comparison_synthesis": Capability(
        name="comparison_synthesis",
        output="comparison_summary",
        allowed_targets=frozenset({"asset_analysis_a", "asset_analysis_b"}),
        min_targets=2,
        max_targets=2,
    ),
}


@dataclass(frozen=True)
class IntentOperation:
    id: str
    type: str
    targets: tuple[str, ...]
    output: str
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True)
class AnalysisIntent:
    assets: tuple[str, ...]
    operations: tuple[IntentOperation, ...]
    deliverables: tuple[str, ...]
    time_window: str | None = None
    matched_official_template: str | None = None
    parse_confidence: float = 1.0
    parse_mode: str = "deterministic"
    unsupported_reasons: tuple[str, ...] = ()

    @property
    def supported(self) -> bool:
        return not self.unsupported_reasons

    def to_dict(self) -> dict:
        return asdict(self) | {"supported": self.supported}


@dataclass(frozen=True)
class CoverageItem:
    deliverable: str
    status: str
    reason: str = ""
    evidence_claim_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class AnswerCoverage:
    items: tuple[CoverageItem, ...]

    @property
    def status(self) -> str:
        statuses = {item.status for item in self.items}
        if statuses == {"answered"}:
            return "complete"
        if "failed" in statuses:
            return "failed"
        if "unsupported" in statuses:
            return "unsupported" if statuses == {"unsupported"} else "partial"
        return "partial"

    def to_dict(self) -> dict:
        return {"status": self.status, "items": [asdict(item) for item in self.items]}


_SAFE_ID = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_ASSET = re.compile(r"^[A-Z0-9]{2,12}$")
_VALID_COVERAGE_STATUSES = {"answered", "insufficient_data", "unsupported", "failed"}
_UPSTREAM_TARGET_PRODUCERS = {
    "news_sentiment": ("sentiment_analysis", "sentiment_news"),
    "social_sentiment": ("sentiment_analysis", "sentiment_social"),
    "asset_analysis_a": ("asset_analysis", "asset_report_a"),
    "asset_analysis_b": ("asset_analysis", "asset_report_b"),
}
_DUAL_ASSET_OPERATION_IDS = {
    "asset_analysis_a",
    "asset_analysis_b",
    "comparison_synthesis",
}
_DUAL_ASSET_TYPES = {"asset_analysis", "comparison_synthesis"}
_DUAL_ASSET_DELIVERABLES = ("asset_report_a", "asset_report_b", "comparison_summary")


def _contains_dual_asset_plan(operations: tuple[IntentOperation, ...]) -> bool:
    return any(
        operation.id in _DUAL_ASSET_OPERATION_IDS or operation.type in _DUAL_ASSET_TYPES
        for operation in operations
    )


def validate_intent(intent: AnalysisIntent) -> AnalysisIntent:
    if not intent.assets or any(not _ASSET.fullmatch(asset) for asset in intent.assets):
        raise IntentValidationError("assets must contain canonical uppercase symbols")
    if not intent.operations:
        raise IntentValidationError("operations must not be empty")
    if not intent.deliverables or len(set(intent.deliverables)) != len(intent.deliverables):
        raise IntentValidationError("deliverables must be non-empty and unique")
    if not 0.0 <= intent.parse_confidence <= 1.0:
        raise IntentValidationError("parse_confidence must be between 0 and 1")

    seen: set[str] = set()
    seen_operations: dict[str, IntentOperation] = {}
    outputs: set[str] = set()
    for operation in intent.operations:
        if not _SAFE_ID.fullmatch(operation.id) or operation.id in seen:
            raise IntentValidationError(f"invalid or duplicate operation id: {operation.id!r}")
        capability = CAPABILITY_REGISTRY.get(operation.type)
        if capability is None:
            raise IntentValidationError(f"unknown capability: {operation.type!r}")
        if not _SAFE_ID.fullmatch(operation.output):
            raise IntentValidationError(f"operation {operation.id!r} has an invalid output")
        if operation.output != capability.output and not operation.output.startswith(
            capability.output + "_"
        ):
            raise IntentValidationError(
                f"operation {operation.id!r} output is not owned by {operation.type!r}"
            )
        targets = set(operation.targets)
        if len(targets) != len(operation.targets):
            raise IntentValidationError(f"operation {operation.id!r} has duplicate targets")
        if not targets.issubset(capability.allowed_targets):
            raise IntentValidationError(
                f"operation {operation.id!r} contains unsupported targets"
            )
        for target in targets.intersection(_UPSTREAM_TARGET_PRODUCERS):
            expected_type, expected_output = _UPSTREAM_TARGET_PRODUCERS[target]
            producer = seen_operations.get(target)
            if producer is None:
                raise IntentValidationError(
                    f"operation {operation.id!r} has unbound upstream targets"
                )
            if producer.type != expected_type or producer.output != expected_output:
                raise IntentValidationError(
                    f"operation {operation.id!r} has spoofed upstream targets"
                )
        if len(operation.targets) < capability.min_targets:
            raise IntentValidationError(f"operation {operation.id!r} has too few targets")
        if capability.max_targets is not None and len(operation.targets) > capability.max_targets:
            raise IntentValidationError(f"operation {operation.id!r} has too many targets")
        if any(dependency not in seen for dependency in operation.depends_on):
            raise IntentValidationError(
                f"operation {operation.id!r} has an unknown or forward dependency"
            )
        seen.add(operation.id)
        seen_operations[operation.id] = operation
        outputs.add(operation.output)

    if _contains_dual_asset_plan(intent.operations):
        expected_operations = (
            IntentOperation(
                "asset_analysis_a",
                "asset_analysis",
                ("asset",),
                "asset_report_a",
            ),
            IntentOperation(
                "asset_analysis_b",
                "asset_analysis",
                ("asset",),
                "asset_report_b",
            ),
            IntentOperation(
                "comparison_synthesis",
                "comparison_synthesis",
                ("asset_analysis_a", "asset_analysis_b"),
                "comparison_summary",
                ("asset_analysis_a", "asset_analysis_b"),
            ),
        )
        if (
            len(intent.assets) != 2
            or intent.operations != expected_operations
            or intent.deliverables != _DUAL_ASSET_DELIVERABLES
        ):
            raise IntentValidationError(
                "dual asset comparison requires the authorized two-asset plan"
            )

    if not set(intent.deliverables).issubset(outputs):
        raise IntentValidationError("every deliverable must be produced by the operation plan")
    return intent


def evaluate_answer_coverage(
    intent: AnalysisIntent,
    results: Mapping[str, Mapping[str, object]],
) -> AnswerCoverage:
    """Evaluate requested outputs without turning missing data into fake success."""
    items: list[CoverageItem] = []
    for deliverable in intent.deliverables:
        result = results.get(deliverable)
        if result is None:
            items.append(CoverageItem(deliverable, "failed", "missing_result"))
            continue
        status = result.get("status")
        if status not in _VALID_COVERAGE_STATUSES:
            items.append(CoverageItem(deliverable, "failed", "invalid_result_status"))
            continue
        claim_ids = result.get("evidence_claim_ids", ())
        if not isinstance(claim_ids, (list, tuple)) or any(
            not isinstance(value, str) for value in claim_ids
        ):
            items.append(CoverageItem(deliverable, "failed", "invalid_evidence_binding"))
            continue
        if status == "answered" and not claim_ids:
            items.append(CoverageItem(deliverable, "failed", "answered_without_evidence"))
            continue
        items.append(
            CoverageItem(
                deliverable=deliverable,
                status=str(status),
                reason=str(result.get("reason", "")),
                evidence_claim_ids=tuple(claim_ids),
            )
        )
    return AnswerCoverage(tuple(items))


IntentParser = Callable[[str, tuple[str, ...]], Mapping[str, object]]


def _news_social_intent(
    assets: tuple[str, ...],
    *,
    include_freshness: bool,
    include_manipulation_risk: bool,
    parse_mode: str,
) -> AnalysisIntent:
    operations: list[IntentOperation] = [
        IntentOperation("news_sentiment", "sentiment_analysis", ("news",), "sentiment_news"),
        IntentOperation("social_sentiment", "sentiment_analysis", ("social",), "sentiment_social"),
        IntentOperation(
            "sentiment_alignment",
            "compare",
            ("news_sentiment", "social_sentiment"),
            "alignment",
            ("news_sentiment", "social_sentiment"),
        ),
    ]
    deliverables = ["sentiment_news", "sentiment_social", "alignment"]
    if include_freshness:
        operations.append(IntentOperation(
            "source_freshness",
            "freshness_assessment",
            ("news", "social"),
            "freshness",
        ))
        deliverables.append("freshness")
    if include_manipulation_risk:
        operations.append(IntentOperation(
            "source_manipulation_risk",
            "manipulation_risk",
            ("news", "social"),
            "manipulation_risk",
        ))
        deliverables.append("manipulation_risk")
    return AnalysisIntent(
        assets=assets,
        operations=tuple(operations),
        deliverables=tuple(deliverables),
        matched_official_template="multi_source",
        parse_confidence=0.98,
        parse_mode=parse_mode,
    )


def _dual_asset_comparison_intent(
    assets: tuple[str, str],
    *,
    parse_mode: str,
) -> AnalysisIntent:
    return AnalysisIntent(
        assets=assets,
        operations=(
            IntentOperation(
                "asset_analysis_a",
                "asset_analysis",
                ("asset",),
                "asset_report_a",
            ),
            IntentOperation(
                "asset_analysis_b",
                "asset_analysis",
                ("asset",),
                "asset_report_b",
            ),
            IntentOperation(
                "comparison_synthesis",
                "comparison_synthesis",
                ("asset_analysis_a", "asset_analysis_b"),
                "comparison_summary",
                ("asset_analysis_a", "asset_analysis_b"),
            ),
        ),
        deliverables=("asset_report_a", "asset_report_b", "comparison_summary"),
        matched_official_template="dual_asset_comparison",
        parse_confidence=0.96,
        parse_mode=parse_mode,
    )


_COMPARISON_CJK_WORDS = (
    "比對", "比对", "比較", "比较", "對比", "对比", "對照", "对照",
    "是否一致", "差異", "差异", "背離", "背离",
)
_COMPARISON_EN_RE = re.compile(
    r"(?<![a-z0-9])(?:compare|compares|compared|comparison|versus|vs)(?![a-z0-9])"
)
_COMPARISON_NEGATIONS = (
    "不要比", "別比", "别比", "不用比", "不需比", "無需比", "无需比", "毋須比", "毋须比",
    "不要對", "不要对", "別對", "别对", "請勿", "请勿", "禁止比", "禁止對", "禁止对",
    "不可比", "不可對", "不可对", "不准比", "不准對", "不准对",
    "do not compare", "don't compare", "dont compare", "can't compare", "cant compare",
    "no need to compare", "never",
)
_COMPARISON_NEGATION_RE = re.compile(
    r"(?:請不要|请不要|不要|請勿|请勿|別|别|請別|请别|勿|不|不能|不想|無法|无法|難以|难以|不可|不准|禁止|不用|不需|無需|无需)"
    r"\s*(?:(?:比較|比较|比對|比对|對比|对比|對照|对照)|compare\b)"
)
_COMPARISON_ADVERB_RE = re.compile(r"比[較较](?:看好|偏好|適合|适合|喜歡|喜欢|傾向|倾向|像|接近)")
_EXPLICIT_COMPARE_REQUEST_RE = re.compile(r"(?:請|请|幫我|帮我|請問|请问|please)\s*(?:對|对)?\s*(?:比|對照|对照)")
_COMPARISON_META_RE = re.compile(
    r"(?:為什麼|为什么|為何|为何)[^。？?，,；;：:]*(?:比|對照|对照|對比|对比|差異|差异|背離|背离)"
    r"|(?:這句話|这句话|是什麼意思|是什么意思)|what does .*\bmean\b|why .*\bcompare\b"
)
_NEWS_TOKENS = ("新聞", "新闻", "消息", "news")
_SOCIAL_TOKENS = ("社群", "社交", "社区", "social", "sentiment", "情緒", "情绪", "輿情", "舆情")
_MARKET_TARGET_TOKENS: dict[str, tuple[str, ...]] = {
    "price": (
        "價格", "价格", "幣價", "币价", "走勢", "走势", "漲跌", "涨跌", "市值",
        "技術面", "技术面", "基本面", "market cap", "valuation", "returns", "price",
        "技術分析", "技术分析", "報價", "报价", "chart", "波動率", "波动率", "volatility",
        "供應量", "供应量", "supply",
    ),
    "onchain": ("鏈上", "链上", "on-chain", "on chain", "onchain"),
    "news": (*_NEWS_TOKENS, "資訊", "资讯"),
    "social": (*_SOCIAL_TOKENS, "討論熱度", "讨论热度", "輿論", "舆论"),
    "regulatory": ("監管", "监管", "regulatory", "合規", "合规", "compliance", "法規", "法规"),
}
# Non-market-target modifiers that still disqualify the formal dual-asset plan.
_DUAL_ASSET_EXCLUSION_TOKENS = (
    "操弄", "操縱", "操纵", "水軍", "水军", "造假", "manipulation",
    "時效", "时效", "新鮮", "新鲜", "資料年齡", "资料年龄", "freshness", "recency",
    "風險", "风险", "risk",
)
_CJK_SPACE_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")
_UNICODE_PUNCT_TABLE = str.maketrans({"\u2010": "-", "\u2011": "-", "\u2013": "-", "\u2014": "-", "’": "'", "‘": "'"})


def _normalize_question(question: str) -> str:
    stripped = "".join(ch for ch in unicodedata.normalize("NFKC", question) if unicodedata.category(ch) != "Cf")
    normalized = _CJK_SPACE_RE.sub("", re.sub(r"\s+", " ", stripped.translate(_UNICODE_PUNCT_TABLE)))
    for pattern, replacement in (
        (r"比\s*較", "比較"), (r"比\s*较", "比较"),
        (r"對\s*比", "對比"), (r"对\s*比", "对比"),
        (r"對\s*照", "對照"), (r"对\s*照", "对照"),
    ):
        normalized = re.sub(pattern, replacement, normalized)
    return normalized


def _has_comparison_request(lowered: str) -> bool:
    if any(word in lowered for word in _COMPARISON_CJK_WORDS):
        return True
    return _COMPARISON_EN_RE.search(lowered) is not None


def _is_negated_or_meta_comparison(lowered: str) -> bool:
    if (
        any(token in lowered for token in _COMPARISON_NEGATIONS)
        or _COMPARISON_NEGATION_RE.search(lowered)
        or _COMPARISON_ADVERB_RE.search(lowered)
    ):
        return True
    if _EXPLICIT_COMPARE_REQUEST_RE.search(lowered):
        return False
    return _COMPARISON_META_RE.search(lowered) is not None


def _is_dual_asset_comparison_request(question: str, lowered: str) -> bool:
    """Whether the question asks for an affirmative formal two-asset comparison (#1406)."""
    del question
    return _has_comparison_request(lowered) and not _is_negated_or_meta_comparison(lowered)


def _has_dual_asset_exclusion(lowered: str) -> bool:
    return any(token in lowered for token in _DUAL_ASSET_EXCLUSION_TOKENS)


def _extract_market_targets(lowered: str) -> tuple[str, ...]:
    return tuple(
        target
        for target, tokens in _MARKET_TARGET_TOKENS.items()
        if any(token in lowered for token in tokens)
    )


def deterministic_compile(question: str, assets: Iterable[str]) -> AnalysisIntent:
    """Fail-safe parser for known compositional structures; never calls an LLM."""
    canonical_assets = tuple(dict.fromkeys(asset.strip().upper() for asset in assets if asset.strip()))
    normalized = _normalize_question(question)
    lowered = normalized.casefold()
    has_news = any(token in lowered for token in _NEWS_TOKENS)
    has_social = any(token in lowered for token in _SOCIAL_TOKENS)
    has_comparison = _has_comparison_request(lowered)
    targets = _extract_market_targets(lowered)
    if (
        len(canonical_assets) == 2
        and has_comparison
        and _is_dual_asset_comparison_request(normalized, lowered)
        and not targets
        and not _has_dual_asset_exclusion(lowered)
        and not (has_news and has_social)
    ):
        return validate_intent(
            _dual_asset_comparison_intent(canonical_assets, parse_mode="deterministic")
        )
    if has_news and has_social and has_comparison and not _is_negated_or_meta_comparison(lowered):
        freshness_words = ("時效", "时效", "新鮮", "新鲜", "最新", "資料年齡", "资料年龄", "freshness", "recency")
        manipulation_words = ("操弄", "操縱", "操纵", "水軍", "水军", "造假", "manipulation")
        return validate_intent(
            _news_social_intent(
                canonical_assets,
                include_freshness=any(word in lowered for word in freshness_words),
                include_manipulation_risk=any(
                    word in lowered for word in manipulation_words
                ),
                parse_mode="deterministic",
            )
        )

    if any(word in normalized for word in ("假設", "假设", "觀點", "观点", "支持與反對", "支持与反对", "維持盤整", "维持盘整")):
        intent = AnalysisIntent(
            assets=canonical_assets,
            operations=(
                IntentOperation("hypothesis", "hypothesis_test", ("evidence",), "hypothesis_verdict"),
            ),
            deliverables=("hypothesis_verdict",),
            matched_official_template="hypothesis",
            parse_confidence=0.85,
        )
        return validate_intent(intent)

    intent = AnalysisIntent(
        assets=canonical_assets,
        operations=(
            IntentOperation("market", "market_synthesis", targets, "market_summary"),
        ),
        deliverables=("market_summary",),
        matched_official_template="multi_source" if targets else None,
        parse_confidence=0.7 if targets else 0.45,
    )
    return validate_intent(intent)


def compile_analysis_intent(
    question: str,
    assets: Iterable[str],
    *,
    llm_parser: IntentParser | None = None,
) -> AnalysisIntent:
    """Compile with an optional untrusted LLM parser and deterministic fallback.

    Phase A intentionally does not ship a production Bedrock implementation.
    Callers may inject a parser; malformed/unsafe output falls back rather than
    gaining execution authority.
    """
    canonical_assets = tuple(dict.fromkeys(asset.strip().upper() for asset in assets if asset.strip()))
    if llm_parser is None:
        return deterministic_compile(question, canonical_assets)
    try:
        proposed = llm_parser(question, canonical_assets)
        operations = tuple(
            IntentOperation(
                id=str(item["id"]),
                type=str(item["type"]),
                targets=tuple(str(target) for target in item.get("targets", ())),
                output=str(item["output"]),
                depends_on=tuple(str(dep) for dep in item.get("depends_on", ())),
            )
            for item in proposed["operations"]
        )
        intent = AnalysisIntent(
            assets=tuple(str(asset).upper() for asset in proposed.get("assets", canonical_assets)),
            operations=operations,
            deliverables=tuple(str(item) for item in proposed["deliverables"]),
            time_window=(str(proposed["time_window"]) if proposed.get("time_window") else None),
            matched_official_template=(
                str(proposed["matched_official_template"])
                if proposed.get("matched_official_template")
                else None
            ),
            parse_confidence=float(proposed.get("parse_confidence", 0.5)),
            parse_mode="llm",
        )
        if intent.assets != canonical_assets:
            raise IntentValidationError("LLM parser cannot replace caller-authorized assets")
        if _contains_dual_asset_plan(intent.operations):
            lowered = _normalize_question(question).casefold()
            has_news = any(token in lowered for token in _NEWS_TOKENS)
            has_social = any(token in lowered for token in _SOCIAL_TOKENS)
            if (
                len(canonical_assets) != 2
                or not _is_dual_asset_comparison_request(question, lowered)
                or _extract_market_targets(lowered)
                or _has_dual_asset_exclusion(lowered)
                or (has_news and has_social)
            ):
                raise IntentValidationError(
                    "LLM dual asset comparison requires an eligible two-asset comparison request"
                )
        return validate_intent(intent)
    except (IntentValidationError, KeyError, TypeError, ValueError, OverflowError):
        fallback = deterministic_compile(question, canonical_assets)
        return AnalysisIntent(**{**fallback.__dict__, "parse_mode": "deterministic_fallback"})
