# AIMS CAPA And Management Review

| Field | Value |
| --- | --- |
| Document ID | AIMS-CAPA-001 |
| Version / status | 0.2-draft / draft, unapproved, non-effective |
| Owner / approver | AIMS manager pending / CEO, CISO, CPO approval pending |
| Approval record / effective date | pending / not applicable (draft) |
| Review cadence / next review | management review and after material finding closure / set on approval |
| Classification | internal draft |
| Change summary / supersedes | expands issue #1245 CAPA register, effectiveness and management review loop / v0.1 draft |
| Repository path | `docs/aims/10-capa/capa-and-management-review.md` |

This document defines the draft corrective-action loop. It does not close any real finding until containment, correction, corrective action, effectiveness review and closure approval evidence exist.

## CAPA Register

<a id="draft-capa-register"></a>


| CAPA ID | Source | Severity | Containment | Root cause | Correction | Corrective action | Effectiveness review | Closure approval | Owner | Due date | Status | Evidence URI |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| AIMS-CAPA-0001 | AIMS-FIND-0001 | P2 | Draft documents are explicitly marked unapproved and non-effective | AIMS work packages initially had skeleton documents with incomplete traceability | Add role, risk, lifecycle, measurement, audit, CAPA and SoA traceability fields | Complete independent review after dependencies merge and owners are assigned | pending; cannot verify until approved documents are used | pending CEO / independent auditor | AIMS manager pending | pending | open readiness exercise | this PR and #1242-#1246 |
| AIMS-CAPA-0002 | AIMS-RISK-0001 | P0 (re-graded by #1244 band: inherent 16) | Reports must not claim source diversity without source-kind evidence | Rich snapshots can degrade into narrow report claims | Implement source-kind distribution tests and report disclosure in #1340 | Add regression to prevent sparse-data abstain regression | pending implementation | pending CEO / independent auditor | Product owner | 2027-03-09 (aligned with AIMS-RISK-0001; tracks #1340) | planned | `https://github.com/cancleeric/trustforge/issues/1340` |
| AIMS-CAPA-0003 | AIMS-RISK-0002 | P0 legal (re-graded by #1244 band: inherent 15) | External EN/EU claims remain draft/gap-assessment only | Licensed legal source and counsel disposition unavailable | Maintain prohibited-claim guardrail in support and EU overlay docs | Counsel review before any effective or external publication | pending legal review | pending CEO / Compliance Counsel | Compliance Counsel | 2027-01-09 or on licensed-source access, whichever first (aligned with AIMS-RISK-0002) | blocked | `docs/aims/03-eu-ai-act/en-18286-qms-overlay.md` |
| AIMS-CAPA-2026-001 | develop regression found during #1426 implementation (2026-12-09) | P1 | Affected suites identified and the failing path isolated to the sqlite test backend before further merges (#1521 follow-up) | #1517 postgres port rewrote `MAX` to `GREATEST` for the pg runtime without registering an equivalent on the sqlite test path; separately, #1445 (`src/agent_platform_kit/`) and `Dockerfile.worker` landed without package-ownership manifest entries — the shared process gap is that merged PRs were not re-validated against the full local gate on develop | sqlite connections now register an equivalent `GREATEST` scalar (PG NULL semantics); `agent-platform-kit` registered in `qa/package-ownership.json` with dependency-free boundary; `Dockerfile*` glob covers worker variants | Regression tests: matrix flow test green again; `test_package_test_selection` 23 green; flow-level lineage test added so the covered path cannot silently rot; independent post-hoc review APPROVE recorded at PR #1533 comment (2026-12-09, reviewer independent of authorship, with re-run evidence 70+17 passed) | verified 2026-12-09 by an independent reviewer (not the author): re-ran test_analysis_flow + test_package_test_selection (70 passed) and test_report_lineage_contract (17 passed) on develop 9f4c6402; original author-side evidence: 797-test sweep green at PR #1533 merge, frontend 787 green at merge / 792 after #1433 (PR #1538); no recurrence in subsequent PRs #1534-#1542 | accountable-executive merge of PR #1533 (2026-12-09) | Engineering owner | 2026-12-09 (completed) | closed | `https://github.com/cancleeric/trustforge/pull/1533` |

| CAPA-DRILL-001 | tabletop drill (source finding pending approval) | P2 drill | pending | pending | pending | pending | pending | pending | owner pending | pending | planned | pending |

CAPA severity follows the source risk's inherent band unless an independently justified deviation is recorded with an approver. AIMS-CAPA-0002 and AIMS-CAPA-0003 are P0 under the #1244 grading band; their owner/due-date obligations follow the P0 rules in `docs/aims/03-risk/risk-methodology-and-register.md` (missing owner or due date counts as overdue until corrected). AIMS-RISK-0005 and AIMS-RISK-0008 are P0 risks without a dedicated CAPA row yet — their treatment is tracked in the risk register until a finding opens a CAPA.

Rules carried over from the superseded register draft:

- A drill CAPA must be visibly marked as drill evidence and must not replace a real finding.
- P0 CAPA cannot be closed without containment, root cause, correction, corrective action, effectiveness review, and accountable approval.
- Overdue P0 CAPA count must remain visible in the management review pack.
- Severity downgrades require rationale and approver; silent downgrade is prohibited.

## Management Review Pack

| Review area | Required input | Decision needed | Evidence URI | Status |
| --- | --- | --- | --- | --- |
| KPI | KPI values, missing-data notes, trends, unreplayable sample count | approve targets, resource needs and corrective actions | `docs/aims/08-measurement/kpi-and-monitoring-register.md` | planned |
| Risk | P0/P1 risks, accepted risks, residual-risk changes, revocation triggers | accept, mitigate, avoid, transfer or monitor with owner and review date | `docs/aims/03-risk/risk-methodology-and-register.md` | planned |
| Audit | findings, independence record, scope gaps, unresolved reviewer comments | approve audit plan and CAPA requirements | `docs/aims/09-audit/audit-programme-and-report.md` | planned |
| CAPA | overdue actions, effectiveness review, closure requests | approve closure, extend due date with rationale, or escalate | this document | planned |
| Incidents | incident trends, unresolved containment, external communication needs | assign resources and legal/customer action | pending incident log | planned |
| Resources | owner vacancies, tooling, legal-text access, reviewer capacity | appoint owners and fund blockers | issue #1264; #1242 role register | planned |

## Closure Rules

- CAPA closure requires evidence that correction and corrective action were implemented and independently reviewed.
- A CAPA cannot close only because a document exists; the effectiveness review must show the corrected process was used.
- Legal, security or cost CAPA requires the corresponding reviewer before closure.
- Management review must record decisions, owner, due date, and evidence URI for every unresolved P0/P1 item.

## Minimum Review Outcome

A management review may conclude only one of:

- `readiness exercise incomplete`
- `ready for independent gap assessment`
- `ready for controlled implementation planning`
- `not ready`

It must not state prohibited claims (`certified`, `compliant`, `conformant`, or effective) unless separately approved by the required reviewers with commit-bound evidence.

## Management Review Record MR-2026-001 (readiness exercise, 2026-12-09)

Inputs reviewed: KPI register baselines (KPI-CAPA-001 measured 0 overdue on 2026-12-09; other KPIs `not measured` pending owners), risk register re-graded under the #1244 band (4 P0 / 4 P1, escalation record in PR #1541), audit readiness exercise AUD-RE-001 (`docs/aims/09-audit/audit-programme-and-report.md`), CAPA register including the closed AIMS-CAPA-2026-001 lifecycle, tabletop record AIMS-TT-0001, and the #1242 approved communication-control document.

Decision: `readiness exercise incomplete` — role assignments, most document approvals, independent audit, and KPI owners remain pending; the evidence machinery (registers, tabletop replay, CAPA lifecycle, review records) is demonstrated but not yet operating under named owners.

Follow-ups: CEO role-binding for AIMS manager / independent auditor; #1340 disclosure work (AIMS-CAPA-0002); licensed EN 18286 source access (AIMS-CAPA-0003).
