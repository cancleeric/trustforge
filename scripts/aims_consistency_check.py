"""AIMS consistency check (#1246): repeatable verification for docs/aims.

Checks, against the working tree:
1. Broken references — every backtick-quoted repo-relative path
   (docs/ src/ tests/ scripts/ qa/) in non-superseded AIMS documents must
   exist. Branch-name-like tokens (no file extension in the last segment)
   are ignored.
2. Missing metadata — every non-superseded AIMS document must carry
   Document ID, Version/status, and Owner/approver header fields.
3. Forbidden external claims — `certified` / `compliant` / `conforms` /
   `conformant` / `CE-ready` must not appear outside a prohibition/negation
   context. Sentence-level heuristic: the same table cell or sentence must
   contain a negation/guard term; candidates that pass are still listed as
   warnings for human review (exit code unaffected).

Exit code: 1 when broken references or missing metadata are found
(deterministic failures); claim candidates only warn.

Known boundaries (reviewed at #1246): http(s) evidence URIs are not fetched
(offline check); documents containing the superseded marker are excluded from
all checks (the marker text is itself the audit trail); this script is
manual-only today — wiring it into a push gate is a follow-up decision.

Usage: python scripts/aims_consistency_check.py [--verbose]
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AIMS = ROOT / "docs" / "aims"

SUPERSEDED_MARK = "Status: superseded"

PATH_RE = re.compile(r"`((?:docs|src|tests|scripts|qa)/[^`\s#]+)`")
CLAIM_RE = re.compile(
    r"\b(certified|compliant|conforms|conformant|CE-ready)\b"
    r"|已認證|已取得認證|已通過[^\n|]{0,12}認證|符合\s*ISO/IEC\s*42001|CE\s*標[章誌]"
)
GUARD_RE = re.compile(
    r"prohibit|forbidden|never|must not|not be|not-a|do not|no row|unsupported|"
    r"until|unless|without|misrepresent|disclaim|guard|trigger|any proposed|"
    r"禁止|不得|不宣稱|不可|未認證|未取得|無保留",
    re.IGNORECASE,
)
HEADER_FIELDS = ("Document ID", "Version / status", "Owner / approver")
ALT_HEADER_FIELDS = (
    ("文件 ID", "Document ID:"),
    ("版本／狀態", "Version:"),
    ("Owner／核准者", "Policy owner／核准者", "Owner:", "Owner / approver:", "| Owner |"),
)


def _aims_docs() -> list[Path]:
    docs = []
    for md in sorted(AIMS.rglob("*.md")):
        text = md.read_text(encoding="utf-8")
        if SUPERSEDED_MARK in text:
            continue
        docs.append(md)
    return docs


def check_broken_refs(doc: Path, text: str) -> list[str]:
    problems = []
    for match in PATH_RE.finditer(text):
        ref = match.group(1)
        last = ref.rsplit("/", 1)[-1]
        if "." not in last:
            continue  # branch-name-like token, not a file reference
        if not (ROOT / ref).exists():
            problems.append(f"{doc.relative_to(ROOT)}: broken reference `{ref}`")
    return problems


def check_metadata(doc: Path, text: str) -> list[str]:
    problems = []
    for idx, field in enumerate(HEADER_FIELDS):
        alternatives = (field,) + ALT_HEADER_FIELDS[idx]
        if not any(alt in text for alt in alternatives):
            problems.append(f"{doc.relative_to(ROOT)}: missing metadata field `{field}`")
    return problems


def check_claims(doc: Path, text: str) -> list[str]:
    warnings = []
    for match in CLAIM_RE.finditer(text):
        # whole enclosing cell/sentence: nearest newline or pipe on BOTH sides,
        # so guard terms appearing after the claim word in the same cell count
        left = max(text.rfind("\n", 0, match.start()), text.rfind("|", 0, match.start()))
        right_nl = text.find("\n", match.end())
        right_pipe = text.find("|", match.end())
        rights = [pos for pos in (right_nl, right_pipe) if pos != -1]
        right = min(rights) if rights else len(text)
        segment = text[(left if left != -1 else 0):right]
        if GUARD_RE.search(segment):
            continue
        line_no = text.count("\n", 0, match.start()) + 1
        warnings.append(
            f"{doc.relative_to(ROOT)}:{line_no}: claim word `{match.group(1)}` "
            "outside a detected prohibition context — review manually"
        )
    return warnings


def main() -> int:
    verbose = "--verbose" in sys.argv
    failures: list[str] = []
    warnings: list[str] = []
    docs = _aims_docs()
    for doc in docs:
        text = doc.read_text(encoding="utf-8")
        failures.extend(check_broken_refs(doc, text))
        failures.extend(check_metadata(doc, text))
        warnings.extend(check_claims(doc, text))

    print(f"AIMS consistency check: {len(docs)} controlled documents scanned")
    if warnings:
        print(f"claim-context warnings ({len(warnings)}):")
        for item in warnings:
            print(f"  WARN {item}")
    if failures:
        print(f"FAILURES ({len(failures)}):")
        for item in failures:
            print(f"  FAIL {item}")
        return 1
    print("no broken references, no missing metadata")
    if verbose and not warnings:
        print("no claim-context warnings")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
