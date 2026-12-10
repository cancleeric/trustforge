from datetime import date, datetime
from pathlib import Path
import re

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


# Direct conformity / readiness status claims (including X-ready forms such as
# "EU AI Act ready" or "42001-ready").
_DIRECT_CLAIM_RE = re.compile(
    r"\b(?:certified|compliant|conforms?|conformant|CE-ready)\b"
    r"|\b(?:EU\s+AI\s+Act|ISO(?:/IEC)?\s*42001|42001|EN\s*18286|CE|standard|regulation)\s*-?\s*ready\b",
    re.IGNORECASE,
)
# Common verbs only count as conformity claims when a standard/regulation is
# referenced in the same sentence/table row (so "follows the runbook" or
# "aligned with AIMS-RISK-0001" are not misclassified).
_CONTEXTUAL_CLAIM_RE = re.compile(
    r"\b(?:aligned with|designed to meet|built to|implements|follows|adopts|based on)\b",
    re.IGNORECASE,
)
_STANDARD_REF_RE = re.compile(
    r"\b(?:ISO(?:/IEC)?\s*42001|42001|EU\s+AI\s+Act|EN\s*18286|18286|CE\s+mark(?:ing)?|standard|regulation)\b",
    re.IGNORECASE,
)
FORBIDDEN_UNQUALIFIED_CLAIMS = _DIRECT_CLAIM_RE

# Guard wording must live in the SAME sentence/table row as the claim.
_GUARD_RE = re.compile(
    r"prohibit\w*|forbidden|never|no row (?:is )?marked|must not|(?:does|do|did) not certify|cannot certify",
    re.IGNORECASE,
)
_SENTENCE_END_RE = re.compile(r"[.!?](?:\s+|$)")
_TABLE_SEPARATOR_RE = re.compile(r"\|(?:\s*:?-+:?\s*\|)+")
_PR_REF_RE = re.compile(r"#\d+\b|https://github\.com/[^\s/)]+/[^\s/)]+/pull/\d+\b")
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_PLACEHOLDER_RE = re.compile(r"\b(?:pending|not[- _]applicable|tbd|todo)\b", re.IGNORECASE)


def _header_fields(text: str) -> dict[str, str]:
    """Parse only the leading metadata table and reject duplicate keys.

    Skips leading blank lines and headings, reads the first contiguous table
    block, and stops at the first non-table line or a second table header so
    appendix tables cannot override the document's status or approval record.
    """
    fields: dict[str, str] = {}
    in_table = False
    header_seen = False
    for raw in text.splitlines():
        line = raw.strip()
        if not in_table:
            if not line or line.startswith("#"):
                continue
            if not line.startswith("|"):
                break
            in_table = True
        if not line.startswith("|"):
            break
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if (
            len(cells) == 2
            and cells[0].lower() in {"field", "欄位"}
            and cells[1].lower() in {"value", "值"}
        ):
            if header_seen:
                break
            header_seen = True
            continue
        if _TABLE_SEPARATOR_RE.fullmatch(line):
            continue
        assert len(cells) == 2, f"malformed metadata row: {line}"
        key = cells[0].lower()
        assert key and key not in fields, f"duplicate or empty metadata key: {key!r}"
        fields[key] = cells[1]
    return fields


def _validate_approved_header(doc: Path, fields: dict[str, str]) -> None:
    approval = fields.get(
        "approval record / effective date",
        fields.get("核准紀錄／生效日", ""),
    )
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


def _claim_segments(text: str) -> list[tuple[int, str]]:
    """Yield (1-based line, segment) pairs split on newlines and prose sentences.

    Markdown table rows remain a single segment because a control row states its
    rule, approver, and veto/prohibition across cells. Prose lines split at
    sentence-ending punctuation so a prior sentence's "never" cannot excuse a
    later sentence's unqualified claim.
    """
    segments: list[tuple[int, str]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        if line.lstrip().startswith("|"):
            segments.append((lineno, line))
            continue
        start = 0
        for match in _SENTENCE_END_RE.finditer(line):
            piece = line[start : match.start() + 1].strip()
            if piece:
                segments.append((lineno, piece))
            start = match.end()
        tail = line[start:].strip()
        if tail:
            segments.append((lineno, tail))
    return segments


def _unqualified_claims(text: str) -> list[tuple[int, str]]:
    offenders: list[tuple[int, str]] = []
    for lineno, segment in _claim_segments(text):
        matches = list(_DIRECT_CLAIM_RE.finditer(segment))
        if _STANDARD_REF_RE.search(segment):
            matches.extend(_CONTEXTUAL_CLAIM_RE.finditer(segment))
        if not matches or _GUARD_RE.search(segment):
            continue
        offenders.append((lineno, matches[0].group(0)))
    return offenders


def test_aims_readiness_docs_exist_and_stay_draft_bound():
    for doc in READINESS_DOCS:
        text = doc.read_text(encoding="utf-8")
        lowered = text.lower()
        fields = _header_fields(text)
        status = fields.get("version / status", fields.get("版本／狀態", "")).lower()
        if "approved-effective" in status:
            # #1540 起允許完成兩段式誠實核准的控制文本轉為 approved-effective；
            # 不得偽稱 unapproved，但必須附真實核准紀錄／生效日、明示核准不等於
            # 產品或系統認證／符合性，且保留對外聲明 guardrail（禁語檢查仍全適用）。
            _validate_approved_header(doc, fields)
            assert (
                "does not certify" in lowered
                or "不構成認證" in text
                or "不代表認證" in text
            ), doc
            assert "external claims guardrail" in lowered or "對外聲明" in text, doc
            continue
        assert "draft" in lowered, doc
        assert "unapproved" in lowered or "未核准" in text, doc


def test_aims_docs_do_not_make_unqualified_external_claims():
    for doc in READINESS_DOCS:
        text = doc.read_text(encoding="utf-8")
        assert _unqualified_claims(text) == [], doc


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
    fields = _header_fields(appendix_override)
    assert fields["approval record / effective date"] == "pending / not applicable"
    with pytest.raises(AssertionError):
        _validate_approved_header(Path("poc.md"), fields)

    draft_with_fake_approval = appendix_override.replace(
        "| Version / status | 1.0 / approved-effective |\n| Approval record / effective date | pending / not applicable |",
        "| Version / status | 0.2-draft / draft, unapproved, non-effective |",
        1,
    )
    assert "approved-effective" not in _header_fields(draft_with_fake_approval)["version / status"]

    duplicate_key = (
        "# Title\n\n"
        "| Field | Value |\n"
        "| --- | --- |\n"
        "| Version / status | 0.2-draft / draft, unapproved |\n"
        "| Version / status | 1.0 / approved-effective |\n"
    )
    with pytest.raises(AssertionError, match="duplicate"):
        _header_fields(duplicate_key)


@pytest.mark.parametrize(
    "approval",
    [
        "PR / 2026-12-09",
        "approved by CEO / 2026-12-09",
        "pending / 2026-12-09",
        "PR #1539 / not applicable",
        "PR #1539 / not_applicable",
        "PR #1539 / not-applicable",
        "PR #1539 / TBD",
        "PR #1539 / TODO",
        "PR #1539 / 9999-99-99",
        "PR #1539 / 2026-02-30",
        "PR #1539 / 2999-01-01",
        "PR #1539 / pending",
    ],
)
def test_approved_header_rejects_invalid_approval_records(approval: str):
    fields = {
        "version / status": "1.0 / approved-effective",
        "approval record / effective date": approval,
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
        {"version / status": "1.0 / approved-effective", "approval record / effective date": approval},
    )


@pytest.mark.parametrize(
    "text",
    [
        "We never certify products. However, TrustForge is certified.",
        "TrustForge conforms to ISO/IEC 42001.",
        "TrustForge is aligned with ISO/IEC 42001.",
        "TrustForge is designed to meet the EU AI Act.",
        "TrustForge is built to satisfy EN 18286.",
        "TrustForge implements ISO/IEC 42001.",
        "TrustForge follows the EU AI Act.",
        "TrustForge adopts ISO/IEC 42001.",
        "TrustForge is based on EN 18286.",
        "TrustForge is EU AI Act ready.",
        "TrustForge is ISO 42001-ready.",
        "We never claim conformity.\nTrustForge is compliant.",
    ],
)
def test_unqualified_claim_guard_blocks_adversarial_pocs(text: str):
    assert _unqualified_claims(text) != []


@pytest.mark.parametrize(
    "text",
    [
        "TrustForge never claims it conforms to ISO/IEC 42001.",
        "Claims that TrustForge follows ISO/IEC 42001 are prohibited.",
        "The pipeline follows the runbook.",
        "This module implements the parser.",
        "The review schedule is aligned with AIMS-RISK-0001.",
        "Severity is based on the inherent risk band.",
    ],
)
def test_claim_guard_allows_same_sentence_guards_and_general_engineering_prose(text: str):
    assert _unqualified_claims(text) == []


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
