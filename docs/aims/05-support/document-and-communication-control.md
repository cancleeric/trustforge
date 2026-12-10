# AIMS Document And Communication Control

| Field | Value |
| --- | --- |
| Document ID | AIMS-SUPPORT-DOC-COMM-001 |
| Version / status | 1.0 / approved-effective |
| Owner / approver | AIMS manager pending (operational duty remains unassigned) / approved by the accountable executive via the merge of the approval-record PR, after completed Product (gray), Security (harper), and Compliance review rounds recorded in PR #1539 |
| Approval record / effective date | PR #1539 (review rounds + findings disposition) and its approval-record follow-up PR (executive merge = approval act) / 2026-12-09 |
| Review cadence / next review | annual and on material AIMS change / 2027-12-09 |
| Classification | internal |
| Change summary / supersedes | approved after #1242 four-round review closed all P1/P2 findings / supersedes 0.2-draft |
| Repository path | `docs/aims/05-support/document-and-communication-control.md` |

This document controls AIMS communications and documents. Prohibited: `conformity` claims until the relevant standard text, role classification, review findings, and authorized approvals exist. Approval covers this control text only — it does not certify competence or training completion, does not establish conformance to ISO/IEC 42001, and the AIMS manager role remains unassigned.

## Communication Matrix

| Event | Audience | Owner | Approver | Channel | Deadline | Evidence URI | Required wording boundary |
| --- | --- | --- | --- | --- | --- | --- | --- |
| AIMS policy or scope change | AIMS roles and affected internal owners | AIMS manager | CEO | repository PR and internal announcement | before effective date | PR URL plus approval record | state whether the change is draft, approved, or obsolete |
| Material AI system behavior or lifecycle-control change | Product, engineering, security, compliance | Engineering owner | Product owner and CISO when security-impacting | PR, release note, management-review pack | before release gate | linked issue/PR, test evidence, lifecycle row | do not claim operational effectiveness without test/replay evidence |
| Material AI incident or evidence-integrity issue | Executive, security, product, legal; external parties only when legally required | Security owner | CISO and Compliance Counsel (deputy order: security owner delegates to a named alternate when the CISO is unavailable or is the subject of the investigation; conflict-of-interest reports bypass to the accountable executive) | incident channel, legal-approved external notice if required | evidence-integrity or security-material incidents: internal notice within 4 hours of the security owner recording awareness (detection or reasonable suspicion, not post-investigation confirmation); other material incidents: within 1 business day of recorded awareness | incident record, containment record, CAPA link | external notice must be legally approved and fact-bound; upon the internal notice, Compliance Counsel must record (a) the awareness timestamp, (b) whether statutory reporting (e.g., EU AI Act Article 73, 2/10/15-day tiers) or other legal notification duties apply, and (c) the applicable outer deadline — the legal-approval workflow must not delay a statutory report; if approval cannot complete in time, escalate to the accountable executive with the deadline stated |
| Risk acceptance or residual-risk change | Accountable executive and affected control owners | Risk owner | CEO plus CISO/CPO by risk type | risk register and management-review pack | before risk is treated as accepted | risk row, acceptance approval, review date | accepted risk must include revocation condition |
| External ISO/IEC 42001, EN 18286, EU AI Act, certification, compliance, or CE-related statement | Intended external audience | Compliance reviewer | CPO, Compliance Counsel and CEO (RACI countersign per `docs/aims/02-policy/roles-raci-and-risk-acceptance.md`; missing any required countersign blocks publication) | approved publication channel only | before publication | legal source review, approved text, approval timestamp | before a certificate is issued, external materials may describe only the artifact's status using this closed list: `draft`, `gap assessment`, `readiness artifact`, `certification preparation`. The following claims — qualified or not — are prohibited: `certified`, `compliant`, `conforms`, `conformant`, `CE-ready`, `aligned with`, `designed to meet`, `built to`, `implements`, `follows`, `adopts`, `based on` (a standard/regulation), `X-ready` (e.g. `EU AI Act ready`), any equivalent unqualified external `conformity` claim, and any use of certification marks/logos/badges applied to the product or system. This list is the single source; `docs/aims/soa/statement-of-applicability.md` and the CAPA non-claims section apply the same list |

## Document Control Rules

| Control area | Rule | Evidence URI |
| --- | --- | --- |
| Naming | AIMS documents use stable paths under `docs/aims/` and a `Document ID` that does not change between versions. | repository path and PR URL |
| Version | Drafts use `0.x-draft`; approved documents use an approved version and effective date; obsolete documents retain superseded version metadata. | document header and approval record |
| Approval | No document is effective until approver, approval date, effective date, and review cadence are filled. | signed approval or PR review URI |
| Change control | Material changes require rationale, affected documents, reviewer list, and disposition of findings. | PR body or change record |
| Retention | Approved and obsolete records must keep exact content, approval evidence, superseding link, and access decision. | repository history or controlled archive URI |
| Access | Public repository documents must not contain secrets, personal training records, proprietary standard text, or confidential legal advice. | reviewer checklist |
| Obsolete handling | Obsolete documents must be marked with the controlled vocabulary of `docs/aims/02-policy/document-control.md` (`superseded` or `withdrawn`), cite the replacement, and remain discoverable for audit. | obsolete marker and superseding URI |
| External-origin documents | Licensed standards, legal opinions, and regulator correspondence are identified with source, version/date, and license basis; stored in an access-controlled location cited by URI; currency re-verified at each review or upon source update. | controlled archive URI plus license record |
| Evidence URI boundary | Evidence URIs in public AIMS documents must be repository-relative paths or de-identified references only; URLs containing credentials, query tokens, internal hostnames, or paths into confidential legal/security material are prohibited — sensitive evidence stays in the access-controlled store and the document records only the access decision. | reviewer checklist (below) |
| Boundary enforcement | The no-secrets/no-PII/no-standard-text rule is enforced by the repository pre-push gate (secret scanning) plus the PR review checklist in this directory; the machine-readable document registry (ID → current version/status/approval URI, with CI consistency checks) is `planned` — until it exists, header status remains self-declared and reviewers must verify approval records manually. | `.githooks/pre-push`; PR review record |

## External Claims Guardrail

Until the relevant certificate is issued and Compliance Counsel plus the accountable executive have approved the exact claim text, TrustForge may say only that an artifact is a `draft`, `gap assessment`, `readiness artifact`, or `certification preparation` record — a closed list describing the artifact's status, never the product's conformity. This applies to web copy, reports, sales material, README text, and customer-facing status messages.
