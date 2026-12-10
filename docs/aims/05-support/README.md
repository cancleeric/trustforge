# AIMS support controls

| Field | Value |
|---|---|
| Document ID | AIMS-SUPPORT-README-001 |
| Version / status | 0.1-draft / draft, unapproved, non-effective |
| Owner / approver | CEO assignment pending / CEO approval pending |
| Approval record / effective date | pending / not-applicable (draft) |
| Review cadence / next review | set on approval / set on approval |
| Classification | internal-draft |
| Change summary / supersedes | establish AIMS support-control index / not-applicable (initial draft) |
| Repository path | `docs/aims/05-support/README.md` |

Status: **draft / unapproved / non-effective**

This directory defines the support-control evidence expected for TrustForge. It
does not claim ISO/IEC 42001 certification or that a control is operating merely
because a document exists.

## Required state vocabulary

Use only `planned`, `completed`, or `verified` for training. `completed` requires
a dated attendance record; `verified` additionally requires evidence that the
learning objective was assessed. Unknown facts remain `TBD` and are not inferred.

For AIMS roles, use only `planned`, `active`, `suspended`, or `blocked`.
`active` requires a named owner, a real review date, and a replayable evidence
URI; `blocked` requires the blocking dependency and its owner to be recorded.
Document lifecycle states follow `docs/aims/02-policy/document-control.md`
(`draft-unapproved`, `in-review`, `approved-effective`, `superseded`,
`withdrawn`) — this directory does not define its own document states.

## Evidence set

- `document-lifecycle-trace.md`: draft -> review -> approved/superseded/withdrawn
trace fields and the first planned demonstration slot.
- `competency-and-training-register.md`: role requirements, gaps, actions, owners,
  review dates, and training evidence.
- `document-and-communication-control.md`: lifecycle, retention, access, obsolete
  handling, communication approval, and evidence URI rules.

Approval requires Product, Security, and Compliance review. Public statements
about certification, compliance, conformity, or regulatory status require
Compliance approval before publication.
