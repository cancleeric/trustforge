# AIMS Statement Of Applicability And Readiness Review

| Field | Value |
| --- | --- |
| Document ID | AIMS-SOA-001 |
| Version / status | 0.3-draft / draft, unapproved, non-effective |
| Owner / approver | Compliance owner pending / CEO, Compliance Counsel, CISO, CPO approval pending |
| Approval record / effective date | pending / not applicable (draft) |
| Review cadence / next review | annual and before certification assessment / set on approval |
| Classification | internal draft |
| Change summary / supersedes | integrates #1242-#1245 executed evidence, traceability matrix, repeatable consistency check, and refreshed gap review for issue #1246 / v0.2 draft |
| Repository path | `docs/aims/soa/statement-of-applicability.md` |

This draft supports issues #1246 and #1264. It does not copy ISO/IEC 42001 or EN 18286 text. A compliance owner must review a lawfully obtained current standard before any control disposition becomes effective.

## Statement Of Applicability

| SoA ID | Requirement area | Applicability | Rationale | Owner | Disposition | Evidence URI | Review dates |
| --- | --- | --- | --- | --- | --- | --- | --- |
| AIMS-SOA-0001 | AIMS scope, stakeholders and system inventory | applicable draft | TrustForge operates AI-assisted market-analysis workflows that need bounded scope and affected-party records | AIMS manager pending | aligned draft | `docs/aims/01-scope/scope.md`; `docs/aims/02-policy/ai-system-inventory.md` | 2027-03-09 (scheduled at #1246 closeout) |
| AIMS-SOA-0002 | Policy, roles, RACI and risk acceptance | applicable draft | AIMS decisions require accountable executive, product, security, compliance and audit roles | CEO pending | partial implementation | `docs/aims/02-policy/ai-policy.md`; `docs/aims/02-policy/roles-raci-and-risk-acceptance.md` | 2027-03-09 (scheduled at #1246 closeout) |
| AIMS-SOA-0003 | Risk and impact assessment | applicable draft | AI outputs may affect customers, evidence integrity, security, legal claims and operating decisions | Risk owner pending | partial implementation | `docs/aims/03-risk/risk-methodology-and-register.md`; `docs/aims/04-impact/impact-assessment.md` | 2027-03-09 (scheduled at #1246 closeout) |
| AIMS-SOA-0004 | Support: competence, training, communication and document control | applicable | Roles, training evidence and external claim controls are required before operation or assessment | AIMS manager (role) | partial implementation — `document-and-communication-control.md` v1.0 approved-effective (PR #1540); register reviewed with scheduled dates | `docs/aims/05-support/competency-and-training-register.md`; `docs/aims/05-support/document-and-communication-control.md` | 2027-03-09 (scheduled at #1246 closeout) |
| AIMS-SOA-0005 | AI lifecycle and supplier/source controls | applicable | Source/model/provider behavior must be traceable through design, validation, operation and retirement | Engineering owner (role) | partial implementation — AIMS-TT-0001 executed with committed reproduction script; human oversight authority mapped to implemented mechanisms | `docs/aims/06-lifecycle/lifecycle-control-matrix.md`; `docs/aims/06-lifecycle/tabletop-aims-tt-0001.md`; `docs/aims/07-suppliers/supplier-and-source-cards.md`; `scripts/aims_tabletop_tt0001.py` | 2027-03-09 (scheduled at #1246 closeout) |
| AIMS-SOA-0006 | Measurement, audit, CAPA and management review | applicable | Effectiveness claims require KPIs, independent audit, findings, CAPA and management decisions | Independent auditor pending (readiness exercises executed) | partial implementation — KPI-CAPA-001 baseline measured; AUD-RE-001 executed with dispositioned findings; AIMS-CAPA-2026-001 closed with independent review; MR-2026-001 recorded | `docs/aims/08-measurement/kpi-and-monitoring-register.md`; `docs/aims/09-audit/audit-programme-and-report.md`; `docs/aims/10-capa/capa-and-management-review.md` | 2027-03-09 (scheduled at #1246 closeout) |
| AIMS-SOA-0007 | EU AI Act / EN 18286 overlay | applicability pending | Intended purpose, operator role, risk classification and legal text status are not approved | Compliance Counsel pending | delegated gap assessment | `docs/aims/03-eu-ai-act/README.md`; `docs/aims/03-eu-ai-act/en-18286-qms-overlay.md` | pending licensed source |

Excluded controls must include a concrete rationale and approver. Lack of evidence is a gap, not a reason to mark a control not applicable.

## Evidence Index

| Evidence set | Primary documents | Current status | Missing evidence |
| --- | --- | --- | --- |
| Governance baseline | `docs/aims/README.md`; `docs/aims/01-scope/scope.md`; `docs/aims/02-policy/roles-raci-and-risk-acceptance.md` | draft | named owners, approvals, effective dates |
| Support package | `docs/aims/05-support/competency-and-training-register.md`; `docs/aims/05-support/document-and-communication-control.md`; `docs/aims/05-support/document-lifecycle-trace.md` | aligned draft | training completion/verification records, approver evidence |
| Lifecycle package | `docs/aims/06-lifecycle/lifecycle-control-matrix.md`; `docs/aims/07-suppliers/supplier-and-source-cards.md` | partial implementation | runtime replay evidence and independent effectiveness review |
| Measurement package | `docs/aims/08-measurement/kpi-and-monitoring-register.md`; `docs/aims/09-audit/audit-programme-and-report.md`; `docs/aims/10-capa/capa-and-management-review.md` | aligned draft | KPI baselines, first audit, CAPA effectiveness review |
| EU AI Act overlay | `docs/aims/03-eu-ai-act/applicability-and-classification.md`; `docs/aims/03-eu-ai-act/en-18286-qms-overlay.md` | blocked / delegated gap assessment | licensed EN 18286 text, official bibliographic/OJ status, counsel disposition |

## Traceability Matrix

Control-area trace across SoA ↔ risk ↔ impact ↔ lifecycle ↔ audit/CAPA (all IDs resolvable in the cited registers):

| SoA row | Risk rows | Impact rows | Lifecycle controls | Audit / CAPA |
| --- | --- | --- | --- | --- |
| AIMS-SOA-0001 scope/inventory | AIMS-RISK-0002 | AIMS-IMP-0002 | AIMS-LIFE-DES-001 | AUD-GOV-001 (planned); AIMS-FIND-0001 |
| AIMS-SOA-0002 policy/roles | AIMS-RISK-0003 | AIMS-IMP-0003 | AIMS-LIFE-REL-001 | AUD-RE-001; AIMS-CAPA-0001 |
| AIMS-SOA-0003 risk/impact | register itself | AIMS-IMP-0001..0008 | AIMS-LIFE-CHG-001 | AUD-MEAS-001 (planned) |
| AIMS-SOA-0004 support | AIMS-RISK-0003 | AIMS-IMP-0003 | AIMS-LIFE-RET-001 | AUD-RE-001 findings 001..003 (closed) |
| AIMS-SOA-0005 lifecycle/suppliers | AIMS-RISK-0001, 0006, 0007 | AIMS-IMP-0001, 0005, 0006 | AIMS-LIFE-DAT/OPS/MON-001; AIMS-TT-0001 | AIMS-CAPA-0002, AIMS-CAPA-2026-001 (closed) |
| AIMS-SOA-0006 measurement/CAPA | AIMS-RISK-0004, 0008 | AIMS-IMP-0004, 0007 | AIMS-LIFE-MON/INC-001 | AUD-RE-001; AIMS-CAPA-2026-001; MR-2026-001 |
| AIMS-SOA-0007 EU overlay | AIMS-RISK-0002 | AIMS-IMP-0002 | AIMS-LIFE-REL-001 (claims gate) | AIMS-CAPA-0003 (blocked) |

## Repeatable Consistency Check

`scripts/aims_consistency_check.py` re-verifies, on demand: broken repository references in controlled AIMS documents, required metadata fields (Document ID / Version / Owner), and forbidden external-claim words outside prohibition contexts. Last run at #1246 closeout (2026-12-09): 25 controlled documents, no failures, no warnings. The three superseded drafts are excluded from checks and marked in-file.

## Readiness Gap Review

| Gap ID | Category | Gap | Blocker | Disposition |
| --- | --- | --- | --- | --- |
| AIMS-GAP-0001 | Owner / approval | Most owners, approvers, review dates and effective dates remain pending | CEO assignment and governance approval | delegated gap assessment |
| AIMS-GAP-0002 | Legal text | EN 18286 licensed text and official status are not available in this repository | company-licensed authoritative copy and Compliance Counsel review | delegated gap assessment |
| AIMS-GAP-0003 | Evidence | Several controls are documented but lack replayable runtime or audit evidence — narrowed 2026-12-09: lineage/snapshot/evidence-hash/connector-boundary/retry-DLQ controls now have replayable tests (#1426/#1427/#1428/#1429/#1430), AIMS-TT-0001 replay script, AUD-RE-001 executed, one CAPA closed with independent review; remaining: KPI owners, first formal audit, production-side effectiveness samples | issue-specific implementation PRs, tests and first audit | certification preparation |
| AIMS-GAP-0004 | External assessment | No certification body or independent auditor has approved the AIMS | external assessment engagement | certification preparation |
| AIMS-GAP-0005 | Public claims | External statements can become misleading if draft status is omitted | counsel-approved exact text and communication-control approval | aligned draft |

## Disposition Boundary

The allowed disposition values in this draft are `aligned draft`, `partial implementation`, `delegated gap assessment`, `certification preparation`, `blocked`, and `not applicable with approved rationale`. The values `certified`, `compliant`, `conformant`, `CE-ready`, or equivalent unqualified external claims are prohibited until the applicable legal, auditor and executive approvals exist.
