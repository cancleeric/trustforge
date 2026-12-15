# formal-run authority migration materials (GCP, #74)

> **材料，未執行。** Cloud SQL migration/Secret Manager/部署由受控 CDO 流程與 Eric 當次授權執行；
> 本資料夾不授權直接改 production。CISO/CPO pre-execution review 為 CONDITIONAL PASS；
> production 需先處理本文件末所列 blockers 並再送 re-review。

## 前置

- `gcp-1475` 已建立 `trustforge` schema、`trustforge_owner_role`、`trustforge_app_role`、`trustforge_readonly_role`。
- 新的 formal-run authority 不是既有 `formal_analysis_*` projection queue；兩者共用 Cloud SQL 但表不同。
- 本次沒有 production formal receipt 需要匯入：production `/api/analysis-question` 在任何 authority 前就失敗。
  執行前仍要唯讀確認；若發現任何 DynamoDB/SQLite formal receipt，停下另立資料 migration，不可默默丟棄。
- 需要 Eric 對 DB migration、Secret Manager、部署的 exact-scope 核准；需要 Cloud SQL 備份與隔離還原證據。
- Application/worker migration 採 `docs/runbooks/` 與實際 production release runbook；本文件只描述 schema 材料。

## 內容

Tables（schema `trustforge`）：

- `formal_run_idempotency`：idempotency/HMAC identity、fencing token、receipt、dispatch、budget reservation、terminal replay 與 retention。
- `formal_run_idempotency_tombstone`：retention/tombstone。
- `formal_run_content_guard`：同 scope 內容重用。
- `formal_budget_day`、`formal_budget_reservation`：formal budget reserve/release/settle。
- `formal_rate_limit`：anonymous formal endpoint 的跨實例 fixed-window admission counter（hash 過 client source；不使用可自由取得的 scope cookie 作 abuse 身分）。App 只有 SELECT/INSERT/UPDATE，無 DELETE；cleanup 由受控 purge job。

Indexes：

- 四個 partial unique indexes（operation、job、reservation、provider operation）維持既有 scope 唯一性。
- `idx_formal_run_state_expiry`、`idx_formal_run_tombstone_retain`、`idx_formal_run_content_guard_expiry`、`idx_formal_rate_limit_window` 支撐 bounded retention/purge job。

權限：

- `trustforge_owner_role` table owner。
- `trustforge_app_role`：idempotency/tombstone 為 SELECT/INSERT/UPDATE/DELETE（retention cleanup 需要）；content guard/budget/rate-limit 為 SELECT/INSERT/UPDATE，**沒有 DELETE**。
- `trustforge_readonly_role`：SELECT only。
- `trustforge_purge_role`：NOLOGIN retention/GC group；idempotency SELECT/DELETE、tombstone SELECT/INSERT/UPDATE/DELETE、content guard/rate-limit SELECT/DELETE；無 budget 權限、無 DDL、非 owner。CDO 另建 purge login DB user（如 `trustforge_purge`）並授予此 role；不得把這個 role 給 API 的 `trustforge_app` login。
- 無 runtime DDL；app 不得建立/改變 schema。Migration 的 temporary `trustforge_owner_role` membership 在同一交易內收回；`data-check.sql` 會再拒絕殘留 membership。
- DDL/GRANT 操作需有 audit alert；正式執行後比對 Cloud Audit Logs 與 migration receipt。具體 pgAudit/log-based alert 材料與未啟用狀態見 `audit-alert.md`；`data-check.sql` 另驗 app login 邊界、schema CREATE、owner membership 與 purge role NOLOGIN。

## Runtime env contract（部署時）

- API：`TRUSTFORGE_ENV=production`、`TRUSTFORGE_FORMAL_RUN_BACKEND=postgres`、`ANALYSIS_BACKEND=postgres`；API 與 worker 都不得再要求 SQLite shared projection absolute path。
- Worker job：production Cloud Run Job 用 bounded `scripts/run_analysis_flow.py --reconcile-once`（不可用 image 預設 `--daemon`）；worker 會辨識 backend postgres 並建立 formal worker。Worker 不需要 HMAC keyrings；它只讀 queue 內已保存的 identity。
- DB：`TRUSTFORGE_DATABASE_HOST`、`TRUSTFORGE_DATABASE_PORT`、`TRUSTFORGE_DATABASE_PASSWORD_FILE`；app user/db 依既有 Cloud SQL runtime identity contract。
- HMAC keys：六個 plural JSON keyrings（scope + caller/idempotency/retention/fingerprint/content，`TRUSTFORGE_FORMAL_*_SECRETS`）＋**明確** active key-id env；production/postgres 的 coordinator 與 scope 都不接受單數 legacy fallback，且 active key id 不可省略。Rotation overlap/rollback 見 `docs/runbooks/GCP-FORMAL-RUN-KEY-ROTATION.md`。
- Missing backend/DB/secret 會 fail closed；公共 formal authority 錯誤維持 503 `idempotency_unavailable`，不回 DSN/secret/DB detail。

## 與程式契約的關係

- `src/trustforge/formal_run_idempotency_postgres.py`：PostgreSQL store；共用既有 SQL 狀態機，transaction-scoped advisory lock、non-autocommit connection、database-clock lease comparison。
- `src/trustforge/formal_budget_reservation_postgres.py`：PostgreSQL budget authority；與 store 共用 bounded pool、各自固定 advisory lock key。
- `src/trustforge/formal_run_postgres.py`：non-autocommit psycopg wrapper、bounded pool、connect env contract。
- `lease_expires_at` 是 **TIMESTAMPTZ**，store 以 `clock_timestamp()` 比較；不依賴 API/worker wall clock。
- 寫入交易第一 statement 是 advisory lock；不使用 `pg_shim.connect_analysis_flow` 的 autocommit 連線。
- 讀取/寫入錯誤在 API 層需 redacted（不回 DSN/secret/DB detail）；公共契約維持 #957 的 503 `idempotency_unavailable`，budget/rate 429 則保持自身錯誤碼。
- Retention：terminal replay 24h；expired terminal 轉 tombstone 後至少保留 30 天，且 key epoch 尚未關閉時繼續保留；content guard 300s；rate-limit windows 7 天。非 terminal authority row、budget day/reservation 不在此 purge job 刪除；analysis projection queue 另屬 analysis-flow store/retention。Purge job：`scripts/purge_formal_run_authority.py`（`TRUSTFORGE_PURGE_DATABASE_*`，purge role；advisory lock first；不寫 DDL）。Script 不含 raw question/key，只輸出計數。

## 執行順序（DBA，經 cloud-sql-proxy）

1. `pre-check.sql`（唯讀；確認 fresh apply、DB/roles）
2. `migration.sql`（單一交易）
3. `data-check.sql`（表形狀、索引、owner、least-privilege、temporary membership）
4. 隔離還原／角色邊界驗證（app 無 DDL、readonly 無寫入）
5. `rollback.sql` **僅** fresh apply 驗收失敗且所有 formal authority tables 零列時，經 Eric＋CDO 核准使用；不能刪有 receipt 的表

## Production 尚待完成的安全/product gates（非 migration 本身）

- CISO：rotation candidate lookup、shared admission limit、psycopg/DSN redaction **已實作並有 local tests**；retention purge 與 scheduler wrapper/runbook 已加入（`trustforge_purge_role`、session advisory lock、OIDC job trigger、no-allUsers、bounded retries、non-overlap）。CISO implementation re-review（2026-12-15）為 CONDITIONAL：P1 public Web proxy 未轉發 Idempotency-Key/cookie/Set-Cookie、production 共享限流缺 per-client identity；P2 准入順序與 production keyring 強制；P3 data-check/DDL 稽核。相關 source fixes（proxy header/cookie/IP、pre-authority transport limiter、production plural keyring + explicit active IDs、app-login/NOLOGIN data-check、pgAudit alert material）已加入；CISO final follow-up（7eeb5a36）為 code/document-level PASS for findings；其後補上 `Idempotency-Replayed` proxy passthrough、transport 429 transient retry 語意與 read-only data-check。production 仍未批准；仍待 production-origin E2E 與 release gates。Cloud Run `TRUSTFORGE_ENV=production` 與 Secure/`__Host-` cookie 仍為部署 gate；legacy DynamoDB formal backend 不使用此 rate limit（production 禁用）。
- CPO：rule-based/no-LLM 文案（zh/en）、428/409/429/503 mapping 與 new-request（新 key）recovery **已實作並有 frontend tests/build**；fetch cadence/freshness SLA 已定義在 scheduler runbook，現有 source-health strip/status page 為 as-of/stale/missing UI；production cap default $3 與 $0 actual settle 已記錄/測試。**已執行** branch source Playwright browser QA（65 passed；formal flow/source missing-failure/J06b terminal 429 new-key；source-bound, synthetic APIs）並關閉 §4.1 pre-merge decision。獨立 CPO implementation re-review 為 CONDITIONAL；retained-result recovery gap 已修並補測試（frontend full 1098 passed）。**仍未完成**：local canonical release（main）套用、production re-review、freshness UI 最終確認與 retention-legal notice 確認。
- 上述完成後再進行 CISO/CPO production re-review、Secret Manager、Cloud Run API/worker、Cloud Scheduler、資料回填與 E2E。

- Scheduler/worker material: `docs/runbooks/GCP-FORMAL-RUN-SCHEDULERS.md` (unexecuted; production authorization required).

- Retention/audit and notice decision material: `docs/runbooks/GCP-FORMAL-RUN-RETENTION.md` (open CPO/legal confirmation).

- Read-only production preflight and exact authorization gates: `docs/runbooks/GCP-FORMAL-RUN-RELEASE-PREFLIGHT.md` (not executed).
