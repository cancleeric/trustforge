"""Investigation Mode I5 deterministic Markdown renderer (#1462).

Pure string projection of :class:`~trustforge.investigation_report_models.InvestigationReportDocument`.
Section order, headings, and table columns are fixed so golden fixtures can
compare Markdown byte-for-byte.  No clock, IO, or network access.
"""

from __future__ import annotations

from trustforge.investigation_report_models import (
    ClaimReport,
    EvidenceSummary,
    InvestigationReportDocument,
    RecoverySummary,
)


def _md_cell(value: object) -> str:
    """Neutralize HTML, Markdown links, code spans, and table pipes in free text."""
    text = str(value).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    text = (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        .replace('"', "&quot;").replace("\\", "\\\\")
    )
    return (
        text.replace("|", "\\|").replace("[", "\\[")
        .replace("]", "\\]").replace("`", "\\`")
    )


def _code(value: object) -> str:
    """Single-line inline-code span; backticks replaced and HTML angles escaped."""
    cleaned = (
        str(value).replace("`", "'").replace("\r", " ").replace("\n", " ").replace("\t", " ")
        .replace("<", "&lt;").replace(">", "&gt;")
    )
    return f"`{cleaned}`"


def _yes_no(flag: bool) -> str:
    return "yes" if flag else "no"


def _codes(values: tuple[str, ...] | list[str]) -> str:
    return ", ".join(_code(v) for v in values) if values else "—"


def _text_or_dash(value: str) -> str:
    return _md_cell(value) if value else "—"


def _evidence_table(evidences: list[EvidenceSummary]) -> list[str]:
    if not evidences:
        return ["_None._"]
    lines = [
        "| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for ev in evidences:
        lines.append(
            f"| {_code(ev.evidence_id)} | {_code(ev.level)} | {_yes_no(ev.is_linked)} "
            f"| {_code(ev.independence)} | {_yes_no(ev.is_original_source)} "
            f"| {_codes(ev.group_ids)} | {_codes(ev.group_roles)} "
            f"| {_codes(ev.snapshot_ids)} | {_text_or_dash(ev.note)} |"
        )
    return lines


def _render_recovery(recovery: RecoverySummary) -> list[str]:
    lines = [
        "#### Recovery ladder",
        "",
        f"- **Settled rung:** {_code(recovery.settled_rung)}",
        f"- **Recovery evidence level:** {_code(recovery.evidence_level) if recovery.evidence_level else '—'}",
        f"- **Original source recovered:** {_yes_no(recovery.is_original_source)}",
        f"- **Target URLs:** {_codes(recovery.target_urls)}",
        "",
        "| Rung | Outcome | Availability | Method | Evidence | Snapshot | HTTP | Original | Detail |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for a in recovery.attempts:
        http = str(a.http_status) if a.http_status is not None else "—"
        lines.append(
            f"| {_code(a.rung)} | {_code(a.outcome)} | {_code(a.availability)} "
            f"| {_code(a.retrieval_method)} | {_code(a.evidence_id) if a.evidence_id else '—'} "
            f"| {_code(a.snapshot_id) if a.snapshot_id else '—'} | {http} "
            f"| {_yes_no(a.is_original_source)} | {_text_or_dash(a.detail)} |"
        )
    if recovery.failures:
        lines.extend(["", "Failures:", ""])
        for f in recovery.failures:
            http = f", HTTP {f.http_status}" if f.http_status is not None else ""
            provider = f", provider {_code(f.provider)}" if f.provider else ""
            suffix = f" — {_md_cell(f.detail)}" if f.detail else ""
            lines.append(
                f"- {_code(f.rung)}: {_code(f.failure_reason)} "
                f"({_code(f.availability)}{http}{provider}){suffix}"
            )
    lines.append("")
    return lines


def _render_claim(claim: ClaimReport) -> list[str]:
    gs = claim.group_summary
    lines = [
        f"### {claim.claim_id} — {claim.status}",
        "",
        f"> {_md_cell(claim.text)}",
        "",
        f"- **Conclusion:** {_md_cell(claim.conclusion.headline)} — {_md_cell(claim.conclusion.detail)}",
        f"- **Settled:** {_yes_no(claim.conclusion.is_settled)} | "
        f"**Affirmative:** {_yes_no(claim.conclusion.is_affirmative)}",
        f"- **Highest linked evidence level:** "
        f"{_code(claim.evidence_level) if claim.evidence_level else '— (none)'}",
        f"- **Linked captured-source evidence (E1+):** {_yes_no(claim.has_sourced_evidence)}",
        f"- **Source groups:** article_count={gs['article_count']} "
        f"independent_group_count={gs['independent_group_count']} "
        f"origin_groups={gs['origin_group_count']} "
        f"same_origin_copies={gs['same_origin_copy_count']} "
        f"contradicting={gs['contradicting_group_count']} "
        f"unknown={gs['unknown_group_count']}",
        "",
        "#### Supporting evidence (corroborating)",
        "",
        *_evidence_table([e for e in claim.evidences if e.stance == "supporting"]),
        "",
        "#### Contradicting evidence",
        "",
        *_evidence_table([e for e in claim.evidences if e.stance == "contradicting"]),
        "",
        "#### Unknown / unclassified evidence",
        "",
        *_evidence_table([e for e in claim.evidences if e.stance == "unknown"]),
        "",
        "#### Origin groups & source relations",
        "",
    ]
    if claim.groups:
        for group in claim.groups:
            urls = ", ".join(_md_cell(u) for u in group.canonical_urls) or "—"
            lines.append(
                f"- {_code(group.group_id)} (**{group.role}**, anchor {_code(group.anchor_snapshot_id)}): "
                f"snapshots {_codes(group.snapshot_ids)}; kinds {_codes(group.member_kinds)}; "
                f"evidence {_codes(group.evidence_ids)}; URLs: {urls}"
            )
    else:
        lines.append("- _No captured origin groups._")
    lines.append("")
    if claim.relations:
        lines.append("Effective I1 relations:")
        lines.append("")
        for rel in claim.relations:
            note = f" — {_md_cell(rel.note)}" if rel.note else ""
            lines.append(
                f"- {_code(rel.relation_id)}: {_code(rel.from_snapshot)} —`{rel.relation}` "
                f"(`{rel.independence}`)→ {_code(rel.to_snapshot)}{note}"
            )
        lines.append("")
    if claim.classifications:
        lines.append("I4 pairwise classifications:")
        lines.append("")
        for cls in claim.classifications:
            i1 = f" → `{cls.i1_relation}`" if cls.i1_relation else ""
            basis = f" ({_md_cell(cls.basis)})" if cls.basis else ""
            lines.append(
                f"- {_code(cls.from_snapshot)} → {_code(cls.to_snapshot)}: "
                f"`{cls.kind}` / `{cls.independence}`{i1}{basis}"
            )
        lines.append("")
    if claim.recovery is not None:
        lines.extend(_render_recovery(claim.recovery))
    lines.extend(["#### Unknowns", ""])
    if claim.unknowns:
        for item in claim.unknowns:
            refs = f" (evidence: {_codes(item.evidence_ids)})" if item.evidence_ids else ""
            lines.append(f"- **`{item.reason}`:** {_md_cell(item.detail)}{refs}")
    else:
        lines.append("- _None._")
    lines.append("")
    return lines


def render_markdown(document: InvestigationReportDocument) -> str:
    """Render the full I5 report to deterministic Markdown (trailing newline)."""
    if not isinstance(document, InvestigationReportDocument):
        raise TypeError("document must be an InvestigationReportDocument")
    req = document.request
    s = document.summary
    lines = [
        f"# Investigation Report — {document.report_id}",
        "",
        f"- **Schema:** {_code(document.schema)}",
        f"- **Investigation:** {_code(document.investigation_id)}",
        f"- **As of:** {_code(document.as_of)}",
        f"- **Generated at:** {_code(document.generated_at)}",
        f"- **Subject:** {_md_cell(req.subject)}",
        f"- **Question:** {_md_cell(req.question)}",
        f"- **Scope tags:** {_codes(req.scope_tags)}",
        "",
        "## Summary",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Total claims | {s.total_claims} |",
        f"| Verified | {s.verified} |",
        f"| Corroborated | {s.corroborated} |",
        f"| Refuted | {s.refuted} |",
        f"| Unresolved | {s.unresolved} |",
        f"| Unverified | {s.unverified} |",
        f"| Affirmative conclusions | {s.affirmative_conclusions} |",
        f"| Claims with unknowns | {s.claims_with_unknowns} |",
        f"| Total unknown items | {s.total_unknowns} |",
        f"| Evidence items | {s.evidence_count} |",
        f"| Captured snapshots (article_count) | {s.article_count} |",
        f"| Independent origin groups (independent_group_count) | {s.independent_group_count} |",
        f"| Origin groups | {s.origin_group_count} |",
        f"| Same-origin copies | {s.same_origin_copy_count} |",
        f"| Contradicting groups | {s.contradicting_group_count} |",
        f"| Unknown groups | {s.unknown_group_count} |",
        "",
        "## Claims",
        "",
    ]
    if document.claims:
        for claim in document.claims:
            lines.extend(_render_claim(claim))
    else:
        lines.extend(["_No claims under investigation._", ""])

    lines.extend(
        [
            "## Source Timeline",
            "",
            "Ordered by `captured_at`, then `archived_at`, then `retrieved_at`, then `snapshot_id` (all UTC).",
            "",
            "| Captured at | Archived at | Retrieved at | Snapshot | Source | Kind | Category | Availability | HTTP | Original | Group | Claims | Link |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    if document.timeline:
        for entry in document.timeline:
            http = str(entry.http_status) if entry.http_status is not None else "—"
            lines.append(
                f"| {_code(entry.captured_at)} | {_code(entry.archived_at) if entry.archived_at else '—'} "
                f"| {_code(entry.retrieved_at)} | {_code(entry.snapshot_id)} "
                f"| {_code(entry.source_id)} | {_code(entry.kind)} | {_code(entry.category)} "
                f"| {_code(entry.availability)} | {http} | {_yes_no(entry.is_original_source)} "
                f"| {_code(entry.group_id)} | {_codes(entry.claim_ids)} | {_md_cell(entry.uri)} |"
            )
    else:
        lines.append("| — | — | — | — | — | — | — | — | — | — | — | — | _No captured snapshots_ |")
    lines.append("")

    lines.extend(["## Report-level Source Relations", "", "### Explicit I1 relations", ""])
    if document.explicit_relations:
        for rel in document.explicit_relations:
            note = f" — {_md_cell(rel.note)}" if rel.note else ""
            lines.append(
                f"- {_code(rel.relation_id)}: {_code(rel.from_snapshot)} —`{rel.relation}` "
                f"(`{rel.independence}`)→ {_code(rel.to_snapshot)}{note}"
            )
    else:
        lines.append("- _None._")
    lines.extend(["", "### Effective I1 relations (including I4 same-origin stars)", ""])
    if document.effective_relations:
        for rel in document.effective_relations:
            note = f" — {_md_cell(rel.note)}" if rel.note else ""
            lines.append(
                f"- {_code(rel.relation_id)}: {_code(rel.from_snapshot)} —`{rel.relation}` "
                f"(`{rel.independence}`)→ {_code(rel.to_snapshot)}{note}"
            )
    else:
        lines.append("- _None._")
    lines.extend(["", "### I4 pairwise classifications", ""])
    if document.classifications:
        for cls in document.classifications:
            i1 = f" → `{cls.i1_relation}`" if cls.i1_relation else ""
            basis = f" ({_md_cell(cls.basis)})" if cls.basis else ""
            lines.append(
                f"- {_code(cls.from_snapshot)} → {_code(cls.to_snapshot)}: "
                f"`{cls.kind}` / `{cls.independence}`{i1}{basis}"
            )
    else:
        lines.append("- _None._")
    lines.append("")

    lines.extend(["## Unknowns Register", ""])
    if document.unknowns:
        for item in document.unknowns:
            refs = f" (evidence: {_codes(item.evidence_ids)})" if item.evidence_ids else ""
            lines.append(
                f"- {_code(item.claim_id)} — **`{item.reason}`:** {_md_cell(item.detail)}{refs}"
            )
    else:
        lines.append("- _None._")
    lines.extend(["", "## Artifact Digests", ""])
    if document.artifact_digests:
        for digest in document.artifact_digests:
            lines.append(f"- {_code(digest)}")
    else:
        lines.append("- _None._")
    lines.append("")
    return "\n".join(lines)


__all__ = ["render_markdown"]
