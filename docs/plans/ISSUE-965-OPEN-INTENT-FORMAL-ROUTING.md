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

#966 must define strict typed response variants before implementation. An
accepted receipt retains #957's receipt_id/question_id/job_id and immutable
replay semantics and adds the explicit version discriminator. Public responses
must not echo the raw question, caller/key/fingerprint HMAC, secret, internal
path or raw provider error. Logs follow #943 allowlists.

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
    "report-evidence-log-export-same-run", "public-error-no-sensitive-values"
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
