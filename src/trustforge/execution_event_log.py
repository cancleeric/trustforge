"""TrustForge execution event log compatibility & Hermes public projection.

Generic run/event/step records, JSONL serialization, and secret redaction live in
``agent_platform_kit.events`` (re-exported here for backward compatibility).
The Hermes workflow node mapping (``execlog.py``) and the curated public payload
allowlist below remain in the application layer (#1447).
"""
from __future__ import annotations

import re
from typing import Any, Mapping

from agent_platform_kit.events import (
    REDACTED,
    EventProjector,
    ExecutionEventLog,
    ExecutionEventRecord,
    ExecutionRunRecord,
    ExecutionStepRecord,
    _SECRET_KEY_MARKERS,
    record_to_dict,
    redact_secrets,
    serialize_legacy_jsonl,
)

__all__ = [
    "REDACTED",
    "EventProjector",
    "ExecutionEventLog",
    "ExecutionEventRecord",
    "ExecutionRunRecord",
    "ExecutionStepRecord",
    "HermesEventProjector",
    "PUBLIC_EVENT_FIELDS",
    "record_to_dict",
    "redact_secrets",
    "serialize_legacy_jsonl",
    "to_public_event_dict",
    "to_public_events",
]


# ── Public execution-log allowlist (deny-by-default) ───────────────────────
# #943：對外公開的 payload 一律只投影下列欄位。``params`` 整包預設不公開——只
# 透過 :func:`_public_params` 投影**列舉的公開子鍵**（hermes workflow context +
# ingestion.source 來源摘要）；其餘 params 子鍵（含 url ``?token=``、api_key、
# wallet、未列舉欄位、free-text summary 內誤帶的 secret）一律丟棄。**allowlist
# 才是主防線**；下方 :func:`_scrub_summary` 與既有 :func:`redact_secrets` 僅作
# 第二層 defense-in-depth，絕不能用來取代 allowlist。
PUBLIC_EVENT_FIELDS = frozenset(
    {"ts", "elapsed_sec", "tool", "summary", "step", "node_id", "cost"}
)

# #943 curated params sub-allowlist（deny-by-default 投影）。前端 HermesExecutionPanel /
# AnalyzePage 讀取的公開欄位才列舉；其餘 params 子鍵一律不公開。
_PUBLIC_HERMES_KEYS = frozenset(
    {"node_id", "node_label", "node_order", "status", "run_id", "agent"}
)
_PUBLIC_INGESTION_SOURCE_KEYS = frozenset(
    {"source", "kind", "coin", "duration_ms", "document_count", "outcome", "data_mode"}
)


def _public_params(event: Mapping[str, Any]) -> dict[str, Any]:
    """把 event 的 ``params`` 投影成**只含列舉公開子鍵**的 dict（deny-by-default）。

    - ``params.hermes``：**每個 event 都投影**——前端 HermesExecutionPanel 無條件讀
      ``event.params.hermes``，缺鍵會 throw（legacy 快照 reproject 路徑特別易踩），
      故 hermes 缺/非 dict 時投影成 ``{}`` 而非省略。只保留 :data:`_PUBLIC_HERMES_KEYS`
      中的鍵。
    - ``tool == "ingestion.source"``：額外投影 :data:`_PUBLIC_INGESTION_SOURCE_KEYS`
      中存在於 params 的鍵（前端來源摘要表讀取）。
    - 其餘 params 子鍵（api_key/url/wallet/未列舉鍵…）一律不公開。
    恆回傳含 ``hermes`` 的 dict（呼叫端不再判空），確保公開 payload 的
    ``event.params.hermes`` 永遠安全可讀。
    """
    params = event.get("params")
    hermes = params.get("hermes") if isinstance(params, Mapping) else None
    out: dict[str, Any] = {
        "hermes": {
            k: hermes[k]
            for k in _PUBLIC_HERMES_KEYS
            if isinstance(hermes, dict) and k in hermes
        }
    }
    if event.get("tool") == "ingestion.source" and isinstance(params, Mapping):
        for k in _PUBLIC_INGESTION_SOURCE_KEYS:
            if k in params:
                out[k] = params[k]
    return out

# Defense-in-depth：對投影後的 ``summary`` 字串做 value scrub，把 token-like 明顯
# secret 形樣換成 [REDACTED]。**主防線是上方 allowlist（直接丟棄 params）；這組
# pattern 只堵 ``summary`` 本身誤帶 secret 的邊角。**
# colon-form ``key: value`` scrub 的 key 名集合：對齊 :data:`_SECRET_KEY_MARKERS`
# （api_key/apikey/auth/authorization/credential/password/secret/token 全數納入），
# 並補 passwd/access_token/key 等常見短別名以與上方 URL query-param scrub 覆蓋面
# 一致——避免 ``token: SECRET`` / ``auth: SECRET`` 等 colon 形樣原樣外露。
_COLON_SECRET_KEY_ALT = "|".join(
    _SECRET_KEY_MARKERS + ("passwd", "pw", "access_token", "key")
)
# Match the same marker semantics inside composite names that ``_is_secret_key``
# recognises (for example ``client_secret`` and ``refresh-token``).  Components
# must be separator-delimited so innocent names such as ``monkey`` do not match
# the short ``key`` marker.
_STRUCTURED_SECRET_KEY = (
    rf"(?:[A-Za-z0-9]+[._-])*(?:{_COLON_SECRET_KEY_ALT})"
    r"(?:[._-][A-Za-z0-9]+)*"
)
# OAuth ``code`` is sensitive only as the exact URL parameter name.  Letting it
# participate in composite expansion would incorrectly redact ordinary
# ``status_code`` / ``country_code`` diagnostics.
_URL_STRUCTURED_SECRET_KEY = rf"(?:code|{_STRUCTURED_SECRET_KEY})"
_TOKEN_LIKE_PATTERNS = (
    # URL query param：?token=... / &api_key=... / ?access_token=... —— 保留前綴只遮值。
    re.compile(
        rf"([?&]{_URL_STRUCTURED_SECRET_KEY}=)[^&#\s]+",
        re.IGNORECASE,
    ),
    # ``bearer <token>``
    re.compile(r"(bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE),
    # header / ``key: value``：authorization: ... / password: ... / token: ... ——
    # key 名集合對齊 _SECRET_KEY_MARKERS（經 _COLON_SECRET_KEY_ALT 展開）。
    re.compile(
        rf"({_STRUCTURED_SECRET_KEY}:\s*)[^\s,;]+",
        re.IGNORECASE,
    ),
    # Assignment form outside URL query strings: ``key=value`` / ``pw='value'``.
    # Requiring a recognised secret marker avoids redacting ordinary ``name=value``
    # diagnostics.  URL query forms are handled by the first pattern above.
    re.compile(
        rf"((?<![?&A-Za-z0-9_]){_STRUCTURED_SECRET_KEY}\s*=\s*)"
        r'(?:"(?:\\[^\r\n]|[^"\\\r\n])*"|'
        r"'(?:\\[^\r\n]|[^'\\\r\n])*'|[^\s,;]+)",
        re.IGNORECASE,
    ),
    # Standard padded base64 blobs (minimum 16 encoded characters).  Padding is
    # required deliberately so ordinary identifiers/prose are not over-redacted.
    re.compile(
        r"(?<![A-Za-z0-9+/])(?:[A-Za-z0-9+/]{4}){3,}"
        r"(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)"
        r"(?![A-Za-z0-9+/=])"
    ),
    # 長 hex（≥32）：JWT segment / SHA256 / API key hex。
    re.compile(r"\b[0-9a-fA-F]{32,}\b"),
)


def _scrub_summary(summary: Any) -> Any:
    """Defense-in-depth：把 ``summary`` 字串中的 token-like 值換成 [REDACTED]。

    **主防線是 :data:`PUBLIC_EVENT_FIELDS` allowlist**（透過 :func:`_public_params`
    直接丟棄未列舉的 ``params`` 子鍵，包含 api_key/url/wallet 等敏感值）；本函式僅是
    第二層 defense-in-depth，處理 ``summary`` 本身誤帶 secret 的邊角，**絕不能取代
    allowlist**。

    覆蓋的形樣見 :data:`_TOKEN_LIKE_PATTERNS`：URL ``?token=``、``bearer``、
    ``key: value`` colon-form、secret-marker ``key=value`` assignment、標準 padded
    base64，以及 ≥32 long-hex。短 hex 若位於 secret-marker assignment 中，也會由
    assignment 規則遮蔽；無 marker 的任意 free text 仍不可能由 regex 完整辨識。

    非 str 輸入原樣回傳（投影層不對型別做強轉）。
    """
    if not isinstance(summary, str):
        return summary
    for pattern in _TOKEN_LIKE_PATTERNS:
        summary = pattern.sub(
            lambda m: (m.group(1) if m.lastindex else "") + REDACTED, summary
        )
    return summary


class HermesEventProjector:
    """Application-owned public projector for Hermes workflow execution events."""

    def project(self, event: Mapping[str, Any]) -> dict[str, Any]:
        public = {key: event[key] for key in PUBLIC_EVENT_FIELDS if key in event}
        if "summary" in public:
            public["summary"] = _scrub_summary(public["summary"])
        public["params"] = _public_params(event)
        return redact_secrets(public)


_DEFAULT_PROJECTOR = HermesEventProjector()


def to_public_event_dict(event: dict) -> dict:
    """把單一原始 event 投影成**只含公開欄位**的 dict（deny-by-default）。

    委派給 :class:`HermesEventProjector`：只投影 :data:`PUBLIC_EVENT_FIELDS`
    中**存在**的鍵（缺的不補）；``params`` 只透過 :func:`_public_params` 投影列舉的
    公開子鍵（hermes + ingestion.source 摘要），其餘一律丟棄。
    """
    return _DEFAULT_PROJECTOR.project(event)


def to_public_events(events: list[dict]) -> list[dict]:
    """批量 :func:`to_public_event_dict`，供公開 payload 統一套用。"""
    return [_DEFAULT_PROJECTOR.project(event) for event in events]
