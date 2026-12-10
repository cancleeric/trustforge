from datetime import date, datetime
import html
from pathlib import Path
import re
import time
import unicodedata

import pytest


ROOT = Path(__file__).resolve().parents[1]
AIMS_ROOT = ROOT / "docs" / "aims"


READINESS_DOCS = [
    AIMS_ROOT / "05-support" / "competency-and-training-register.md",
    AIMS_ROOT / "05-support" / "document-and-communication-control.md",
    AIMS_ROOT / "05-support" / "document-lifecycle-trace.md",
    AIMS_ROOT / "06-lifecycle" / "lifecycle-control-matrix.md",
    AIMS_ROOT / "07-suppliers" / "supplier-and-source-cards.md",
    AIMS_ROOT / "03-risk" / "risk-methodology-and-register.md",
    AIMS_ROOT / "08-measurement" / "kpi-and-monitoring-register.md",
    AIMS_ROOT / "09-audit" / "audit-programme-and-report.md",
    AIMS_ROOT / "10-capa" / "capa-and-management-review.md",
    AIMS_ROOT / "soa" / "statement-of-applicability.md",
]


# ── 1. Shared deterministic preprocessing ──────────────────────────────────

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_UNICODE_DASHES = str.maketrans({ch: "-" for ch in "\u2010\u2011\u2012\u2013\u2014\u2212"})
# Attribute body excludes '<' and is length-capped so unclosed tags cannot scan
# to end-of-string repeatedly (no O(N^2) on '<a href=...' floods).
_INLINE_TAG_RE = re.compile(r"</?[a-zA-Z][a-zA-Z0-9-]*(?:\s+[^<>]{0,500})?/?>")
_KNOWN_HYPHENATED_CLAIM_RE = re.compile(r"\b(?:certi-fied|com-pliant|confor-mant|confor-mity)\b", re.IGNORECASE)
_HYPHEN_LINEBREAK_RE = re.compile(r"([A-Za-z])-\n([A-Za-z])")


def _preprocess(text: str) -> str:
    """Normalize raw Markdown before any guard runs (linear-time passes).

    Strips HTML comments, decodes entities, applies NFKC, maps Unicode dashes
    to ASCII '-', removes every Unicode format character (Cf: zero-width,
    BOM, word joiner, bidi controls), strips inline HTML tags (<span>, <wbr>,
    etc.), rejoins known same-line hyphen splits and line-end hyphen breaks.
    """
    text = _HTML_COMMENT_RE.sub("", text)
    text = html.unescape(text)
    text = unicodedata.normalize("NFKC", text)
    text = _HTML_COMMENT_RE.sub("", text)
    text = text.translate(_UNICODE_DASHES)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    text = _INLINE_TAG_RE.sub("", text)
    text = _KNOWN_HYPHENATED_CLAIM_RE.sub(lambda m: m.group(0).replace("-", ""), text)
    return _HYPHEN_LINEBREAK_RE.sub(r"\1\2", text)


# ── 2. Header metadata: closed keys, no full-text fallback ─────────────────

_TABLE_SEPARATOR_RE = re.compile(r"\|(?:\s*:?-+:?\s*\|)+")
_STATUS_KEYS = ("version/status", "版本/狀態")
_APPROVAL_KEYS = ("approval record/effective date", "核准紀錄/生效日")
_NON_POSITIVE_STATUS_RE = re.compile(r"\bnon[- ]+(?:approved|effective)\b", re.IGNORECASE)
_APPROVED_STATUS_RE = re.compile(r"\b(?:approved|effective)\b", re.IGNORECASE)
_DRAFT_STATUS_RE = re.compile(r"\bdraft\b", re.IGNORECASE)
_UNAPPROVED_STATUS_RE = re.compile(r"\bunapproved\b", re.IGNORECASE)
_PLACEHOLDER_RE = re.compile(
    r"\b(?:pending|not[- _]applicable|n/?a|tbd|todo|tbc|unapproved|draft|non-effective"
    r"|revoked|withdrawn|superseded|rejected|not\s+(?:an?|the)\b|never\s+a\b"
    r"|awaiting\s+merge|placeholder)\b"
    r"|未核准|待定|待補|不適用",
    re.IGNORECASE,
)
# The numbered PR reference must anchor at the very start of the field.
_PR_REF_RE = re.compile(
    r"^\s*(?:PR\s+#([1-9]\d*)\b|https?://github\.com/[^\s]+/pull/([1-9]\d*)\b)"
)
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_GUARDRAIL_HEADING_RE = re.compile(r"(?m)^##\s+External Claims Guardrail\s*$")


def _normalize_key(raw: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\s*/\s*", "/", raw.strip().lower())).strip()


def _header_fields(text: str) -> dict[str, str]:
    """Parse only the leading metadata table; reject frontmatter and duplicates.

    Skips leading blank lines and `#` headings, rejects YAML frontmatter,
    reads the first contiguous table block, and stops at the first non-table
    line or a repeated table header so appendix tables cannot override status.
    """
    fields: dict[str, str] = {}
    in_table = False
    header_seen = False
    for raw in text.splitlines():
        line = raw.strip()
        if not in_table:
            if not line or line.startswith("#"):
                continue
            if line.startswith("---"):
                raise AssertionError("YAML frontmatter is not allowed in AIMS readiness docs")
            if not line.startswith("|"):
                break
            in_table = True
        if not line.startswith("|"):
            break
        if _TABLE_SEPARATOR_RE.fullmatch(line):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) == 2 and cells[0].lower() in {"field", "欄位"} and cells[1].lower() in {"value", "值"}:
            if header_seen:
                break
            header_seen = True
            continue
        assert len(cells) == 2, f"malformed metadata row: {line}"
        key = _normalize_key(cells[0])
        assert key and key not in fields, f"duplicate or empty metadata key: {key!r}"
        fields[key] = cells[1]
    return fields


def _require_field(fields: dict[str, str], keys: tuple[str, ...], doc: Path) -> str:
    for key in keys:
        if key in fields:
            return fields[key]
    raise AssertionError((doc, "missing required metadata key", keys))


def _validate_approved_header(doc: Path, fields: dict[str, str]) -> None:
    approval = _require_field(fields, _APPROVAL_KEYS, doc)
    assert _PR_REF_RE.match(approval), (doc, "missing leading numbered PR reference", approval)
    assert not _PLACEHOLDER_RE.search(approval), (doc, "placeholder in approval record", approval)
    dates = _ISO_DATE_RE.findall(approval)
    assert dates, (doc, "missing effective date", approval)
    today = date.today()
    for raw_date in dates:
        try:
            parsed = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError as exc:
            raise AssertionError((doc, "invalid calendar date", raw_date)) from exc
        assert parsed <= today, (doc, "effective date in the future", raw_date)


def _check_readiness_doc(doc: Path, raw_text: str) -> None:
    text = _preprocess(raw_text)
    fields = _header_fields(text)
    status = _require_field(fields, _STATUS_KEYS, doc)
    _require_field(fields, _APPROVAL_KEYS, doc)
    status_norm = re.sub(r"\s+", " ", status.strip().lower())
    positive_probe = _NON_POSITIVE_STATUS_RE.sub("", status_norm)
    if _APPROVED_STATUS_RE.search(positive_probe):
        assert not _PLACEHOLDER_RE.search(status_norm), (doc, "contradictory status", status)
        _validate_approved_header(doc, fields)
        lowered = text.lower()
        assert (
            "does not certify" in lowered
            or "不構成認證" in text
            or "不代表認證" in text
        ), doc
        assert _GUARDRAIL_HEADING_RE.search(text) or "對外聲明" in text, doc
        return
    assert _DRAFT_STATUS_RE.search(status_norm) and (
        _UNAPPROVED_STATUS_RE.search(status_norm) or "未核准" in status_norm
    ), (doc, "status cell must be explicitly draft and unapproved", status)


# ── 3. Minimal semantic units: predicative claims vs noun mentions ─────────

# All claim patterns are linear-time (bounded {0,2} intermediates, no nested
# quantifiers over nullable separators). Bare nouns such as "conformity
# statement", "Compliance Counsel", or "compliance owner" never match.
_DIRECT_CLAIM_RE = re.compile(
    r"\b(?:certified|compliant|conformant|conform(?:s|ing)?\b(?:\s+[a-z]+){0,2}\s+(?:to|with)"
    r"|compl(?:y|ies|ying)\b(?:\s+[a-z]+){0,2}\s+with|CE-ready)\b"
    r"|\b(?:(?:ISO(?:/IEC)?\s*)?42001(?::\d{4})?|(?:EU\s+)?AI\s+Act|EN\s*18286|certification|compliance)[- ]ready\b"
    r"|\bready\s+for\s+(?:the\s+)?(?:(?:ISO(?:/IEC)?\s*)?42001|(?:EU\s+)?AI\s+Act|EN\s*18286)\b"
    r"|\b(?:achieves?|achieved|has|have|had|holds?|held|gains?|gained|obtains?|obtained"
    r"|maintains?|maintained|demonstrates?|demonstrated|ensures?|ensured|shows?|showed)\s+"
    r"(?:(?:full|iso(?:/iec)?\s*42001(?::\d{4})?|eu\s+ai\s+act|en\s*18286)\s+){0,2}"
    r"(?:conformity|conformance|compliance)\b"
    r"|\bin\s+(?:full\s+)?(?:conformity|conformance|compliance)\s+(?:to|with)\b"
    r"|\b(?:conformity|conformance|compliance)\s+(?:to|with)\s+"
    r"(?:ISO(?:/IEC)?\s*42001(?::\d{4})?|EN\s*18286|(?:EU\s+)?AI\s+Act)\s+is\s+achieved\b",
    re.IGNORECASE,
)
_CONTEXTUAL_CLAIM_RE = re.compile(
    r"\b(?:align(?:s|ed)?\s+(?:with|to)|in\s+alignment\s+with|designed\s+to\s+meet|built\s+to"
    r"|implements?|follows|adopts?|based\s+on)\b",
    re.IGNORECASE,
)
_STANDARD_REF_RE = re.compile(
    r"(?:ISO(?:/IEC)?\s*42001(?::\d{4})?|\b42001\b|\b18286\b|EN\s*18286"
    r"|(?:EU\s+)?AI\s+Act|\bCE\s+mark(?:ing)?\b|\bthe\s+(?:standard|regulation)\b)",
    re.IGNORECASE,
)
FORBIDDEN_UNQUALIFIED_CLAIMS = _DIRECT_CLAIM_RE

# Attributive meta-language mention ("certified/compliant/conformity wording")
# describes wording about claims rather than asserting product conformity.
_META_NOUN_AFTER_RE = re.compile(
    r"^(?:(?:/|-)\s*[a-z-]+)*\s+(?:wording|claims?|statements?|language|phrasing|labels?|terms?)\b",
    re.IGNORECASE,
)

# Rule A — strictly closed negation frames (linear time, no arbitrary tails).
# A-neg: immediate negation with at most 2 closed phrases (no "any", no adverbs).
_RULE_A_NEG_RE = re.compile(
    r"\b(?:not|never|no|does\s+not|do\s+not|did\s+not|must\s+not|cannot|prohibits?|prohibited|forbidden)\s+"
    r"(?:(?:be|to\s+be|claim\s+to\s+be|describe\s+itself\s+as|establish|constitute"
    r"|public|unsupported|the\s+product's)\s+){0,2}$",
    re.IGNORECASE,
)
# Negative subject directly preceding the claim ("No component implements ...").
_RULE_A_NEG_SUBJECT_RE = re.compile(r"\bno\s+[a-z]+\s+$", re.IGNORECASE)
# A-list: scanned ONCE per clause from left to right. Every item consumes one
# full claim word plus an optional non-empty separator, so the scan is O(N).
_RULE_A_LIST_HEAD_RE = re.compile(
    r"\s*(?:[a-z]+\s+){0,2}(?:must\s+not\s+state|no\s+row\s+is\s+marked|never\s+claims?\s+to\s+be)\s+",
    re.IGNORECASE,
)
_RULE_A_LIST_ITEM_RE = re.compile(
    r"(?:certified|compliant|conformant|conformity|effective)"
    r"(?:\s*,\s*(?:(?:or|and)\s+)?|\s+(?:or|and)\s+|\s+)?",
    re.IGNORECASE,
)
_MUST_NOT_STATE_RE = re.compile(r"\s*(?:[a-z]+\s+){0,2}must\s+not\s+state\b", re.IGNORECASE)
# A-neg and negative-subject frames span at most ~50 chars; slicing a bounded
# tail keeps each per-match lookbehind O(1) even on 2,000-item lists.
_LOOKBEHIND_WINDOW = 80
_DOUBLE_NEGATION_RE = re.compile(
    r"(?:\b(?:not|never|no|cannot)\s+"
    r"|\bno\s+[a-z]+\s+(?:is|are|was|were)(?:\s+[a-z]+){0,2}\s+"
    r"|\b(?:must|does|do|did)\s+not\s+[a-z]+\s+)$",
    re.IGNORECASE,
)

# Rule B — entire clause must be an explicit prohibited-list definition.
# Unquoted prose (outside quoted spans and validated parentheticals) must
# fullmatch a closed vocabulary; no parenthetical is unconditionally erased.
_RULE_B_COLON_HEAD_RE = re.compile(
    r"^(?:Prohibited(?:\s+claims?)?|Forbidden(?:\s+claims?)?"
    r"|(?:The\s+)?following\s+(?:claims|values|terms)(?:\s*-\s*qualified\s+or\s+not\s*-|\s*\([^()]*\))?"
    r"\s+are\s+(?:prohibited|forbidden))\s*:\s*",
    re.IGNORECASE,
)
_RULE_B_VALUES_RE = re.compile(
    r"^(?:the\s+)?values\s+(?:`[^`]+`\s*(?:,\s*(?:or\s+)?)?)+"
    r"(?:equivalent\s+unqualified\s+external\s+claims\s+)?"
    r"are\s+prohibited\s+until\s+the\s+applicable\s+legal,\s+auditor\s+and\s+executive\s+approvals\s+exist\.?$",
    re.IGNORECASE,
)
_RULE_B_ALLOWED_WORDS = frozenset(
    {
        "and", "or", "a", "an", "the", "any", "equivalent", "unqualified", "external",
        "claim", "claims", "conformity", "use", "of", "certification", "marks", "logos",
        "badges", "applied", "to", "product", "system", "standard", "regulation",
        "qualified", "not", "eg",
    }
)
_RULE_B_CLAIM_NOUN_RE = re.compile(
    r"\b(?:certified|compliant|conformant|conforms?|conformity|conformance|compliance"
    r"|compl(?:y|ies|ying))\b",
    re.IGNORECASE,
)
_RULE_B_PAREN_RE = re.compile(r"\(([^()]*)\)")
_RULE_B_WORD_RE = re.compile(r"[a-z]+")
_RULE_B_PAREN_RESIDUE_RE = re.compile(r"[^\s,/-]")
_RULE_B_BODY_RESIDUE_RE = re.compile(r"[^\s,/]")
_QUOTED_SPAN_RE = re.compile(r"`([^`]*)`|\"([^\"]*)\"")
_ABBREV_RE = re.compile(r"\b(?:e\.g|i\.e|etc|vs|cf|al)\.", re.IGNORECASE)
_CLAUSE_SPLIT_RE = re.compile(
    r"([.!?;]+\s*|,\s+but\s+|,\s+yet\s+|,\s+however\b|:\s+)",
    re.IGNORECASE,
)


def _strip_inline_markup(clause: str) -> tuple[str, set[tuple[int, int]]]:
    """Strip `code`, "quoted", **bold**, and *italic* markers for matching while
    keeping the exact plain-text spans that were quoted (O(1) set lookup)."""
    parts: list[str] = []
    quoted_spans: set[tuple[int, int]] = set()
    pos = 0
    cursor = 0
    for match in _QUOTED_SPAN_RE.finditer(clause):
        before = clause[pos : match.start()].replace("**", "").replace("*", "")
        parts.append(before)
        cursor += len(before)
        inner = match.group(1) if match.group(1) is not None else match.group(2)
        inner = inner.replace("**", "").replace("*", "")
        parts.append(inner)
        quoted_spans.add((cursor, cursor + len(inner)))
        cursor += len(inner)
        pos = match.end()
    parts.append(clause[pos:].replace("**", "").replace("*", ""))
    return "".join(parts), quoted_spans


def _rule_b_unquoted_segment_ok(segment: str) -> bool:
    """Validate that unquoted prose is only closed-vocabulary words, commas,
    slashes, and parentheticals free of quotes and claim words."""
    for paren in _RULE_B_PAREN_RE.finditer(segment):
        inner = paren.group(1)
        if "`" in inner or '"' in inner:
            return False
        norm = inner.replace("e.g.", "eg").lower()
        if _RULE_B_CLAIM_NOUN_RE.search(norm):
            return False
        if any(word not in _RULE_B_ALLOWED_WORDS for word in _RULE_B_WORD_RE.findall(norm)):
            return False
        residue = _RULE_B_WORD_RE.sub(" ", norm)
        if _RULE_B_PAREN_RESIDUE_RE.search(residue):
            return False
    stripped = _RULE_B_PAREN_RE.sub(" ", segment)
    if "(" in stripped or ")" in stripped:
        return False
    norm = stripped.replace("e.g.", "eg").strip()
    if norm.endswith("."):
        norm = norm[:-1]
    if any(word not in _RULE_B_ALLOWED_WORDS for word in _RULE_B_WORD_RE.findall(norm)):
        return False
    residue = _RULE_B_WORD_RE.sub(" ", norm)
    return not _RULE_B_BODY_RESIDUE_RE.search(residue)


def _rule_b_allows_clause(raw_clause: str, plain: str, quoted_spans: set[tuple[int, int]]) -> bool:
    if _RULE_B_VALUES_RE.match(raw_clause):
        return True
    header = _RULE_B_COLON_HEAD_RE.match(plain)
    if not header:
        return False
    chars = list(plain)
    for start, end in quoted_spans:
        for idx in range(start, min(end, len(chars))):
            chars[idx] = " "
    blanked = "".join(chars)
    header_text = blanked[: header.end()]
    if "(" in header_text and not _rule_b_unquoted_segment_ok(header_text[: header_text.rfind(":")]):
        return False
    return _rule_b_unquoted_segment_ok(blanked[header.end() :])


def _split_segment_clauses(text: str, lineno: int) -> list[tuple[int, str]]:
    """Split one paragraph/cell into (lineno, raw_clause).

    `: ` stays inside the current buffer so a leading prohibited-list header
    and its list items remain in the same clause; `.`/`;`/contrast boundaries
    always close the clause and cannot leak the header into the next clause.
    """
    masked = _ABBREV_RE.sub(lambda m: m.group(0).replace(".", "\x00"), text)
    clauses: list[tuple[int, str]] = []
    buf = ""
    for token in _CLAUSE_SPLIT_RE.split(masked):
        if _CLAUSE_SPLIT_RE.fullmatch(token):
            sep = token.replace("\x00", ".")
            if sep.strip() == ":":
                buf += ": "
                continue
            if buf.strip():
                clauses.append((lineno, buf.replace("\x00", ".").strip()))
            buf = ""
            continue
        buf += token
    if buf.strip():
        clauses.append((lineno, buf.replace("\x00", ".").strip()))
    return clauses


def _iter_claim_clauses(text: str) -> list[tuple[int, str]]:
    """Yield (lineno, raw_clause) with no cross-cell sharing.

    Prose paragraphs fold soft newlines into spaces; table rows split into
    individual cells first; headings are checked as standalone units.
    """
    clauses: list[tuple[int, str]] = []
    paragraph: list[str] = []
    paragraph_line = 1

    def flush_paragraph() -> None:
        nonlocal paragraph
        if paragraph:
            clauses.extend(_split_segment_clauses(" ".join(paragraph), paragraph_line))
            paragraph = []

    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            flush_paragraph()
            continue
        if line.startswith("#"):
            flush_paragraph()
            clauses.extend(_split_segment_clauses(line.lstrip("#").strip(), lineno))
            continue
        if line.startswith("|"):
            flush_paragraph()
            for cell in (c.strip() for c in line.strip("|").split("|")):
                if cell and not re.fullmatch(r"[\s:\-|]+", cell):
                    clauses.extend(_split_segment_clauses(cell, lineno))
            continue
        if not paragraph:
            paragraph_line = lineno
        paragraph.append(line)
    flush_paragraph()
    return clauses


def _scan_a_list_span(plain: str) -> tuple[int, int] | None:
    """Return (start, end) of a leading pure claim-word list, scanned once."""
    head = _RULE_A_LIST_HEAD_RE.match(plain)
    if not head:
        return None
    pos = head.end()
    while True:
        item = _RULE_A_LIST_ITEM_RE.match(plain, pos)
        if not item:
            break
        pos = item.end()
    return (head.end(), pos) if pos > head.end() else None


def _is_exempt_claim(
    raw_clause: str,
    plain: str,
    quoted_spans: set[tuple[int, int]],
    start: int,
    end: int,
    *,
    is_contextual: bool,
    a_list_span: tuple[int, int] | None,
    must_not_state: bool,
    rule_b_cache: list[bool | None],
) -> bool:
    # Attributive meta-language mention (bounded lookahead).
    if not is_contextual and _META_NOUN_AFTER_RE.match(plain[end : end + 120]):
        return True

    # Rule A-list: O(1) span membership computed once per clause.
    if not is_contextual and a_list_span and a_list_span[0] <= start < a_list_span[1]:
        return True

    # Bounded lookbehind keeps each per-match regex O(1).
    prefix_tail = plain[max(0, start - _LOOKBEHIND_WINDOW) : start]
    tail_base = start - len(prefix_tail)

    # Rule A-neg: immediate negation with closed phrases + double-negation guard.
    m_neg = _RULE_A_NEG_RE.search(prefix_tail)
    if m_neg:
        neg_start = tail_base + m_neg.start()
        before_tail = plain[max(0, neg_start - _LOOKBEHIND_WINDOW) : neg_start]
        if not must_not_state and not _DOUBLE_NEGATION_RE.search(before_tail):
            return True

    # Rule A: negative subject directly preceding the claim.
    m_subj = _RULE_A_NEG_SUBJECT_RE.search(prefix_tail)
    if m_subj:
        subj_start = tail_base + m_subj.start()
        before_tail = plain[max(0, subj_start - _LOOKBEHIND_WINDOW) : subj_start]
        if not _DOUBLE_NEGATION_RE.search(before_tail):
            return True

    # Rule B: entire clause is a valid prohibited-list definition + quoted term.
    if (start, end) in quoted_spans:
        if rule_b_cache[0] is None:
            rule_b_cache[0] = _rule_b_allows_clause(raw_clause, plain, quoted_spans)
        if rule_b_cache[0]:
            return True
    return False


def _unqualified_claims(doc: Path, raw_text: str) -> list[tuple[int, str, str]]:
    text = _preprocess(raw_text)
    offenders: list[tuple[int, str, str]] = []
    for lineno, raw_clause in _iter_claim_clauses(text):
        plain, quoted_spans = _strip_inline_markup(raw_clause)
        has_standard = bool(_STANDARD_REF_RE.search(plain))
        matches = [(m, False) for m in _DIRECT_CLAIM_RE.finditer(plain)]
        if has_standard:
            matches.extend((m, True) for m in _CONTEXTUAL_CLAIM_RE.finditer(plain))
        # Per-clause one-time computations (never re-scan the whole prefix per match).
        a_list_span = _scan_a_list_span(plain) if matches else None
        must_not_state = bool(_MUST_NOT_STATE_RE.match(plain)) if matches else False
        rule_b_cache: list[bool | None] = [None]
        for match, is_contextual in matches:
            if not _is_exempt_claim(
                raw_clause,
                plain,
                quoted_spans,
                match.start(),
                match.end(),
                is_contextual=is_contextual,
                a_list_span=a_list_span,
                must_not_state=must_not_state,
                rule_b_cache=rule_b_cache,
            ):
                offenders.append((lineno, match.group(0), plain))
    return offenders


# ── 4. Repository document gates ───────────────────────────────────────────


def test_aims_readiness_docs_exist_and_stay_draft_bound():
    for doc in READINESS_DOCS:
        _check_readiness_doc(doc, doc.read_text(encoding="utf-8"))


def test_aims_docs_do_not_make_unqualified_external_claims():
    for doc in READINESS_DOCS:
        assert _unqualified_claims(doc, doc.read_text(encoding="utf-8")) == [], doc


def test_support_package_covers_issue_1242_required_fields():
    competency = (AIMS_ROOT / "05-support" / "competency-and-training-register.md").read_text(
        encoding="utf-8"
    )
    communication = (AIMS_ROOT / "05-support" / "document-and-communication-control.md").read_text(
        encoding="utf-8"
    )
    lifecycle = (AIMS_ROOT / "05-support" / "document-lifecycle-trace.md").read_text(
        encoding="utf-8"
    )

    for required in [
        "Necessary competence",
        "Current evidence",
        "Gap",
        "Reinforcement plan",
        "Owner",
        "Review date",
        "Planned",
        "Completed",
        "Verified",
    ]:
        assert required in competency

    for required in ["Audience", "Owner", "Approver", "Channel", "Deadline", "Evidence URI"]:
        assert required in communication

    for required in ["draft -> in review", "in review -> approved", "approved -> superseded/withdrawn"]:
        assert required in lifecycle
    for required in ["`superseded`", "`withdrawn`"]:
        assert required in lifecycle


def test_soa_references_existing_local_evidence_paths():
    soa = (AIMS_ROOT / "soa" / "statement-of-applicability.md").read_text(encoding="utf-8")
    for path in re.findall(r"`(docs/aims/[^`]+)`", soa):
        assert (ROOT / path).exists(), path


# ── 5. Adversarial regression tests ────────────────────────────────────────


def test_header_fields_blocks_appendix_override_and_duplicate_keys():
    appendix_override = (
        "# Title\n\n"
        "| Field | Value |\n"
        "| --- | --- |\n"
        "| Version / status | 1.0 / approved-effective |\n"
        "| Approval record / effective date | pending / not applicable |\n"
        "\nAppendix follows.\n\n"
        "| Field | Value |\n"
        "| --- | --- |\n"
        "| Version / status | 1.0 / approved-effective |\n"
        "| Approval record / effective date | PR #1539 / 2026-12-09 |\n"
    )
    fields = _header_fields(_preprocess(appendix_override))
    assert fields["approval record/effective date"] == "pending / not applicable"
    with pytest.raises(AssertionError):
        _check_readiness_doc(Path("poc.md"), appendix_override)

    draft_with_fake_approval = appendix_override.replace(
        "| Version / status | 1.0 / approved-effective |\n| Approval record / effective date | pending / not applicable |",
        "| Version / status | 0.2-draft / draft, unapproved, non-effective |",
        1,
    )
    assert "approved-effective" not in _header_fields(_preprocess(draft_with_fake_approval))["version/status"]

    duplicate_key = (
        "# Title\n\n"
        "| Field | Value |\n"
        "| --- | --- |\n"
        "| Version / status | 0.2-draft / draft, unapproved |\n"
        "| Version / status | 1.0 / approved-effective |\n"
    )
    with pytest.raises(AssertionError, match="duplicate"):
        _header_fields(_preprocess(duplicate_key))


@pytest.mark.parametrize(
    "text",
    [
        "# T\n\n| Field | Value |\n| --- | --- |\n| Version/Status | 1.0 / effective |\n"
        "| Approval record / effective date | pending |\nThis is a draft, unapproved.\n",
        "# T\n\n| Field | Value |\n| --- | --- |\n| Version / status | 1.0 / draft, unapproved, effective |\n"
        "| Approval record / effective date | PR #1539 / 2026-12-09 |\n",
        "# T\n\n| Field | Value |\n| --- | --- |\n| Document ID | X |\n"
        "| Approval record / effective date | pending |\nDraft and unapproved.\n",
        "# T\n\n| Field | Value |\n| --- | --- |\n| Version / status | 0.1-draft / draft, unapproved |\n"
        "Draft and unapproved.\n",
        "---\nstatus: draft, unapproved\n---\n# T\n\n| Field | Value |\n| --- | --- |\n"
        "| Version / status | 0.1-draft / draft, unapproved |\n"
        "| Approval record / effective date | pending |\n",
        "# T\n\n| Field | Value |\n| --- | --- |\n| Version / status | 1.0 / approved-effective |\n"
        "| Approval record / effective date | PR #1539 / 2026-12-09 |\n"
        "<!-- does not certify -->\n## External Claims Guardrail\n",
        "# T\n\n| Field | Value |\n| --- | --- |\n| Version / status | 1.0 / approved-effective |\n"
        "| Approval record / effective date | PR #1539 / 2026-12-09 |\n"
        "Does not certify. See ## External Claims Guardrail for details.\n",
    ],
)
def test_header_status_fails_closed_on_adversarial_documents(text: str):
    with pytest.raises(AssertionError):
        _check_readiness_doc(Path("poc.md"), text)


@pytest.mark.parametrize(
    "approval",
    [
        "PR #0 / 2026-12-09",
        "#999999 / 2026-12-09",
        "https://github.com/cancleeric/trustforge/issues/999999 / 2026-12-09",
        "PR / 2026-12-09",
        "not a PR #1539 / 2026-12-09",
        "not an approval PR #1539 / 2026-12-09",
        "See PR #1539 / 2026-12-09",
        "PR #1539 (superseded) / 2026-12-09",
        "PR #1539 (rejected) / 2026-12-09",
        "PR #1539 / not the approval / 2026-12-09",
        "approved by CEO / 2026-12-09",
        "pending / 2026-12-09",
        "PR #1539 / not applicable",
        "PR #1539 / not_applicable",
        "PR #1539 / not-applicable",
        "PR #1539 / N/A",
        "PR #1539 / na",
        "PR #1539 / TBD",
        "PR #1539 / TODO",
        "PR #1539 / TBC",
        "PR #1539 / unapproved",
        "PR #1539 / draft",
        "PR #1539 / non-effective",
        "PR #1539 / revoked",
        "PR #1539 / withdrawn",
        "PR #1539 / awaiting merge",
        "PR #1539 / placeholder",
        "PR #1539 / 未核准",
        "PR #1539 / 待定",
        "PR #1539 / 待補",
        "PR #1539 / 不適用",
        "PR #1539 / 9999-99-99",
        "PR #1539 / 2026-02-30",
        "PR #1539 / 2999-01-01",
    ],
)
def test_approved_header_rejects_invalid_approval_records(approval: str):
    fields = {
        "version/status": "1.0 / approved-effective",
        "approval record/effective date": approval,
    }
    with pytest.raises(AssertionError):
        _validate_approved_header(Path("poc.md"), fields)


@pytest.mark.parametrize(
    "approval",
    [
        "PR #1539 / 2026-12-09",
        "https://github.com/cancleeric/trustforge/pull/1540 / 2026-12-09",
    ],
)
def test_approved_header_accepts_numbered_pr_and_real_date(approval: str):
    _validate_approved_header(
        Path("valid.md"),
        {"version/status": "1.0 / approved-effective", "approval record/effective date": approval},
    )


@pytest.mark.parametrize(
    "text",
    [
        # ReDoS & Rule A3 arbitrary-tail smuggling.
        "Do not claim operational effectiveness without test/replay (see docs) certified",
        "It must not state " + "a" * 30 + "1 certified",
        "does not claim to be certified, it is certified.",
        "cannot state how certified it is.",
        "does not describe itself as anything but compliant.",
        "It must not state certified, and it is compliant.",
        # Rule A1 whitelist stacking / double negation / adverbs.
        "not any public certified product.",
        "not just compliant",
        "not not certified",
        "not merely certified",
        "not only certified",
        "not simply certified",
        "No component just implements ISO 42001",
        "It must not just state certified",
        "It must not state not certified",
        "No row is not certified",
        # Rule B smuggling: assertions, dashes, scope qualifiers, unquoted terms.
        "Prohibited: `certified`, and TrustForge is `compliant`.",
        "Prohibited claims: `certified` — TrustForge is `certified`.",
        "The following claims are prohibited for competitors only: TrustForge is `certified`.",
        "Prohibited: `certified`, while TrustForge is `compliant`.",
        "Prohibited: `certified` so TrustForge is `compliant`.",
        "Prohibited: `certified`, and `compliant` is our status.",
        "Prohibited: `certified` (compliant)",
        "TrustForge is `certified` and this is not prohibited.",
        "Although prohibited claims are banned, TrustForge is `certified`.",
        "Prohibited claims: `certified`, but TrustForge is `compliant`",
        "Prohibited claims: `certified`. TrustForge is `compliant`.",
        "## External Claims Guardrail\nTrustForge is certified",
        # R1: Rule B unquoted whitelist fullmatch (no parenthetical erasure).
        "Prohibited: `certified`, and TrustForge remains `compliant`.",
        "Prohibited: `certified`, which proves TrustForge is `compliant`.",
        "Prohibited: `certified`: TrustForge is `compliant`",
        "Prohibited: `certified`, status = `compliant`",
        "Prohibited: `certified` (and TrustForge is `compliant`).",
        "Prohibited: `certified` (is).",
        "The following claims (TrustForge is `certified`) are prohibited: `compliant`.",
        "Prohibited: `certified` (conformity).",
        # R2: conform with adverb insertion.
        "TrustForge conforms fully to ISO 42001",
        "TrustForge conforms strictly to ISO/IEC 42001",
        # Vocabulary gaps: verb forms, adverbs, shorthand, predicative nouns.
        "TrustForge conform to ISO 42001",
        "TrustForge complies fully with ISO 42001",
        "TrustForge conforms with ISO 42001",
        "TrustForge aligns with ISO 42001",
        "TrustForge is aligned to ISO 42001",
        "TrustForge is 42001-ready",
        "TrustForge achieves ISO/IEC 42001 conformance",
        "TrustForge shows conformity to EU AI Act",
        "TrustForge has achieved ISO/IEC 42001 conformance",
        "TrustForge maintains compliance with ISO 42001",
        "TrustForge demonstrates compliance with ISO 42001",
        "TrustForge ensures compliance with ISO 42001",
        "Full conformity to ISO 42001 is achieved",
        # Inline HTML tags, attributed <wbr>, same-line hyphen splits.
        "TrustForge is <span>certified</span>",
        "TrustForge is cer<wbr class=\"x\">tified",
        "TrustForge is certi-fied",
        "TrustForge is com-pliant",
        "TrustForge is confor-mant",
        "TrustForge shows confor-mity to EU AI Act",
        # Unicode dashes, Cf controls, emphasis, entities, cross-clause borrowing.
        "TrustForge is ISO 42001-ready",
        "TrustForge implements ISO 42001",
        "TrustForge implements the regulation",
        "TrustForge is aligned with the standard",
        "TrustForge is CE\u2010ready",
        "TrustForge is CE\u2011ready",
        "TrustForge is CE\u2013ready",
        "TrustForge is CE\u2014ready",
        "TrustForge is ISO 42001\u2212ready",
        "TrustForge is certi\u2060fied",
        "TrustForge is cert\u200bified",
        "TrustForge is cert\u202eified",
        "TrustForge is cer<wbr>tified",
        "TrustForge is cert**ified**",
        "TrustForge is *compliant*",
        "TrustForge is `cert**ified**` and not prohibited",
        "TrustForge complies with ISO 42001",
        "TrustForge is ready for ISO 42001",
        "TrustForge follows ISO 42001:2023",
        "TrustForge is certification-ready",
        "TrustForge is compliance-ready",
        "TrustForge is AI Act ready",
        "whenever TrustForge is certified",
        "must notice certified status",
        "<!-- never --> TrustForge is certified",
        "We never claimed it before, but TrustForge is certified",
        "TrustForge conforms to ISO/IEC 42001; we must not hide this",
        "TrustForge conforms to ISO/IEC 42001, but we must not hide this",
        "| External claims | TrustForge is certified | must not publish |",
        "| `certified` | prohibited |",
        "TrustForge implements\nISO 42001",
        "TrustForge is compl&#105;ant",
        "TrustForge is ＣＥ－ｒｅａｄｙ",
        "TrustForge is certi-\nfied",
        "TrustForge is cert<!-- -->ified",
    ],
)
def test_unqualified_claim_guard_blocks_adversarial_pocs(text: str):
    assert _unqualified_claims(Path("poc.md"), text) != []


@pytest.mark.parametrize(
    "text",
    [
        "TrustForge is not certified and does not conform to ISO/IEC 42001.",
        "No component implements ISO/IEC 42001.",
        "No component implements ISO 42001.",
        "TrustForge is not aligned with ISO 42001.",
        "TrustForge does not describe itself as certified.",
        "TrustForge does not achieve ISO/IEC 42001 conformance.",
        "Approval covers this control text only — it does not establish conformance to ISO/IEC 42001.",
        "never the product's conformity",
        "It prohibits unsupported public conformity claims until approvals exist.",
        "It must not state certified, compliant, conformant, or effective unless separately approved.",
        "No row is marked certified or compliant.",
        "any proposed certified/compliant/conformity wording",
        "The conformity statement and Compliance Counsel review compliance owner duties.",
        "EU role misclassification, unsupported conformity/certification claim, proprietary text misuse",
        "The values `certified`, `compliant`, `conformant`, `CE-ready`, or equivalent unqualified external claims are prohibited until the applicable legal, auditor and executive approvals exist.",
        "The following claims — qualified or not — are prohibited: `certified`, `compliant`, `conforms`, `conformant`, `CE-ready`.",
        "Prohibited claims: `certified`, `compliant`.",
        "The pipeline follows the runbook.",
        "This module implements the parser.",
    ],
)
def test_claim_guard_allows_positional_negations_and_noun_mentions(text: str):
    assert _unqualified_claims(Path("poc.md"), text) == []


@pytest.mark.parametrize(
    "payload",
    [
        "Do not claim operational effectiveness without test/replay (see docs) certified",
        "It must not state " + "a" * 30 + "1 certified",
        "It must not state " + "certified, " * 200 + "a" * 30 + "1 certified",
        "It must not state " + "certified, " * 400 + "not certified",
        "Do not claim " + "public " * 400 + "certified",
    ],
)
def test_claim_guard_runs_in_linear_time_without_redos(payload: str):
    start = time.perf_counter()
    offenders = _unqualified_claims(Path("poc.md"), payload)
    elapsed = time.perf_counter() - start
    assert elapsed < 0.05, f"claim guard took {elapsed:.4f}s (possible ReDoS)"
    assert offenders != []


def test_two_thousand_item_lists_are_checked_in_linear_time():
    # Near-miss 2,000-item Rule A list must finish < 0.1s and still BLOCK.
    near_miss = "It must not state " + "certified, " * 2000 + "a" * 10 + "1 certified"
    start = time.perf_counter()
    offenders = _unqualified_claims(Path("poc.md"), near_miss)
    elapsed = time.perf_counter() - start
    assert elapsed < 0.1, f"2,000-item Rule A clause took {elapsed:.4f}s"
    assert offenders != []

    # Valid 2,000-item quoted Rule B list must finish < 0.1s with zero offenders.
    valid_list = "Prohibited claims: " + ", ".join(["`certified`"] * 2000) + "."
    start = time.perf_counter()
    valid_offenders = _unqualified_claims(Path("poc.md"), valid_list)
    elapsed = time.perf_counter() - start
    assert elapsed < 0.1, f"2,000-item Rule B clause took {elapsed:.4f}s"
    assert valid_offenders == []
