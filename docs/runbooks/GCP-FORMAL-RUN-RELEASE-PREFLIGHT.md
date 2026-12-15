# #74 GCP production release preflight (read-only inventory, not executed)

> This is a **read-only snapshot** taken 2026-12-15 for authorization and release
> planning. No production DB, Secret Manager, Cloud Run, Cloud Scheduler, image,
> or DNS change was made. Re-check all values immediately before any approved
> release. It does not replace Eric's exact per-release authorization or the
> controlled DB migration process.

## Current production state (read-only)

| Item | Observed |
|---|---|
| Public Web origin | `https://trustforge.hurricanesoft.com.tw` responds 200; proxied `/api/health` reports **0.29.2** |
| Web image / traffic | `asia-east1-docker.pkg.dev/squid-com-hurricanesoft/trustforge/web:full-5e810b6`; 100% on `trustforge-web-production-00006-656` |
| API | private `trustforge-api-production`; direct `/api/health` is 403 (expected); image `api:full-5e810b6`; SA `trustforge-api-runtime` |
| Admin config | API env has `TRUSTFORGE_ADMIN_CONFIG_BACKEND=postgres`; worker env does not; worker/data-refresh must add it |
| API env keys | `CACHE_BACKEND`, `COST_LEDGER_BACKEND`, `TRUSTFORGE_DATABASE_HOST`, `TRUSTFORGE_DATABASE_PORT`, `TRUSTFORGE_DATABASE_PASSWORD_FILE`, `TRUSTFORGE_HOME`, `TRUSTFORGE_ADMIN_CONFIG_BACKEND`, `TRUSTFORGE_ADMIN_TOKEN` |
| API missing for #74 | no `TRUSTFORGE_ENV=production`, no `TRUSTFORGE_FORMAL_RUN_BACKEND=postgres`, no formal keyrings, no `TRUSTFORGE_TRUST_PROXY=1`/`TRUSTFORGE_CLOUD_RUN_MANAGED_INGRESS=1`; `ANALYSIS_BACKEND` not present in the observed API env key set |
| Worker | `trustforge-worker-production`; image `worker:v0.29.2`; SA `trustforge-api-runtime` (same as API); command `["python","scripts/run_analysis_flow.py"]`; args null; timeout 600s; env includes `ANALYSIS_BACKEND` but no `TRUSTFORGE_ENV`/formal backend |
| Cloud SQL | `squid-postgres-prod` / POSTGRES_15 / RUNNABLE |
| Scheduler | no TrustForge Cloud Scheduler jobs observed |
| Secret Manager | no `trustforge-formal-*` keyring secrets observed; existing TrustForge secret names are DB-role/admin entries (`trustforge-admin-token`, `trustforge_app`, `trustforge_owner`, `trustforge_readonly`) |
| Local canonical release | still main 0.30.1; local browser QA in this branch is source-bound, not a local canonical deploy |

## Required controlled release scope (none executed)

1. Approved source/tag and immutable API/Web/Worker platform digests; version
   bump; full pre-push gate; independent review and CISO/CPO re-review.
2. CDO-controlled DB backup/isolated restore, pre-check, **pgAudit DDL/GRANT
   alert enabled before migration** (`audit-alert.md`), `gcp-formal-run-authority`
   migration; **create the separate purge login (e.g. `trustforge_purge`) and
   grant `trustforge_purge_role` before data-check**; data-check, rollback
   guard; preserve the existing schema/roles.
3. Secret Manager: **six** keyrings (scope + caller/idempotency/retention/
   fingerprint/content) plus **explicit active key IDs**, separate purge DB
   password, optional previous keys per the rotation runbook; API runtime SA
   least-privilege access. Production code now rejects singular legacy fallback
   and missing active IDs. No secret value in Git/logs/chat.
4. Public Web proxy: the new Web image must forward `Idempotency-Key` and only
   the formal scope cookie (`__Host-tf_formal_scope`), return `Set-Cookie`/
   `Retry-After`, and set trusted `X-Real-IP` from the last Cloud Run-appended
   `X-Forwarded-For` hop. The private API must set `TRUSTFORGE_TRUST_PROXY=1`
   and `TRUSTFORGE_CLOUD_RUN_MANAGED_INGRESS=1` so shared admission receives a
   real per-client identity. The observed Web image/proxy and API env predate
   this change; this is required release scope, not UI-only.
5. Least privilege: create a dedicated `trustforge-worker-runtime` SA for the
   worker/data-refresh jobs (the observed worker currently shares
   `trustforge-api-runtime` with the API), grant it Cloud SQL/app-DB secret
   access only, and move the worker Job to it before giving the API formal
   keyring access. Create a separate purge runtime SA. Record the IAM delta.
6. API env delta: at minimum `TRUSTFORGE_ENV=production`,
   `TRUSTFORGE_FORMAL_RUN_BACKEND=postgres`, `ANALYSIS_BACKEND=postgres` (the
   observed API env lacks it), `TRUSTFORGE_TRUST_PROXY=1`,
   `TRUSTFORGE_CLOUD_RUN_MANAGED_INGRESS=1`, the formal keyring/active-ID envs,
   and the production budget cap review (`TRUSTFORGE_BEDROCK_DAILY_USD_CAP=3`; admin
   config must not override to 10/0). Preserve the app DB env/SecretRef.
7. Web image rebuild carrying the rule-based/new-request UI copy; Worker
   command update and env (including `TRUSTFORGE_ADMIN_CONFIG_BACKEND=postgres`);
   new data-refresh and purge jobs; scoped scheduler service accounts/roles and
   OAuth Jobs API schedules. See
   `GCP-FORMAL-RUN-SCHEDULERS.md` for the proposed job/scheduler contract.
8. Data production/backfill: attach the source credentials required by enabled
   sources, then fetch -> cache -> trust snapshots; verify
   `/api/overview`, `/api/status`, `/api/history` with real data; no fake
   fallback. Measure production job durations and memory; the 869s figure is an
   internal measurement only.
9. Production API/UI E2E: through the **public Web origin**, 428 -> cookie ->
   same-key 202 receipt -> worker -> result; verify the cookie/key actually
   survive the proxy, replay/conflict/budget/rate/503 fail-closed,
   new-request/new-key UI, rule-based copy, freshness/as-of/stale/missing, and
   scheduler success/failure visibility. Direct API-only tests do not prove
   the browser/proxy topology. Verify the private API's IAM still has only the
   Web runtime SA as invoker (no allUsers) and that forged inbound XFF/X-Real-IP
   cannot change the client bucket; verify two distinct clients get distinct
   buckets.
10. Capacity: measure Cloud SQL connection headroom and API/worker max-instance
   concurrency before enabling the new jobs. The observed instance is a shared
   `db-f1-micro`; #74 adds API/worker formal pools (bounded), data-refresh
   connections, and the purge job. Do not enable schedules without headroom
   evidence; the plan's #65 capacity gate still applies.
11. Rollback plan using previous Cloud Run revisions/origins, additive DB tables
   preserved while receipts exist, and controlled scheduler pause.

## Authorization gates still open

- **CISO/CPO re-review** of the implemented conditions: CISO final follow-up
  at 7eeb5a36 is PASS at code/document level for the CISO findings (no
  code-level blocker); production is still not approved and production-origin
  evidence remains open. CPO implementation
  re-review is CONDITIONAL; CISO implementation re-review returned CONDITIONAL
  with P1 proxy/per-caller-admission findings, P2 admission ordering/keyring
  enforcement and P3 data-check findings. Fixes are in the branch; a follow-up
  review and production-origin evidence are still required. No production
  approval exists.
- **Eric's explicit per-release authorization** for the exact source SHA,
  images, DB migration/backup/restore, Secret Manager, API/worker env delta,
  new jobs, and Cloud Scheduler. Do not treat this document or the plan as that
  authorization.
- **CDO approval** for the DB migration/backup/restore and purge login.
- **Existing manual-release compatibility profile**: the currently documented
  `manual-release.sh` allowlist was built for v0.29.4's narrow diff. This #74
  change is broader and needs an approved release compatibility review/profile;
  do not use the old allowlist to claim this release is covered.
- The branch is not yet pushed/merged to develop/main; the full pre-push gate,
  independent `/codex-review`, version bump, PR, and release tag are still
  required. Local canonical deployment follows normal main promotion, not a
  direct branch install.
