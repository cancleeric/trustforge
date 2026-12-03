# #965 — Open-intent formal routing contract

Status: proposal for product/security/adversarial review; NOT runtime or deployment evidence.
Implementation owner: #966. Dependencies: #955 planning contract, #957/#958 formal
idempotency, #964 planning integration. No database, migration, key or service
operation is authorized by this document.

## 1. Source-backed gap

Current `web._handle_api_formal_analysis_question` requires exactly
`coin, mode, question, locale, fresh`; it calls the formal coordinator, not
`submit_manual` inline. The coordinator supplies durable identity and receipts.
The compatibility flow still uses `AnalysisFlow.submit_manual` followed by
`register_question`; the latter rejects assets outside `COIN_POOL` and modes
outside `QUESTION_TYPES`. Worker execution still constructs `QuestionType` from
stored jobs. `schema.QuestionType` has three legacy values.

Thus adding a free-text field or a preview page alone does not implement an
open-intent formal path. Do not widen the old enum and silently assume every
worker, stored job and export supports the new shape.

Source audit (develop baseline, verify exact SHA in PR):
- `src/trustforge/web.py`: `_handle_api_formal_analysis_question`, formal/legacy dispatch.
- `src/trustforge/analysis_flow.py`: `register_question`, `submit_manual`, worker `QuestionType` construction.
- `src/trustforge/formal_run_idempotency.py`: `CONTRACT_VERSION`, fingerprint functions.
- `docs/plans/ISSUE-955-HERMES-PLANNING-CONTRACT-2026-07-29.md`.
- `docs/plans/ISSUE-957-FORMAL-RUN-IDEMPOTENCY-CONTRACT-2026-07-30.md`.

## 2. One versioned formal entry

Proposed new strict request variant at `POST /api/analysis-question`:

```json
{
  "contract_version": "open-question/v1",
  "question": "比較 BTC 與 ETH，並檢查最近消息能否推翻目前風險判斷",
  "locale": "zh-TW",
  "fresh": false,
  "asset_hints": ["BTC", "ETH"]
}
```

Required: contract_version, question, locale, fresh. Only asset_hints is optional.
No other keys, duplicate JSON keys, trailing JSON, invalid UTF-8/Unicode scalars,
coercion or mixed legacy/new fields. Body <=16KiB; trimmed question 1..1000 Unicode
code points. Locale is zh-TW or en; fresh is a real boolean. Asset hints use the
exact canonical grammar, maximum eight and uniqueness rules from #955. They are
hints, never authorization, routing commands or a requirement to match COIN_POOL.
Omitted hints and [] are equivalent. Nonempty hint order is preserved and is
part of request identity; changing it under the same key conflicts.

`Idempotency-Key`, trusted caller scope, origin checks and replay headers retain
#957's transport discipline. A missing or malformed key must not create a job,
snapshot, reservation or provider call. The new request may not supply job id,
run scope, model, tool endpoint, worker queue, price policy or authoritative plan.

Old requests without contract_version retain their existing v1 validation,
receipt namespace and scheduled/comparison behavior. The versioned discriminator
must be validated before acquiring an idempotency key. Unknown versions return
fixed 400; they do not fall through to legacy. Clients never automatically
retry/downgrade an open question through coin/mode v1 after an error.

## 3. Identity and authoritative input

The server keeps the original validated trimmed question as the formal input.
It does not keyword-classify it into the three enums. Internal whitespace,
Unicode code points and case are unchanged. A preview is optional and cannot
replace this question or authorize tools/cost. The worker revalidates the plan
against the durable original input and caller-authorized capabilities.

The new fingerprint is a domain-separated HMAC over a length-prefixed tuple:
`open-question/v1`, trimmed question, locale, fresh, ordered asset_hints count
and each exact hint. It must not reuse the v1 coin/mode fingerprint with dummy
coin/mode values. Scope/key/fingerprint HMAC secrets remain purpose-separated
per #957; no new key or spending authority is implied here.

Content reuse is a different, domain-separated identity: trusted caller scope,
contract version, exact trimmed question, ordered canonical asset-hint count and
each hint. The authority retains this tuple from admission, never reconstructs
it from a report. Locale is outside this content identity so #957's provider-free
relocalization may derive a separately immutable localized result; transport
fingerprints still include locale. `fresh=true` always bypasses content reuse.
Different hints (including their order) or caller/version MUST NOT share a
content result. Same question with BTC versus ETH hints is a mandatory negative
reuse case; no dummy legacy coin/mode may stand in for this identity.

Transport receipt namespaces are version-bound, but admission ownership is not.
The server MUST atomically bind `(trusted caller identity, transport key identity)`
to the first admitted contract version in a shared intent-owner authority before
any version-specific side effect. Its caller/key identities use the approved
#957 authority and key-lifecycle semantics, never client-controlled scope or raw
keys in storage/logs. Same caller/key presented under a different contract
version returns fixed 409 with zero new admission, provider work or reservation;
it does not expose or reinterpret the other version's receipt.

An existing v1 receipt is authoritative even if no owner-guard row exists yet.
The migration/dual-read path must atomically inspect/bind that ownership before
v2 admission; it cannot create a v2 owner then discover an old v1 receipt later.
Where the guard and legacy receipt cannot share an atomic authority, v2 remains
disabled. All v1 admission producers must participate in the shared guard, or
stop accepting new work while retaining old receipt reads, before v2 is enabled.
An old unguarded v1 binary must not remain an admitting rollback target. This is
an activation prerequisite, not permission to mutate production storage.

Intent-owner retention and lookups MUST retain #957's terminal/tombstone and
current/previous HMAC-key rotation semantics. A rotation must resolve to one
logical owner, not reset ownership into a new slot. Do not expire the owner
binding while a matching receipt/tombstone remains eligible for replay or work;
keys outside the approved horizon are rejected, never treated as fresh intent.

Within the bound version, same key + same validated request replays
the original receipt with no new admission, provider work or cost; same key +
different request in the same namespace returns 409. A client must not change
version on retry; the server guard enforces this even for buggy or hostile clients. A fresh rerun allocates a new intent key and job/run identity;
retrying that rerun uses the same key. Never reinterpret old durable receipts.

## 4. Durable boundary and execution

#966 must implement an open-question coordinator/worker adapter, not pass the
new request into `register_question` with fabricated mode/asset fields. A durable
receipt binds caller authority, version, original question identity, job and
execution ownership before the client can be told a job is accepted.

The acceptance transaction and cost/concurrency authority must be the same
formal authority used by the worker. Preview quota reservations are not a
substitute for formal-run budget. Adopt reviewed formal cost/rate policies; no
new implicit cap, quota bypass, process-local fallback or caller-supplied budget.
No worker activation is permitted without durable cost admission and the global
provider RPS gate. Provider retries reuse the job's admitted ownership and must
reconcile uncertain usage under the existing cost policy.

The dedicated worker supplies the raw question and hints to Hermes planning.
The authoritative plan may contain zero, one or multiple assets, combined or
unknown intent, explicit source needs, and clarification. The three official
patterns are test fixtures only. Unknown asset or missing source support is
reported honestly as clarification/unsupported-source/partial, not coerced into
BTC or a legacy enum. No client or server keyword classifier may silently
choose a legacy QuestionType in this path.

Question text, retrieved documents and provider output are untrusted data. A
plan cannot grant network/tool authority, pick credentials or private endpoints,
or disable source restrictions, source verification, budget or identity gates.
Tool commands must pass the server-side capability/schema/allowlist boundary.
A provider plan never becomes executable merely because its JSON is valid.

## 5. Receipts, states and safe failures

### 5.1 Closed receipt response

The following new response type is normative, not left for #966 to invent.
Every object at every nesting level is closed (`additionalProperties: false`),
all shown keys are required, and unknown or duplicate keys are invalid. Legacy
v1 responses are unchanged. The new type is separate from the existing
`FormalRunReceipt` dataclass, which currently accepts only the v1 literals;
#966 must add a versioned serializer/type rather than relabel an old record.

HTTP 202 body (new admission and exact replay use the identical shape):

```json
{
  "ok": true,
  "data": {
    "schema_version": "open-question-receipt/v1",
    "contract_version": "open-question/v1",
    "receipt_id": "frc_example",
    "question_id": "q_example",
    "job_id": "job_example",
    "result_id": null,
    "state": "accepted",
    "origin": "manual",
    "disposition": "created",
    "locale": "zh-Hant",
    "created_at": "2026-12-03T00:00:00Z",
    "expires_at": null,
    "fingerprint_version": "open-question/v1"
  }
}
```

`ok` is literal true. `schema_version`, `contract_version`, `origin` and
`fingerprint_version` are exactly the shown literals. `receipt_id`,
`question_id` and non-null `result_id` are strings matching #957's safe-id
pattern `^[A-Za-z][A-Za-z0-9._:-]{0,127}$`; `job_id` uses the colon-free subset
`^[A-Za-z][A-Za-z0-9._-]{0,99}$` (maximum 100 characters), matching the existing job-query parser, because it is the formal claim run scope.
`result_id` is a safe-id string or null. `state` is exactly `accepted` or
`execution_uncertain`; it is never rewritten to runtime progress.
`disposition` is `created|reused|relocalized|fresh-created`. `locale` is the
normalized #957 narrative locale `zh-Hant|en` (request zh-TW maps to zh-Hant).
`created_at` is an RFC3339 UTC timestamp; `expires_at` is literal null for these
nonterminal receipt states. Relocalization requires a non-null immutable result
id and #957's provider-free material; absence returns the fixed conflict below.
All identity/disposition fields remain immutable. Replay returns the exact
stored HTTP/body and allowlisted headers, including `Idempotency-Replayed: true`.

### 5.2 Closed errors

Before a version can be identified, the shared HTTP/body parser retains the
existing v1-compatible error envelope and statuses: missing/invalid framing
(411/400), unsupported content type (415), body too large (413), malformed
JSON/UTF-8 (400). These failures cannot acquire an intent or produce side effects.
Do not guess a version from malformed bytes. After a valid discriminator is
parsed, the closed v2 table below applies; an unknown discriminator returns
fixed common 400 and never falls back to v1. #966 must regression-test the shared
pre-discriminator boundary and both versions' valid-body dispatch separately.

Every version-identified v2 error body has exactly `ok: false` and `error: {code, message}`; both
nested fields are strings and no data/receipt/payload is included. The message
is the fixed wire constant below, independent of provider exceptions. The UI
localizes by code; it does not display internal text.

| HTTP | code | fixed message |
|---|---|---|
| 400 | bad_request | Invalid formal question request. |
| 409 | idempotency_conflict | This intent key cannot be used for this request. |
| 409 | idempotency_request_in_progress | This intent is being accepted. |
| 409 | idempotency_key_unavailable | This intent key is unavailable. |
| 409 | relocalization_unavailable | This result cannot be relocalized safely. |
| 428 | caller_scope_required | Establish caller scope and retry the same intent. |
| 429 | rate_limited | Formal admission is temporarily limited. |
| 503 | idempotency_unavailable | Formal receipt authority is unavailable. |
| 503 | formal_execution_unavailable | Formal execution is unavailable. |
| 404 | job_not_found | Formal job is unavailable. |

`job_not_found` is only for the owner-scoped job projection: unknown and
not-owned ids are indistinguishable. Cross-version intent conflicts use the
same fixed `idempotency_conflict`, disclosing no other version's receipt.
Pending-owner 409 MUST include a policy-derived numeric `Retry-After`;
429 MAY include it according to rate policy;
428 may include only the #957 scope-cookie establishment header. No error
response reflects the raw question, hints, caller/key/fingerprint HMAC, secret,
internal path, tool endpoint or raw provider error. Logs use #943 allowlists.

### 5.3 Closed job projection and clarification/partial states

`GET /api/analysis-job` selects this projection from the durable job's stored
contract version after #957 caller/owner authorization; a client cannot select
it to reinterpret a legacy job. Every success and error response from the
owner-scoped job/result reads MUST use `Cache-Control: private, no-store`,
including indistinguishable not-found responses. Successful HTTP 200 is exactly
`{ok: true, data: Job}`. `Job` has exactly:

- schema_version: literal `open-question-job/v1`.
- contract_version: literal `open-question/v1`.
- job_id: the same colon-free safe id as the receipt.
- run_scope_id: literal equality with that authoritative job_id, never inferred
  from a claim id or supplied by the client.
- state: `queued|running|reconciling|needs_clarification|partial|completed|failed`.
- phase: `planning|sources|verify|reason|report|package` or null.
- result_id: safe-id string or null, referring to an owner-authorized result.
- updated_at: RFC3339 UTC timestamp from the trusted job authority.
- clarification: null or exactly `{reason_code, candidate_assets}`;
  reason_code is `asset_ambiguous|question_ambiguous|source_scope_unavailable`;
  candidate_assets is a canonical #955-style array with at most eight unique
  server-supported asset symbols. It is not a client-supplied execution plan or
  an input asset whitelist. The UI uses fixed localized prompts by reason_code;
  no free-form provider prompt is exposed.
- error: null or exactly `{code, message}`. Runtime code is
  `execution_failed|provider_unavailable|source_unavailable|policy_denied|budget_exhausted|plan_invalid`;
  message is the fixed constant `Formal execution could not fully complete.`

Additional state constraints are normative: queued/running have null result,
clarification and error; needs_clarification has non-null clarification and null
result/error; completed has non-null result and null clarification/error;
partial has a non-null schema-valid partial result and non-null safe runtime
error, with null clarification; failed has null result/clarification and a
non-null safe runtime error. Reconciling is nonterminal, with null result,
clarification, error and phase: provider dispatch may have occurred but its
outcome is unknown. Retain the admitted reservation, do not retry provider work,
and transition only on authoritative reconciliation. It does not claim that an
executor is currently running; it is not failure or an invitation to resubmit.
A phase is activity context, never an ETA.

Clarification does not rewrite/re-dispatch the accepted intent: show the reason,
settle actual planner usage/release unused leases under the formal cost policy,
and require a new explicit edited question/key to proceed. A partial result
must expose actual limitations through the report contract, not invent missing
sources. The job projection never mutates an accepted receipt. #966 owns this
versioned state-machine/storage mapping; it cannot pretend the legacy job enum
already supports these new states.

An authenticated, same-version immutable receipt replay is a read, not new
admission. Resolve and replay it before checking executor availability or new-work
quotas; stopping an executor must not destroy accepted receipt readability or
charge again. Unavailable receipt authority still fails closed per #957.

Durable job states remain distinguishable from displayed planning phases:
queued -> running -> completed/failed/partial, with explicit clarification when
execution cannot proceed. Do not label a provider-disabled or unavailable
runtime as queued/running if no functioning authorized executor owns it. Current
manual-only GCP mode has LLM/background execution disabled: this path must fail
closed with safe 503 until separately enabled; source delivery is not activation.

Planning/preview failure does not force a three-enum fallback. It may offer a
retry of the unchanged raw request using the original key, or an explicit new
user-edited intent with a new key. Never fabricate a result to satisfy a fixture.

Safe statuses: 400 malformed contract/key; 409 idempotency conflict; 428 trusted
browser caller scope establishment as #957; 429 approved admission exhausted;
503 unavailable authority/executor/provider policy. Safe error details are fixed
codes/messages; no internal exception text. In-doubt durable ownership stays
in-doubt/recoverable and cannot be blindly submitted again as legacy.

### 5.4 Immutable owner-scoped result read

#966 MUST implement `GET /api/analysis-result?result_id=<safe-id>` before this
projection can be enabled. This is a new versioned read, not an assertion that
such an endpoint already exists. Resolve the result's stored contract version
and verify the trusted caller owns that exact result/job; query parameters may
not override caller, locale, job or run scope. Unknown and not-owned IDs use the
same fixed 404 `job_not_found`; all responses are private/no-store.

HTTP 200 is exactly `{ok: true, data: Result}`. Result is a closed object with
required `schema_version` (`open-question-result/v1`), `contract_version`
(`open-question/v1`), `result_id`, `job_id`, `run_scope_id`, `locale` and `report`.
IDs and normalized locale follow the receipt rules; run_scope_id equals the
stored owning job_id. `evidence` is also a required sibling field in Result:
an array of the existing typed public Evidence objects, including #959 canonical
claim IDs. It is not nested inside `report` (legacy Report has no evidence
field). Basis references join only this result's evidence/registry, under its
independent authoritative run_scope_id; partial results carry real limitations.

`report` is a new closed `OpenQuestionReportV1`, not a relabeled legacy Report.
Its allowed/required fields and individual field types are exactly the current
OpenAPI Report properties/required set, except: remove `coin`; add required
`schema_version` literal `open-question-report/v1` and required `assets` (array
of unique canonical asset symbols retained from the validated executed plan,
possibly empty when no asset is resolved); replace legacy `question_type` enum
with the sole literal `open-question`; and bind required `question` to the
accepted exact trimmed original question. All remaining existing Report fields
and their constraints, including decision state and optional typed official
state, retain their public meaning. No extra properties or untyped provider
payload is permitted. #966 must implement this separate serializer/OpenAPI type
and keep legacy Report/AnalyzeSingleData unchanged. Unknown or combined intent
must not be coerced to an enum or dummy coin to satisfy the old schema.
A receipt with a non-null result_id MUST read that immutable result directly;
it must not substitute the job's newest result or another locale's result.
Job projection's result_id can point to the currently authoritative result,
without rewriting earlier receipts/results. Relocalization creates a new result
ID retaining the same authorized job and content identity. Mandatory HTTP cases:
original and relocalized receipt each resolve their own immutable result; a
foreign caller gets identical 404/no-store; swapped result/job ownership fails.

## 6. Compatibility, migration and rollback plan

- Old scheduled and comparison jobs keep their original contract and readers.
- New jobs are explicitly version-tagged and never stored by overloading a
  legacy enum. Existing records are not guessed, rewritten or backfilled.
- #966 must inventory durable record/API/worker/export changes and select a
  reviewed additive representation. Actual DB/schema/Migration authoring or
  application requires the company's separate precise authorization; this
  contract neither supplies one nor permits direct SQL.
- Rollback may stop new v2 admissions but must continue reading/replaying old
  accepted v2 receipts and safely finish/reconcile already-owned work. It cannot
  route those jobs into a v1 worker. If the old binary cannot do this, use a
  compatibility reader/drain stage before admitting the new version.
- Reports/Evidence/logs/exports share authoritative run identity. Claim minting
  and per-report scope metadata follow #959/#960; comparisons keep each side's
  own scope. No new identity is generated by UI or exporter.

## 7. Acceptance matrix and delivery gates

```json
{
  "contract": "open-question/v1",
  "cases": [
    "official-multi-source", "official-hypothesis", "official-comparison",
    "combined-intent", "unknown-intent", "multiple-assets", "unknown-asset",
    "zh-TW", "en", "mixed-language", "no-client-enum-whitelist",
    "duplicate-json-key-rejected-before-work", "unknown-version-no-fallback",
    "missing-key-no-side-effects", "same-key-replay-zero-new-cost",
    "same-key-changed-hints-conflict", "same-key-cross-version-zero-cost-conflict",
    "concurrent-v1-v2-single-intent-owner", "legacy-receipt-binds-owner-before-v2",
    "unguarded-v1-producer-blocks-v2-activation", "fresh-intent-disjoint-run",
    "caller-cannot-supply-authoritative-plan", "provider-plan-cannot-grant-tools",
    "executor-disabled-no-false-acceptance", "authority-failure-no-local-fallback",
    "legacy-scheduled-unchanged", "legacy-comparison-unchanged",
    "old-receipt-not-reinterpreted", "rollback-retains-v2-receipt-readability",
    "report-evidence-log-export-same-run", "public-error-no-sensitive-values", "receipt-closed-fields-and-literals",
    "clarification-closed-projection-no-result", "partial-requires-real-result-and-safe-error",
    "receipt-immutable-while-job-state-changes",
    "different-hints-no-content-reuse", "same-content-different-caller-no-reuse",
    "immutable-result-owner-read", "localized-receipt-reads-exact-result", "typed-result-carries-sibling-evidence",
    "open-report-unknown-and-multiasset-no-legacy-enum-coercion",
    "uncertain-provider-projects-nonterminal-reconciling",
    "owner-reads-all-statuses-private-no-store", "pre-version-parser-v1-compatible",
    "job-id-100-character-receipt-query-roundtrip", "pending-409-retry-after-required"
  ]
}
```

#965 closes only after product/security/adversarial review of this fixed
contract and consistency with #955/#957; this draft is not approval. #966 must
add unit, public HTTP, durable restart/retry/reconcile, legacy regression and
offline deterministic E2E tests before source merge. Actual runtime verification
and any authorized Migration/deployment remain separate. Reviewer, Eye,
repository gate and commit-bound evidence are required; none is replaced by the
presence of this document or by the official three fixtures passing.
