# TrustForge formal-analysis, data-refresh, and retention schedulers (GCP)

> **Material / not executed.** Production Cloud Run Job and Cloud Scheduler
> creation requires the exact authorization and release gates in
> `docs/plans/ISSUE-74-GCP-FORMAL-AUTHORITY-2026-12-15.md`. Do not create these
> resources from this document alone. The existing production services are
> untouched. The current production has no TrustForge Cloud Scheduler jobs.

## Proposed resources

| Resource | Kind | Purpose |
|---|---|---|
| `trustforge-worker-production` | existing Cloud Run Job | bounded formal/analysis reconcile (update command/args) |
| `trustforge-data-refresh-production` | new Cloud Run Job | `fetch_scheduler.py` + `fetch_scheduler.py --snapshot` |
| `trustforge-formal-purge-production` | new Cloud Run Job | retention/GC via `scripts/purge_formal_run_authority.py` |
| `trustforge-worker-production-reconcile` | Cloud Scheduler | triggers worker every 10 min |
| `trustforge-data-refresh-production-halfhourly` | Cloud Scheduler | triggers data refresh every 30 min |
| `trustforge-formal-purge-production-daily` | Cloud Scheduler | triggers purge daily at 03:15 UTC |

All jobs use the worker image built from `Dockerfile.worker` at an approved
release tag. The image contains the scripts added for #74. Register names in the
Wiki release/naming record before creation.

## Scheduling and non-overlap contract

Each Cloud Scheduler trigger calls the Cloud Run Jobs Admin API with an OAuth
service account. It does **not** call a public HTTP endpoint and must never add
`allUsers` to a Job, scheduler, or private API. The trigger is asynchronous; the
Cloud Scheduler HTTP attempt deadline only bounds the API call.

- **Worker job**: `--task-timeout=540s --max-retries=1`, internal
  `--reconcile-timeout-seconds 480`. Schedule `*/10 * * * *` (UTC). The job is
  wrapped in PostgreSQL session advisory lock `0x54524657524B`; an overlapping
  execution exits 0 with `scheduler_overlap_skipped`. Cloud Scheduler trigger
  retries are bounded separately (`--max-retry-attempts=1`, `--max-retry-duration=60s`).
- **Data refresh job**: `--task-timeout=1700s --max-retries=1`. Schedule
  `*/30 * * * *` (UTC). Wrapped in PostgreSQL session advisory lock
  `0x54524644415441`. The local 6-coin snapshot measured **869s**; the local
  fetch budget is 600s. 869s is an internal measurement, not user copy. A run
  that overlaps is skipped, not stacked. Snapshot freshness window in code is
  45 minutes (`TRUST_SNAPSHOT_FRESH_WINDOW_SECONDS`); the operational target is
  a fresh snapshot every 30 minutes, with stale/missing display and alerting
  when the 45-minute window is exceeded. This target must be verified from
  production execution timing before the release is closed.
- **Purge job**: `--task-timeout=600s --max-retries=1`. Schedule
  `15 3 * * *` UTC. The purge transaction takes the formal authority lock
  first; a second purge cannot mutate authority concurrently. Cloud Scheduler
  trigger retry is bounded (`--max-retry-attempts=1`, `--max-retry-duration=60s`).
- Internal retries of the analysis/formal queue and the fetch scheduler remain
  bounded by their own code; the wrapper and task timeout cap outer retries.
  No job uses `--daemon` (Cloud Run Job would run into its timeout).

The scheduler admission locks are session locks, not transaction-scoped
authority locks. The lock connection is held while the child process runs and
is released automatically if the wrapper/container dies. A skipped duplicate is
a successful, empty execution; the parent scheduler must not retry it into a
loop.

## Prerequisites

1. Approved #74 release image includes `scripts/run_with_pg_scheduler_lock.py`,
   `scripts/run_gcp_data_refresh.sh`, `scripts/purge_formal_run_authority.py`;
   `Dockerfile.worker` copies them.
2. CDO migration `gcp-formal-run-authority` completed, including
   `trustforge_purge_role`. CDO creates a separate purge login DB user (for
   example `trustforge_purge`) and grants that NOLOGIN role to it. The API
   `trustforge_app` login must not be a member.
3. Secret Manager: existing Cloud SQL app password for API/worker jobs; a
   separate purge DB password secret for the purge job. Formal HMAC keyrings are
   API secrets and are documented in `GCP-FORMAL-RUN-KEY-ROTATION.md`; the
   worker/data-refresh/purge jobs do not need them.
4. The full API release is live with `TRUSTFORGE_ENV=production`,
   `TRUSTFORGE_FORMAL_RUN_BACKEND=postgres`, `ANALYSIS_BACKEND=postgres`, and a
   migrated Cloud SQL `trustforge` analysis/formal schema. Worker job env must
   match those backends. No `TRUSTFORGE_SHARED_ANALYSIS_DB_PATH` or SQLite
   formal path is required.
5. All #74 jobs that read admin config (worker and data refresh) must set
   `TRUSTFORGE_ADMIN_CONFIG_BACKEND=postgres`, matching the API; otherwise the
   default is DynamoDB and production would attempt AWS or fail closed. The data
   refresh job also needs the connector/source credentials required by enabled
   sources. Missing credentials are partial fetch failures and must remain
   visible in `scheduler_run`/freshness, not be hidden by job success.
6. Availability and capacity approval for worker memory/time; the local
   formal job was 2–3 minutes and peaked near 13.4 GiB, and the data snapshot
   measured 869s. These are internal measurements; production resource sizing
   must be verified.

### Fetch/snapshot job known gaps (issue #72)

- `fetch_scheduler.py --probe` supports DynamoDB, JSON, and SQLite backends.
  `CACHE_BACKEND=postgres` and `COST_LEDGER_BACKEND=postgres` now fail closed
  with an explicit unsupported error instead of silently selecting DynamoDB or
  JSONL. Do not use `--probe` as the GCP release gate. Use the API
  health/status paths plus a controlled Job smoke execution until a
  PostgreSQL canary probe is separately implemented and reviewed.
- The data-refresh job runs fetch before snapshot. `scripts/run_gcp_data_refresh.sh`
  exits nonzero if either step fails; missing connector credentials remain
  partial fetch failures and must stay visible in `scheduler_run`/freshness.
  Do not add an unbounded retry loop around the Job.
- `scheduler_log` defaults to an ephemeral JSONL run log, and
  `SourceEventArchive` defaults to SQLite under `/app/out`. Neither is durable
  across Cloud Run executions. The last scheduler run in `/status` and the
  Bronze archive must not be claimed as durable production evidence until
  they are ported to Cloud SQL/object storage or the gap is explicitly
  accepted by Eric. The connector cache itself remains in PostgreSQL.

## IAM (least privilege)

- Create the new dedicated runtime SAs before changing job bindings:
  `gcloud iam service-accounts create trustforge-worker-runtime ...` and
  `trustforge-formal-purge-runtime ...`; grant only the roles listed above.
  The worker Job's `--service-account` change is part of the release; do not leave
  it on `trustforge-api-runtime` after API formal-secret access is added.
- Scheduler SAs: one per schedule, e.g.
  `trustforge-scheduler-worker@PROJECT.iam.gserviceaccount.com`,
  `trustforge-scheduler-data-refresh@...`,
  `trustforge-scheduler-formal-purge@...`.
  Bind a custom role with only `run.jobs.get` and `run.jobs.run` to the
  specific target Job; never grant project-wide owner/editor/run.admin.
- **Dedicated worker/data-refresh runtime SA** (proposed
  `trustforge-worker-runtime@PROJECT.iam.gserviceaccount.com`; the currently
  observed production worker uses the API runtime SA `trustforge-api-runtime`,
  so this is a required least-privilege migration): `roles/cloudsql.client`;
  `secretmanager.secretAccessor` only on the app DB password secret (and any
  already-approved source-credential secrets the fetch job needs). The worker Job
  must be updated to this SA; otherwise it inherits the API's future formal
  HMAC-secret access. It does not receive formal keyring secrets.
- API runtime SA (`trustforge-api-runtime`) receives only the formal keyring
  secret access it needs; do not reuse it for the new worker/data-refresh jobs.
- Purge runtime SA (separate, e.g. `trustforge-formal-purge-runtime`):
  `roles/cloudsql.client`; secret accessor only on the purge DB password secret.
  It must not receive API HMAC secrets or the app DB password.
- Scheduler SA calls Jobs API; no allUsers on jobs/API. API service is private
  with its existing Web SA invoker policy. Do not add `allUsers` to the Jobs
  API or public ingress.

## Worker job update (desired state; record current spec first)

```bash
PROJECT=squid-com-hurricanesoft
REGION=asia-east1
WORKER_IMAGE=asia-east1-docker.pkg.dev/${PROJECT}/trustforge/worker:<approved-tag>
gcloud run jobs describe trustforge-worker-production \
  --project="${PROJECT}" --region="${REGION}" > /tmp/worker-before.yaml

# Command is python; the wrapper takes the lock and then starts the bounded
# reconcile child.  Do not pass the script path in --command.
gcloud run jobs update trustforge-worker-production \
  --project="${PROJECT}" --region="${REGION}" \
  --image="${WORKER_IMAGE}" \
  --service-account="trustforge-worker-runtime@${PROJECT}.iam.gserviceaccount.com" \
  --command="python" \
  --args="scripts/run_with_pg_scheduler_lock.py,--lock-key,0x54524657524B,--,python,scripts/run_analysis_flow.py,--reconcile-once,--reconcile-timeout-seconds,480" \
  --task-timeout=540s --max-retries=1 \
  --update-env-vars="TRUSTFORGE_ENV=production,TRUSTFORGE_FORMAL_RUN_BACKEND=postgres,ANALYSIS_BACKEND=postgres,CACHE_BACKEND=postgres,COST_LEDGER_BACKEND=postgres,TRUSTFORGE_ADMIN_CONFIG_BACKEND=postgres" \
  --remove-env-vars="TRUSTFORGE_SHARED_ANALYSIS_DB_PATH,TRUSTFORGE_FORMAL_RUN_SQLITE_PATH"

# Verify before enabling the schedule:
gcloud run jobs execute trustforge-worker-production \
  --project="${PROJECT}" --region="${REGION}" --wait
```

The worker job must keep its existing Cloud SQL instance and DB password-file
env/secret contract. Do not enable a schedule until one controlled execution
shows the formal worker composition (no SQLite/DynamoDB fallback) and actual
queue progress. The `run_analysis_flow.py --reconcile-once` path does not enter
the long-running daemon loop. It drains both normal analysis and formal staged
projection work through the shared authorities.

## Data refresh job create

```bash
gcloud run jobs create trustforge-data-refresh-production \
  --project="${PROJECT}" --region="${REGION}" \
  --image="${WORKER_IMAGE}" \
  --service-account="trustforge-worker-runtime@${PROJECT}.iam.gserviceaccount.com" \
  --set-cloudsql-instances="<project>:${REGION}:squid-postgres-prod" \
  --set-env-vars="TRUSTFORGE_ENV=production,CACHE_BACKEND=postgres,COST_LEDGER_BACKEND=postgres,ANALYSIS_BACKEND=postgres,TRUSTFORGE_ADMIN_CONFIG_BACKEND=postgres,TRUSTFORGE_FETCH_PARALLELISM=4,TRUSTFORGE_FETCH_BUDGET_SEC=600" \
  --command="python" \
  --args="scripts/run_with_pg_scheduler_lock.py,--lock-key,0x54524644415441,--,sh,scripts/run_gcp_data_refresh.sh" \
  --task-timeout=1700s --max-retries=1
# Mount the existing app DB password as TRUSTFORGE_DATABASE_PASSWORD_FILE via
# the approved hAuth/Secret Manager path, and set TRUSTFORGE_DATABASE_HOST as
# /cloudsql/<project>:${REGION}:squid-postgres-prod.
```

`scripts/run_gcp_data_refresh.sh` runs the fetch with `--allow-partial` (so a
single missing source is represented in freshness/failure records rather than
silently failing the entire batch), then runs `--snapshot` from the refreshed
cache. It exits 1 if the fetch exits nonzero or the snapshot exits nonzero. It
does not set local SQLite backends. The Cloud Run Job task retry is bounded and
the wrapper prevents overlapping runs.

Freshness contract (to be made visible by the CPO/UI work): overview/history
trust snapshots have a 30-minute operational refresh target and a 45-minute
code freshness window. When the snapshots are older or missing, the UI must
show as-of/stale/missing rather than presenting stale data as fresh. Production
execution timing must be checked; do not quote the 869s measurement as user
copy.

The 45-minute **reader** freshness window is computed from
`TRUST_SNAPSHOT_REFRESH_INTERVAL_SECONDS = 15 * 60` in `cache.py`; the
operational scheduler is 30 minutes. This intentional margin gives a 15-minute
buffer over the 30-minute schedule. If the refresh cadence changes, update both
the scheduler and the reader window together; do not silently keep 15 minutes.

## Purge job create

CDO must first create the `trustforge_purge` login and grant
`trustforge_purge_role`; store its password in a separate Secret Manager secret.

```bash
gcloud run jobs create trustforge-formal-purge-production \
  --project="${PROJECT}" --region="${REGION}" \
  --image="${WORKER_IMAGE}" \
  --service-account="trustforge-formal-purge-runtime@${PROJECT}.iam.gserviceaccount.com" \
  --set-cloudsql-instances="<project>:${REGION}:squid-postgres-prod" \
  --set-env-vars="TRUSTFORGE_PURGE_DATABASE_USER=trustforge_purge,TRUSTFORGE_PURGE_DATABASE_DBNAME=trustforge_db,TRUSTFORGE_PURGE_DATABASE_HOST=/cloudsql/<project>:${REGION}:squid-postgres-prod" \
  --command="python" \
  --args="scripts/purge_formal_run_authority.py" \
  --task-timeout=600s --max-retries=1
# Mount the separate purge password secret as
# TRUSTFORGE_PURGE_DATABASE_PASSWORD_FILE.
```

The job executes bounded retention: terminal receipts expired after their 24h
replay window become tombstones; tombstones are retained at least 30 days and
longer while the key epoch remains accepted; content guards older than 300s and
admission windows older than 7 days are deleted. It does not delete nonterminal
idempotency rows or budget rows. Counts only (no raw question/key) go to stdout.
Run it twice in controlled verification; the second run should be idempotent
and not create duplicates.

## Cloud Scheduler trigger creation

Create each scheduler service account and bind the custom trigger role to the
specific job (repeat per job; do not use project-wide roles):

```bash
gcloud iam service-accounts create trustforge-scheduler-worker \
  --project="${PROJECT}" --display-name="TrustForge worker scheduler"
gcloud iam roles create trustforgeFormalJobTrigger --project="${PROJECT}" \
  --title="TrustForge scheduled job trigger" \
  --permissions=run.jobs.get,run.jobs.run --stage=GA
gcloud run jobs add-iam-policy-binding trustforge-worker-production \
  --project="${PROJECT}" --region="${REGION}" \
  --member="serviceAccount:trustforge-scheduler-worker@${PROJECT}.iam.gserviceaccount.com" \
  --role="projects/${PROJECT}/roles/trustforgeFormalJobTrigger"
gcloud iam service-accounts create trustforge-scheduler-data-refresh \
  --project="${PROJECT}" --display-name="TrustForge data refresh scheduler"
gcloud iam service-accounts create trustforge-scheduler-formal-purge \
  --project="${PROJECT}" --display-name="TrustForge formal purge scheduler"
gcloud run jobs add-iam-policy-binding trustforge-data-refresh-production \
  --project="${PROJECT}" --region="${REGION}" \
  --member="serviceAccount:trustforge-scheduler-data-refresh@${PROJECT}.iam.gserviceaccount.com" \
  --role="projects/${PROJECT}/roles/trustforgeFormalJobTrigger"
gcloud run jobs add-iam-policy-binding trustforge-formal-purge-production \
  --project="${PROJECT}" --region="${REGION}" \
  --member="serviceAccount:trustforge-scheduler-formal-purge@${PROJECT}.iam.gserviceaccount.com" \
  --role="projects/${PROJECT}/roles/trustforgeFormalJobTrigger"
```

The operator/service account used to create the scheduler must be allowed to
`iam.serviceAccounts.actAs` these three scheduler SAs. Evaluate the custom role
binding at each Job; do not use a project-wide role.

Create the schedules:

```bash
# Worker every 10 minutes (UTC), wrapper lock prevents overlap.
gcloud scheduler jobs create http trustforge-worker-production-reconcile \
  --project="${PROJECT}" --location="${REGION}" \
  --schedule="*/10 * * * *" --time-zone="UTC" \
  --uri="https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT}/jobs/trustforge-worker-production:run" \
  --http-method=POST \
  --oauth-service-account-email="trustforge-scheduler-worker@${PROJECT}.iam.gserviceaccount.com" \
  --attempt-deadline=60s --max-retry-attempts=1 --max-retry-duration=60s \
  --min-backoff=10s --max-backoff=30s

# Data refresh every 30 minutes (UTC).
gcloud scheduler jobs create http trustforge-data-refresh-production-halfhourly \
  --project="${PROJECT}" --location="${REGION}" \
  --schedule="*/30 * * * *" --time-zone="UTC" \
  --uri="https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT}/jobs/trustforge-data-refresh-production:run" \
  --http-method=POST \
  --oauth-service-account-email="trustforge-scheduler-data-refresh@${PROJECT}.iam.gserviceaccount.com" \
  --attempt-deadline=60s --max-retry-attempts=1 --max-retry-duration=60s \
  --min-backoff=10s --max-backoff=30s

# Retention purge daily at 03:15 UTC.
gcloud scheduler jobs create http trustforge-formal-purge-production-daily \
  --project="${PROJECT}" --location="${REGION}" \
  --schedule="15 3 * * *" --time-zone="UTC" \
  --uri="https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT}/jobs/trustforge-formal-purge-production:run" \
  --http-method=POST \
  --oauth-service-account-email="trustforge-scheduler-formal-purge@${PROJECT}.iam.gserviceaccount.com" \
  --attempt-deadline=60s --max-retry-attempts=1 --max-retry-duration=60s \
  --min-backoff=10s --max-backoff=30s
```

The three job IAM policies must show only the specific scheduler SA binding plus
the runtime's own needs; check with `gcloud run jobs get-iam-policy` and ensure
no `allUsers`/`allAuthenticatedUsers`. The scheduler itself is not a public
endpoint. Do not grant `roles/run.invoker` to allUsers.

## Cost/budget boundary (CPO)

The production budget cap is the code default **$3.00/day**
(`budget_guard.DEFAULT_BEDROCK_DAILY_USD_CAP`, `budget_guard.py:183`). Do not
copy local `TRUSTFORGE_BEDROCK_DAILY_USD_CAP=10` or a `0` value into production.
Admin-config `daily_cap_usd` outranks env, so record the resolved value/source
(`daily_cap_usd_resolved()`) before release. Set
`TRUSTFORGE_BEDROCK_DAILY_USD_CAP=3` and ensure the admin config does not hold a
different value. A daily cap of `0` makes the formal budget reservation fail
closed (429 `analysis_budget_unavailable`), even though the current formal
pipeline is rule-based; use the $3 production cap, not $0.

Formal analysis is anonymous/company-funded. The confirmation dialog now states
`正式分析目前由公司負擔；未提供本次執行的單次報價。` / `Formal analysis is
currently company-funded; no per-run price quote is provided.` and shows
analysis mode `規則式信任分析（未啟用 LLM）` / `Rule-based trust analysis (LLM
off)`. BYOK interpretation is a separate user-paid action already labelled in
the BYOK panel; this release does not change billing.

With `llm_mode=off`, a formal run still obtains the transient worst-case
reservation, then settles actual `$0` and returns the reserved headroom
(`test_sqlite_zero_actual_cost_releases_reservation_headroom`). That is why the
production cap must be positive. Supporting a zero-cost reservation independent
of the Bedrock cap (for example a future #863 policy) would be a separate
contract change and is not silently implied by this release.

## Freshness/as-of UI

Production cadence is defined above (30-minute refresh target; 45-minute code
freshness window). The existing dashboard source-health strip polls `/api/status`
and shows fresh/stale/missing counts plus the last-good timestamp; the status
page shows the per-source freshness matrix, age, and fetched time. Formal runs
use the same cache selection and their confirmation dialog now labels the
rule-based mode. This is the UI surface for the release; the CPO still requires
an executed browser QA pass (formal flow, no-live path, scheduler failure) and
must close the local-UI decision from plan §4.1. Do not use the 869s internal
measurement in user copy.

## Verification and rollout

1. Build the approved worker image and verify `Dockerfile.worker` contains the
   three new scripts. Do not deploy an image without them.
2. Complete the #74 production re-review, Cloud SQL migration, Secret Manager,
   and API release first. The worker/data refresh jobs must not run against a
   machine without the migrated analysis/formal schema.
3. Execute each job once with `--wait`; inspect exit status and Cloud Logging.
   **Never** treat a scheduler creation or an HTTP 200 from the Jobs API as
   evidence that a job succeeded—check the execution and its logs.
4. Verify formal API submission -> worker reconcile -> result/overview, and
   fresh/stale/missing as displayed by the UI. Verify scheduler failure is
   visible and alertable.
5. Run purge twice and verify counts/rows; verify it did not delete terminal
   non-expired records or budget rows.
6. Check Cloud Scheduler `describe`, next run time, retry policy, and target job
   IAM; verify no overlapping executions (wrapper skip log) and no allUsers.
7. Update `docs/PRODUCTION-TARGET.md` / architecture docs only after the live
   acceptance evidence exists. Do not mark them online from this material.

## Rollback

- Pause scheduler jobs first:
  `gcloud scheduler jobs pause <scheduler-name> --project=... --location=...`.
- Restore the worker job's recorded previous command/args/env or image. Pause or
  delete the new data-refresh/purge schedules; do not delete formal tables while
  receipts exist.
- The wrapper lock connection is per-run; stopping/pausing a job does not leave
  a lasting DB lock beyond the container lifetime.
- Retention purge is destructive by design; if a purge is suspected wrong,
  pause its scheduler and preserve logs/DB evidence before remediation. Do not
  drop the formal authority tables; follow the rollback guard in
  `docs/db-steps/gcp-formal-run-authority/rollback.sql`.
- New Cloud Run Job/Scheduler creation is reversible; production authorization
  and the #74 CISO/CPO re-review are still required before this runbook is used.
