# #965 — Open-intent formal routing contract

Contract candidate for product, security and adversarial review. Source audit
bound to develop `9932cbaae6ec77fad425f7e0e47dddf35f002c9b`. Implementation
owner is #966. The planning and idempotency contracts in #955 and #957 are closed.
The prerequisite implementation and preview integration issues #958 and #964
are also closed. #966 must integrate against their existing interfaces.
Database work, key changes and production activation require their own
authorization and acceptance evidence.

## 1. Source-backed gap

Current `web._handle_api_formal_analysis_question` requires exactly
`coin, mode, question, locale, fresh`. It calls the formal coordinator, which
supplies durable identity and receipts. The separate non-HTTP compatibility
helper calls `AnalysisFlow.submit_manual`, which uses `register_question`.
That method requires an asset from `COIN_POOL` and a mode from `QUESTION_TYPES`.
Worker execution still constructs the three-value `schema.QuestionType` from
stored jobs.

PR #1372 added the Phase A compiler in `src/trustforge/analysis_intent.py`.
It validates operations against a typed capability registry, computes answer
coverage, and has a deterministic fallback for invalid parser output. Its
product execution, HTTP integration and production enablement belong to later
phases. The compiler's template metadata and keyword-based fallback can suggest
operations. Admission and formal routing must accept any valid contract input
regardless of template or fallback classification. The compiler's internal
template and capability identifiers describe proposed work and are separate
from the HTTP transport version.

Source audit includes the following files.

- `src/trustforge/web.py` defines `_handle_api_formal_analysis_question` and the separate compatibility helper.
- `src/trustforge/analysis_flow.py` defines `register_question`, `submit_manual` and job execution.
- `src/trustforge/formal_run_idempotency.py` defines `CONTRACT_VERSION` and the fingerprint functions.
- [#955 planning contract](ISSUE-955-HERMES-PLANNING-CONTRACT-2026-07-29.md)
  and [#957 idempotency contract](ISSUE-957-FORMAL-RUN-IDEMPOTENCY-CONTRACT-2026-07-30.md).
- [Phase A plan](PLAN-OPEN-INTENT-COMPILER-CAPABILITY-COMPOSITION-2026-08-02.md)
  and [merged compiler PR #1372](https://github.com/cancleeric/trustforge/pull/1372).

## 2. One versioned formal entry

The proposed request variant uses `POST /api/analysis-question`.

```json
{
  "contract_version": "analysis-question/v2",
  "question": "比較 BTC 與 ETH，並檢查最近消息能否推翻目前風險判斷",
  "locale": "zh-TW",
  "fresh": false,
  "asset_hints": ["BTC", "ETH"]
}
```

The four required keys are `contract_version`, `question`, `locale` and `fresh`.
Only `asset_hints` is optional. Accept a UTF-8 JSON object of at most 16 KiB and
reject other keys, duplicate keys, trailing data, invalid Unicode scalar values,
type coercion and mixed legacy/new fields. The trimmed question has 1–1000
Unicode code points. Locale is exactly `zh-TW` or `en` on the wire. `fresh` is a
JSON boolean. Accept at most eight unique, case-sensitive asset hints matching
`^[A-Z0-9][A-Z0-9._:-]{0,15}$` as defined in #955. Reject surrounding whitespace
and lowercase input. Asset hints provide context only.
Omitted hints and [] are equivalent. Nonempty hint order is preserved and is
part of request identity; changing it under the same key conflicts.

`Idempotency-Key`, trusted caller scope, origin checks and replay headers retain
#957's transport discipline. A missing or malformed key must not create a job,
snapshot, reservation or provider call. The new request may not supply job id,
run scope, model, tool endpoint, worker queue, price policy or authoritative plan.

The explicit discriminator is `analysis-question/v2`, as required by #957
§12. Requests that omit `contract_version` keep the existing v1 validation,
fingerprint, receipt namespace and scheduled/comparison behavior. Validate the
discriminator before acquiring an idempotency key. Unknown versions return a
fixed 400 without falling through to legacy. Clients never automatically
retry or downgrade a v2 request through coin/mode v1 after an error.

## 3. Identity and authoritative input

The server keeps the original validated trimmed question as the formal input.
It does not keyword-classify it into the three enums. Internal whitespace,
Unicode code points and case are unchanged. A preview is optional and cannot
replace this question or authorize tools/cost. The worker revalidates the plan
against the durable original input and caller-authorized capabilities.

The new fingerprint is a domain-separated HMAC over length-prefixed UTF-8
fields. Encode `analysis-question/v2` first, followed by the trimmed question,
canonical locale, `true` or `false` for `fresh` as a string, the decimal asset
count and each hint in wire order. Use the existing #957 unsigned 64-bit
big-endian byte-length prefixes. Preserve
the #957 locale mapping (`zh-TW` becomes `zh-Hant`, `en` stays `en`) in the
fingerprint and receipt. Scope, key and fingerprint use the purpose separation
defined in #957.

Store v2 requests in a namespace distinct from v1 and bind that namespace to
`analysis-question/v2`. A matching key and request replay the
stored status, body and allowed replay headers without new admission, provider
work or cost. A different request in the same namespace returns 409. Keep the
version and key unchanged on retries. A fresh rerun uses a new key and a new
job/run identity. After a possibly successful dispatch, preserve the same
receipt and reservation and reconcile ownership without resubmitting. Honor
#957's retention, key-epoch and terminal-response replay rules, including the
24-hour minimum terminal replay SLA. Never reinterpret old durable receipts.
Cross-key reuse of a private job, receipt or result requires the same trusted
caller, contract version and visibility scope. Content identity includes the
trimmed question and ordered hints, and locale reuse or relocalization follows
#957. Different trusted callers, including callers with the same tenant
visibility scope, require separate admission and separate job, receipt and
result authority. They may share an immutable public artifact only when
independently authorized under #957.

## 4. Durable boundary and execution

#966 must implement an open-question coordinator/worker adapter, not pass the
new request into `register_question` with fabricated mode/asset fields. A durable
receipt binds caller authority, version, original question identity, job and
execution ownership before the client can be told a job is accepted.

The coordinator and worker share the durable formal admission, cost and
concurrency authority. Bind job ownership and applicable reservations before
dispatch. If the authority is unavailable, return safely without provider work.
Apply the existing formal per-caller and global budgets, quotas, concurrency
limits and provider RPS gate. Preview reservations carry no formal spending
authority. A provider retry uses the same admission and reconciles uncertain
usage under the existing cost policy.

The worker supplies the durable raw question and hints to Hermes planning.
The Phase A compiler may produce candidate operations. Its registry and input
validation do not replace worker-side checks against the caller's authorized
capabilities and sources. Each output retains its answer coverage.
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

Return the existing `{ "ok": true, "data": ... }` envelope for HTTP 202. Use
`formal-run-receipt/v2` as the receipt shape's `data.schema_version`. Its required
fields are the #957 receipt fields (`receipt_id`, `question_id`, `job_id`,
nullable `result_id`, `state`, `origin`, `disposition`, `locale`, `created_at`,
nullable `expires_at`, `schema_version`, `fingerprint_version`), plus
`contract_version: "analysis-question/v2"`. The two receipt states are `accepted`
and `execution_uncertain`. Origin is `manual`, fingerprint version is
`analysis-question/v2`, and disposition values follow #957. Adopt the approved
field types and retention rules. The stored receipt and its identifiers do not
change when the job progresses. Public responses exclude raw questions, caller,
key and fingerprint HMACs, secrets, internal paths and raw provider errors.
Logs follow #943 allowlists.

Expose progress via the caller-authorized job read path. A job moves from
`queued` through `running` to `completed`, `failed`, `partial` or
`needs_clarification`. Those states are distinct from the immutable submission
receipt and from preview phases. A deployment with the route installed but no
authorized executor returns a safe 503 for new admission. Replay of a retained
receipt remains available after admission is disabled. In the
[manual GCP profile](../manual-gcp.md), the public Web proxy rejects
`POST /api/analysis-question` with `404 not_found` without forwarding the
request. The private API rejects a direct request to that route with
`404 route_not_enabled`. Both reject the request before starting any work.

Planning/preview failure does not force a three-enum fallback. It may offer a
retry of the unchanged raw request using the original key, or an explicit new
user-edited intent with a new key. Never fabricate a result to satisfy a fixture.

Use the existing `{ "ok": false, "error": { "code": ..., "message": ... } }`
envelope for failures. Return fixed codes and messages for malformed contract
or key (400), rejected origin (403), idempotency conflict, live pending owner
or unavailable key (409), trusted browser scope establishment (428), exhausted
approved admission (429) and unavailable authority or executor policy (503).
Preserve #957 replay headers, including `Idempotency-Replayed` on replay and
allowlisted `Retry-After` where applicable.

## 6. Compatibility, migration and rollback plan

- Old scheduled and comparison jobs keep their original contract and readers.
- New jobs are explicitly version-tagged and never stored by overloading a
  legacy enum. Existing records are not guessed, rewritten or backfilled.
- #966 must inventory durable record, API, worker and export changes and select
  a reviewed additive representation. Schema and migration work must follow
  the company's separate authorization and managed migration process.
- Rollback stops new `analysis-question/v2` admissions, continues reading and
  replaying accepted receipts for that version, and drains or reconciles
  already-owned work. Keep those jobs away from the existing coin/mode worker.
  Prove the compatibility reader and drain procedure before enabling admission,
  including recovery to the prior release when that release lacks the new reader.
- Reports/Evidence/logs/exports share authoritative run identity. Claim minting
  and per-report scope metadata follow #959/#960; comparisons keep each side's
  own scope. No new identity is generated by UI or exporter.

## 7. Acceptance matrix and delivery gates

```json
{
  "contract": "analysis-question/v2",
  "cases": [
    "official-multi-source", "official-hypothesis", "official-comparison",
    "combined-intent", "unknown-intent", "multiple-assets", "unknown-asset",
    "zh-TW", "en", "mixed-language", "no-client-enum-whitelist",
    "duplicate-json-key-rejected-before-work", "unknown-version-no-fallback",
    "missing-key-no-side-effects", "same-key-replay-zero-new-cost",
    "same-key-changed-hints-conflict", "fresh-intent-disjoint-run",
    "omitted-hints-equal-empty", "cross-version-receipt-isolation",
    "terminal-failure-replays-exactly", "uncertain-dispatch-reconciles-without-resend",
    "unavailable-key-epoch-no-acquisition", "caller-scoped-job-read",
    "same-tenant-different-callers-no-private-reuse",
    "caller-cannot-supply-authoritative-plan", "provider-plan-cannot-grant-tools",
    "executor-disabled-no-false-acceptance", "disabled-admission-replays-retained",
    "authority-failure-no-local-fallback",
    "gcp-manual-public-proxy-formal-route-404-not-found-without-upstream",
    "gcp-manual-private-api-formal-route-404-route-not-enabled",
    "coverage-distinguishes-partial",
    "legacy-scheduled-unchanged", "legacy-comparison-unchanged",
    "v1-fingerprint-and-receipt-unchanged", "rollback-retains-v2-receipt-readability",
    "report-evidence-log-export-same-run", "public-error-no-sensitive-values"
  ]
}
```

#965 closes after product, security and independent adversarial review of this
contract and its consistency with #955 and #957. #966 must add unit, public HTTP,
durable restart/retry/reconcile, legacy regression and offline deterministic E2E
tests before source merge. The public HTTP evidence must prove that admission
does not depend on template matching, and that a supported mixed-language or
combined request actually runs through the Hermes worker. Clarification or
partial coverage must honestly represent unknown and unsupported cases. Record
Eye, repository checks and independent reviews against the reviewed SHA.
Production enablement and migration require separate authorization and runtime
evidence.
