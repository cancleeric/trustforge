from pathlib import Path
import re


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


FORBIDDEN_UNQUALIFIED_CLAIMS = re.compile(
    r"\b(?:certified|compliant|conformant|CE-ready)\b", re.IGNORECASE
)


def _header_fields(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) == 2:
            fields[cells[0].lower()] = cells[1]
    return fields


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
            approval = fields.get(
                "approval record / effective date",
                fields.get("核准紀錄／生效日", ""),
            )
            assert re.search(r"#\d+|\bPR\b", approval), (doc, approval)
            assert re.search(r"\b\d{4}-\d{2}-\d{2}\b", approval), (doc, approval)
            assert not re.search(r"\b(pending|not-applicable)\b", approval.lower()), (doc, approval)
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
        for match in FORBIDDEN_UNQUALIFIED_CLAIMS.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            excerpt = text[max(0, match.start() - 160) : match.end() + 120].lower()
            assert (
                "prohibit" in excerpt
                or "forbidden" in excerpt
                or "never" in excerpt
                or "no row marked" in excerpt
                or "no row is marked" in excerpt
                or "must not" in excerpt
            ), (
                doc,
                line,
                match.group(0),
            )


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
