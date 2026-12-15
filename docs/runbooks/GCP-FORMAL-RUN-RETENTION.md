# Formal-run authority retention, GC, and audit-log contract

> **Review material; production not applied.** This documents the retention
> behavior implemented in #74 and asks CPO/legal to confirm the user-notice
> requirement. It is not a claim that an end-user legal notice is complete.

## Retention matrix (PostgreSQL authority)

| Data | Retention / GC | Where implemented |
|---|---|---|
| Terminal idempotency receipt | Replayed for 24h; purged after expiry | Coordinator + `scripts/purge_formal_run_authority.py` |
| Tombstone (payload-free record for retired keys) | At least 30 days after purge, and retained longer while the key epoch is still accepted by the authority; deleted only when the epoch is closed | Purge job + store tombstone rules |
| Content guard | 300s | Purge job |
| Shared admission windows | 7 days | Purge job |
| Nonterminal idempotency rows | **Never** purged by the GC job | Explicitly excluded |
| Budget day/reservation rows | **Not** auto-purged; retained for cost audit | Future cost-audit policy |
| Analysis questions/jobs/snapshots (`formal_analysis_projection_queue`, `analysis_jobs`, etc.) | Separate analysis-flow data; **not** deleted by formal authority GC | Outside this change; needs its own retention/privacy decision |

The authority stores HMACs, IDs, digests, reservation metadata and receipt
body; it does **not** store the raw question text or the raw Idempotency-Key.
The raw question is stored by the analysis product tables for execution and
report history. That product data is user-visible processing data, not the
formal authority audit log.

## Logs

- Formal HTTP authority failures log only a redacted exception class/code;
  they do not log the raw question, raw Idempotency-Key, HMAC values, DB DSN,
  or database error detail. Regression tests:
  `tests/test_formal_run_http.py::test_formal_route_redacts_unexpected_exception_in_logs`,
  `...::test_formal_shared_rate_limit_backend_failure_redacts_details`, and
  `tests/test_formal_run_postgres.py::test_postgres_database_error_is_redacted`.
- The purge job prints counts only (`status`, `counts`); no raw question/key.
- `formal_analysis_projection_queue` and analysis worker logs are outside the
  formal authority logging boundary; a whole-product raw-question log audit is
  still required before the CPO closes the retention/audit condition.

## Retention-notice decision (CPO/legal confirmation required)

Recommendation: do not add a separate modal merely for formal authority rows,
because those rows contain no raw question and are bounded by the periods
above. **However**, because the analysis product tables retain the raw question
for execution/history, the existing privacy/retention notice must cover user
questions and their retention, and CPO/legal must confirm whether that notice
is sufficient for this release. Until that confirmation exists, this document
is open review material, not a completed legal notice.

If a notice is required, the minimum facts to disclose are: formal-run
receipts replay for 24h; tombstones/IDs may be retained for at least 30 days
and longer while keys remain valid; content guards expire after 300s; admission
windows after 7 days; budgets are retained for cost audit; and analysis
question text is retained by the analysis product rather than the formal
authority. Do not invent a legal retention period beyond the implemented
matrix.

## Open items before CPO close

1. CPO/legal confirmation of the notice requirement above.
2. Separate retention/GC for analysis-flow question text and budget rows.
3. Whole-product audit of logs that could contain raw questions or keys
   (the formal authority boundary itself is redacted).
4. Production purge execution evidence and CISO/CPO re-review.
