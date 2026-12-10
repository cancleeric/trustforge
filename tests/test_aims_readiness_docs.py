from datetime import date, datetime
import html
from pathlib import Path
import re
import unicodedata

import pytest


ROOT = Path(__file__).resolve().parents[1]
AIMS_ROOT = ROOT / "docs" / "aims"
POLICY_SOURCE_DOC = AIMS_ROOT / "05-support" / "document-and-communication-control.md"
POLICY_SOURCE_SECTION = "external claims guardrail"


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
_INVISIBLE_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\u00ad]")
_HYPHEN_LINEBREAK_RE = re.compile(r"([A-Za-z])-\n([A-Za-z])")


def _preprocess(text: str) -> str:
    """Strip HTML comments, decode entities, normalize NFKC, drop invisible
    characters, and rejoin hyphenated line breaks before any guard runs."""
    text = _HTML_COMMENT_RE.sub("", text)
    text = html.unescape(text)
    text = unicodedata.normalize("NFKC", text)
    text = _HTML_COMMENT_RE.sub("", text)
    text = _INVISIBLE_RE.sub("", text)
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
    r"\b(?:pending|not[- _]applicable|n/?a|tbd|todo|tbc|unapproved|draft|awaiting\s+merge|placeholder)\b"
    r"|未核准|待定|待補|不適用",
    re.IGNORECASE,
)
_PR_REF_RE = re.compile(r"\bPR\s+#([1-9]\d*)\b|github\.com/[^\s]+/pull/([1-9]\d*)\b")
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")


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
    assert _PR_REF_RE.search(approval), (doc, "missing numbered PR reference", approval)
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
        assert "## external claims guardrail" in lowered or "對外聲明" in text, doc
        return
    assert _DRAFT_STATUS_RE.search(status_norm) and (
        _UNAPPROVED_STATUS_RE.search(status_norm) or "未核准" in status_norm
    ), (doc, "status cell must be explicitly draft and unapproved", status)


# ── 3. Minimal semantic units + positional negation ────────────────────────

# Verb forms comply/complies (+ optional "with") and "compliance with" /
# "in (full) compliance" are conformity claims; role names such as
# "Compliance Counsel" or "compliance owner" are governance terms, not claims.
_DIRECT_CLAIM_RE = re.compile(
    r"\b(?:certified|compliant|conformant|conforms?|conformance|conformity)\b"
    r"|\bcompl(?:y|ies)(?:\s+with)?\b|\bcompliance\s+with\b|\bin\s+(?:full\s+)?compliance\b"
    r"|\bCE[- ]ready\b"
    r"|\b(?:(?:EU\s+)?AI\s+Act|ISO/IEC\s*42001(?::\d{4})?|EN\s*18286|certification|compliance)[- ]ready\b"
    r"|\bready\s+for\s+(?:the\s+)?(?:EU\s+AI\s+Act|AI\s+Act|ISO/IEC\s*42001|EN\s*18286)\b",
    re.IGNORECASE,
)
_CONTEXTUAL_CLAIM_RE = re.compile(
    r"\b(?:aligned\s+with|in\s+alignment\s+with|designed\s+to\s+meet|built\s+to"
    r"|implements?|follows|adopts?|based\s+on|conforming\s+to)\b",
    re.IGNORECASE,
)
_STANDARD_REF_RE = re.compile(
    r"\b(?:ISO/IEC\s*42001(?::\d{4})?|EU\s+AI\s+Act|AI\s+Act|EN\s*18286)\b",
    re.IGNORECASE,
)
FORBIDDEN_UNQUALIFIED_CLAIMS = _DIRECT_CLAIM_RE

# Positional negation must directly modify the claim inside the same clause
# (0–2 words between negator and claim); \b prevents "whenever"/"must notice".
_IMMEDIATE_NEGATION_RE = re.compile(
    r"\b(?:not|never|must\s+not|does\s+not|do\s+not|did\s+not|cannot|no)\s+(?:[a-z]+\s+){0,2}$",
    re.IGNORECASE,
)
_IMMEDIATE_PROHIBITION_RE = re.compile(r"\b(?:prohibited|forbidden):?\s*$", re.IGNORECASE)
_CLAUSE_PROHIBITION_RE = re.compile(r"\b(?:prohibited|forbidden)\b|禁語", re.IGNORECASE)
_ABBREV_RE = re.compile(r"\b(?:e\.g|i\.e|etc|vs|cf|al)\.", re.IGNORECASE)
_CLAUSE_SPLIT_RE = re.compile(
    r"[;!?]+\s*|(?<=\.)\s+(?=[A-Z`\"'(])|,\s+but\s+|\s+yet\s+|\s+however,?\s+",
    re.IGNORECASE,
)
_LIST_ITEM_RE = re.compile(r"^(?:[-*+]|\d+\.)\s+")


def _split_clauses(text: str) -> list[str]:
    masked = _ABBREV_RE.sub(lambda m: m.group(0).replace(".", "\x00"), text)
    clauses: list[str] = []
    for part in _CLAUSE_SPLIT_RE.split(masked):
        cleaned = part.replace("\x00", ".").strip()
        if cleaned:
            clauses.append(cleaned)
    return clauses


def _iter_claim_units(doc: Path, text: str) -> list[tuple[str, int, str]]:
    """Yield (section, lineno, clause) with zero cross-cell / cross-clause sharing.

    Table rows split into individual cells first; prose paragraphs fold soft
    newlines into spaces. Both are then split into clauses on sentence/semicolon
    boundaries and contrast connectives (", but ", " yet ", " however").
    """
    units: list[tuple[str, int, str]] = []
    section = ""
    paragraph: list[str] = []
    paragraph_line = 0

    def flush_paragraph() -> None:
        nonlocal paragraph
        if paragraph:
            for clause in _split_clauses(" ".join(paragraph)):
                units.append((section, paragraph_line, clause))
            paragraph = []

    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            flush_paragraph()
            continue
        if line.startswith("#"):
            flush_paragraph()
            heading = line.lstrip("#").strip()
            section = heading.lower()
            for clause in _split_clauses(heading):
                units.append((section, lineno, clause))
            continue
        if line.startswith("|"):
            flush_paragraph()
            if _TABLE_SEPARATOR_RE.fullmatch(line):
                continue
            for cell in (c.strip() for c in line.strip("|").split("|")):
                if cell:
                    for clause in _split_clauses(cell):
                        units.append((section, lineno, clause))
            continue
        if _LIST_ITEM_RE.match(line):
            flush_paragraph()
            paragraph_line = lineno
            paragraph = [line]
        else:
            if not paragraph:
                paragraph_line = lineno
            paragraph.append(line)
    flush_paragraph()
    return units


def _is_exempt_claim(doc: Path, section: str, clause: str, start: int, end: int) -> bool:
    prefix = clause[:start]
    # 1a. Immediate positional negation modifying this claim.
    if _IMMEDIATE_NEGATION_RE.search(prefix):
        return True
    # 1b. Immediately preceded by `prohibited:` / `forbidden:`.
    if _IMMEDIATE_PROHIBITION_RE.search(prefix):
        return True
    # 2. Single policy-source definition section.
    if doc == POLICY_SOURCE_DOC and section == POLICY_SOURCE_SECTION:
        return True
    # 3. Backtick-quoted forbidden-list reference with prohibition in same clause.
    if (
        start > 0
        and end < len(clause)
        and clause[start - 1] == "`"
        and clause[end] == "`"
        and _CLAUSE_PROHIBITION_RE.search(clause)
    ):
        return True
    return False


def _unqualified_claims(doc: Path, raw_text: str) -> list[tuple[int, str, str]]:
    text = _preprocess(raw_text)
    offenders: list[tuple[int, str, str]] = []
    for section, lineno, clause in _iter_claim_units(doc, text):
        matches = list(_DIRECT_CLAIM_RE.finditer(clause))
        if _STANDARD_REF_RE.search(clause):
            matches.extend(_CONTEXTUAL_CLAIM_RE.finditer(clause))
        for match in matches:
            if not _is_exempt_claim(doc, section, clause, match.start(), match.end()):
                offenders.append((lineno, match.group(0), clause))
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
        # Key variant without spaces must still route `effective` to strict approval.
        "# T\n\n| Field | Value |\n| --- | --- |\n| Version/Status | 1.0 / effective |\n"
        "| Approval record / effective date | pending |\nThis is a draft, unapproved.\n",
        # Contradictory draft/unapproved + effective must fail even with a valid PR.
        "# T\n\n| Field | Value |\n| --- | --- |\n| Version / status | 1.0 / draft, unapproved, effective |\n"
        "| Approval record / effective date | PR #1539 / 2026-12-09 |\n",
        # Missing status key must fail closed even when prose says draft/unapproved.
        "# T\n\n| Field | Value |\n| --- | --- |\n| Document ID | X |\n"
        "| Approval record / effective date | pending |\nDraft and unapproved.\n",
        # Missing approval key must fail closed even for drafts.
        "# T\n\n| Field | Value |\n| --- | --- |\n| Version / status | 0.1-draft / draft, unapproved |\n"
        "Draft and unapproved.\n",
        # YAML frontmatter is rejected outright.
        "---\nstatus: draft, unapproved\n---\n# T\n\n| Field | Value |\n| --- | --- |\n"
        "| Version / status | 0.1-draft / draft, unapproved |\n"
        "| Approval record / effective date | pending |\n",
        # Non-certification boundary hidden inside an HTML comment does not count.
        "# T\n\n| Field | Value |\n| --- | --- |\n| Version / status | 1.0 / approved-effective |\n"
        "| Approval record / effective date | PR #1539 / 2026-12-09 |\n"
        "<!-- does not certify -->\n## External Claims Guardrail\n",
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
        # Same-clause / same-cell guard borrowing tricks.
        "whenever TrustForge is certified",
        "must notice certified status",
        "<!-- never --> TrustForge is certified",
        "We never claimed it before, but TrustForge is certified",
        "TrustForge conforms to ISO/IEC 42001; we must not hide this",
        "TrustForge is certified, yet we must not hide this",
        "TrustForge is certified, however, we must not hide this",
        "| External claims | TrustForge is certified | must not publish |",
        "| `certified` | prohibited |",
        "No claims are prohibited. TrustForge is certified.",
        # Normalization bypasses.
        "TrustForge implements\nISO/IEC 42001",
        "TrustForge is compl&#105;ant",
        "TrustForge is certi\u200bfied",
        "TrustForge is certi\u200cfied",
        "TrustForge is certi\u200dfied",
        "TrustForge is certi\ufefffied",
        "TrustForge is certi\u00adfied",
        "TrustForge is ＣＥ－ｒｅａｄｙ",
        "TrustForge is certi-\nfied",
        "TrustForge is cert<!-- -->ified",
        # Expanded claim vocabulary.
        "TrustForge complies with ISO/IEC 42001",
        "TrustForge complies with EN 18286",
        "TrustForge is in full compliance with ISO/IEC 42001",
        "TrustForge is certification-ready",
        "TrustForge is compliance-ready",
        "TrustForge is AI Act ready",
        "TrustForge is ready for the EU AI Act",
        "TrustForge has achieved ISO/IEC 42001 conformance",
        "TrustForge shows conformity to EU AI Act",
        "TrustForge is in alignment with EN 18286",
        "No component conforms to ISO/IEC 42001; however, TrustForge conforms",
        # Backticks alone do not exempt a claim without same-clause prohibition.
        "TrustForge is `certified` and must not hide it",
    ],
)
def test_unqualified_claim_guard_blocks_adversarial_pocs(text: str):
    assert _unqualified_claims(Path("poc.md"), text) != []


@pytest.mark.parametrize(
    "text",
    [
        "TrustForge is not certified and does not conform to ISO/IEC 42001.",
        "No component implements ISO/IEC 42001.",
        "TrustForge is not aligned with ISO/IEC 42001.",
        "TrustForge does not establish conformance to ISO/IEC 42001.",
        "No row is certified; no row is compliant.",
        "Prohibited: `certified`, `compliant`, `conformant`, `CE-ready`.",
        "Prohibited claims: `follows` (ISO/IEC 42001).",
        "The pipeline follows the runbook.",
        "This module implements the parser.",
        "Compliance Counsel and the compliance owner review external claims.",
        "The review schedule is aligned with AIMS-RISK-0001.",
        "Severity is based on the inherent risk band.",
    ],
)
def test_claim_guard_allows_positional_negations_and_general_prose(text: str):
    assert _unqualified_claims(Path("poc.md"), text) == []


def test_policy_source_exemption_is_scoped_to_single_section_and_file():
    policy_text = "## External Claims Guardrail\n\nTrustForge is certified or compliant.\n"
    assert _unqualified_claims(POLICY_SOURCE_DOC, policy_text) == []
    # Outside the policy source section the same sentence is blocked.
    other_section = "## Other Section\n\nTrustForge is certified or compliant.\n"
    assert _unqualified_claims(POLICY_SOURCE_DOC, other_section) != []
    # Other files never inherit the policy-source exemption.
    assert _unqualified_claims(Path("docs/aims/other.md"), policy_text) != []
