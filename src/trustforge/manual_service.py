"""Provider-free manual evaluation; never imports the legacy application graph."""
from __future__ import annotations

from datetime import datetime, timezone
import math
from urllib.parse import urlsplit
from uuid import uuid4

from trustforge_core import (
    DEFAULT_HALF_LIVES,
    DEFAULT_SCORE_WEIGHTS,
    DEFAULT_SOURCE_REPUTATIONS,
    KERNEL_CONTRACT_VERSION,
    KernelClaim,
    KernelClaimResolution,
    KernelDocument,
    KernelInput,
    KernelRunResolution,
    canonical_source,
    run_kernel,
)
from ._version import VERSION

LIMITATIONS = [
    "Evidence and corroborating sources are supplied by the user, not independently verified.",
    "This is a deterministic trust heuristic, not fact verification or market prediction accuracy.",
    "LLM, automatic collection, background analysis and legacy workflows are disabled.",
]
KINDS = frozenset(kind for kind, _ in DEFAULT_SOURCE_REPUTATIONS)


def _source_identity(value: str) -> str:
    if value.lower().startswith(("https://", "http://")):
        try:
            value = urlsplit(value).hostname or value
        except ValueError:
            pass
    if value.lower().startswith("www."):
        value = value[4:]
    return canonical_source(value)


def _text(value: object, field: str, maximum: int, *, optional: bool = False) -> str:
    if type(value) is not str or len(value) > maximum or (not optional and not value.strip()):
        raise ValueError(f"{field} must be a string of 1–{maximum} characters")
    if any(ord(c) < 32 and c not in "\n\r\t" for c in value):
        raise ValueError(f"{field} contains unsupported control characters")
    return value.strip()


def _keys(value: object, allowed: set[str], field: str) -> dict:
    if type(value) is not dict or set(value) - allowed:
        raise ValueError(f"{field} contains unsupported fields")
    return value


def score_run(payload: object, *, now: float | None = None) -> dict:
    """Evaluate validated human-provided claims without I/O or persistence."""
    body = _keys(payload, {"coin", "query", "claims"}, "request")
    coin = _text(body.get("coin"), "coin", 12).upper()
    if coin not in {"BTC", "ETH", "SOL", "BNB", "XRP", "ARB"}:
        raise ValueError("unsupported coin")
    query = _text(body.get("query"), "query", 2000)
    claims = body.get("claims")
    if type(claims) is not list or not 1 <= len(claims) <= 20:
        raise ValueError("claims must contain 1–20 items")
    epoch = datetime.now(timezone.utc).timestamp() if now is None else now
    if type(epoch) not in {int, float} or not math.isfinite(epoch) or epoch < 0:
        raise ValueError("invalid evaluation time")
    created_at = datetime.fromtimestamp(epoch, timezone.utc).isoformat()
    run_id = str(uuid4())
    normalized = []
    kernel_claims = []
    claim_resolutions = []
    for index, raw in enumerate(claims):
        item = _keys(raw, {"text", "document", "independent_sources"}, "claim")
        text = _text(item.get("text"), "claim.text", 4000)
        doc = _keys(item.get("document"), {"kind", "source", "text", "timestamp", "url"}, "document")
        kind = _text(doc.get("kind"), "document.kind", 40)
        if kind not in KINDS:
            raise ValueError("unsupported document kind")
        source = _text(doc.get("source"), "document.source", 200)
        document_text = _text(doc.get("text"), "document.text", 8000)
        url = _text(doc.get("url", ""), "document.url", 2000, optional=True)
        if url:
            try:
                parsed = urlsplit(url)
                if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                    raise ValueError()
                parsed.port
            except ValueError:
                raise ValueError("document.url must be an HTTP(S) URL without credentials") from None
        timestamp = _text(doc.get("timestamp"), "document.timestamp", 40)
        try:
            moment = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if moment.tzinfo is None or moment.utcoffset() is None:
                raise ValueError()
            document_epoch = moment.timestamp()
            if document_epoch < 0 or document_epoch > epoch + 300:
                raise ValueError()
        except (ValueError, OverflowError, OSError):
            raise ValueError("document.timestamp must be a valid timezone-aware past time") from None
        sources = item.get("independent_sources", [])
        if type(sources) is not list or len(sources) > 10:
            raise ValueError("independent_sources must contain at most 10 sources")
        sources = list(dict.fromkeys(_source_identity(_text(s, "independent source", 200)) for s in sources))
        primary_ids = {_source_identity(source)}
        if url:
            primary_ids.add(_source_identity(url))
        sources = [s for s in sources if s and s not in primary_ids]
        # Human-supplied corroboration is disclosed, never inferred by an LLM.
        document = KernelDocument(f"{run_id}-d{index}", kind, source, document_text, document_epoch, url)
        claim = KernelClaim(f"{run_id}-c{index}", text, document)
        kernel_claims.append(claim)
        claim_resolutions.append(
            KernelClaimResolution(claim.id, independent_sources=tuple(sources))
        )
        normalized.append({"text": text, "document": {"kind": kind, "source": source, "text": document_text,
                           "timestamp": moment.astimezone(timezone.utc).isoformat(), "url": url},
                           "independent_sources": sources})
    output = run_kernel(KernelInput(
        claims=tuple(kernel_claims),
        pit_epoch=float(epoch),
        coin=coin,
        query=query,
        resolution=KernelRunResolution(
            claim_resolutions=tuple(claim_resolutions),
            score_weights=DEFAULT_SCORE_WEIGHTS,
            reputations=DEFAULT_SOURCE_REPUTATIONS,
            half_lives=DEFAULT_HALF_LIVES,
        ),
    ))
    results = [
        {"text": item.claim.text, "trust": item.trust, "components": dict(item.components),
         "manip_flags": list(item.manip_flags)}
        for item in output.scored_claims
    ]
    return {"run_id": run_id, "created_at": created_at, "mode": "manual_rules",
            "kernel_version": KERNEL_CONTRACT_VERSION, "service_version": VERSION,
            "scoring_policy": {"version": "manual-fixed-v1", "weights": dict(DEFAULT_SCORE_WEIGHTS),
                               "source_reputations": dict(DEFAULT_SOURCE_REPUTATIONS),
                               "half_lives_hours": dict(DEFAULT_HALF_LIVES)},
            "coin": coin, "query": query,
            "input": {"coin": coin, "query": query, "claims": normalized}, "claims": results,
            "persisted": False, "llm_used": False, "limitations": list(LIMITATIONS)}
