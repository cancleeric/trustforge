# ISSUE-74 GCP formal-run authority plan

- 日期：2026-12-15
- 單號：#74（Gitea）
- 狀態：CONDITIONAL PASS（2026-12-15 pre-execution review）— local Postgres 實作可在 CISO 條件下落實；production 需在 blockers 收斂後再送 CISO/CPO re-review
- 關聯：#63（不採用先前 fail-closed branch）、#62/#64/#65、#25 的 `release / production / formal authority / #863` 邊界
- Local gate：`trustforge-local-gate-only`；安全流程：`pre-execution-double-review` / `security-double-review`

## 1. 決策摘要

正式分析目前只有兩條 authority 實作：

- production 舊路徑：DynamoDB + AWS SSM（GCP 沒有這些資源，且 AWS 已退役）。
- local/dev：絕對路徑 SQLite 單機 authority。

本 plan 要把 production 正式分析 authority 做成 **GCP 原生、可多實例共享、可受控遷移**：

1. 新增 PostgreSQL 版 `FormalRunIdempotencyStore` 與 formal budget authority，維持既有 #957 契約的 idempotency、HMAC、fencing、lease、retention、內容決策、reserve/release/settle 與 fail-closed 語意。
2. production 以明確 env 選擇 Postgres，禁止 fallback 回 SQLite 或已退役的 DynamoDB；缺設定時 fail closed。
3. API 與 worker 共用同一個 Cloud SQL authority；formal coordinator 在 `ANALYSIS_BACKEND=postgres` 時直接使用 Postgres `AnalysisFlow`，不再要求絕對路徑 SQLite projection。
4. formal secrets 由 Secret Manager 注入；Postgres 路徑不呼叫 AWS SSM。
5. 以受控 DB migration 建新表與角色權限，保留 pre-check、備份、隔離還原、data-check、rollback 材料。
6. worker job 以 Cloud Scheduler 驅動 bounded reconcile；資料生產者以 Cloud Scheduler 驅動 fetch/snapshot，並納入 #64/#65 的量測與容量設計。
7. Production 部署前需保留 exact-scope 清單、DB 備份與隔離還原證據；DB migration/Secret Manager/部署依正式授權執行。

**不在本 plan 的範圍**：formal LLM/Bedrock 路線（#863）；BYOK 的自付 LLM 行為和 formal authority 的分離；重新設計 trust kernel 或 UI 指標；新增不相容的公共 error code（詳細見 §4.4）。BYOK 會隨 develop 上線並驗證，但不得拿來繞過 formal authority。

## 2. 現況與證據（2026-12-15）

- production `trustforge.hurricanesoft.com.tw` 仍為 v0.29.2；formal `/api/analysis-question` 在 authority 前就 503。
- v0.29.2/GCP 沒有 DynamoDB/SSM；`ANALYSIS_BACKEND=postgres`，但 formal authority 與 budget authority 仍是 DynamoDB-only，formal projection 仍要求 SQLite path。
- Local 已驗證 SQLite 正式分析可以完成（E2E job `flow-bb3986387cdc0332` completed，`mode=fundamentals`），但 local 不是 production authority。
- 已提交修正 `44f16538`：terminal error body 改由 `TerminalSafeResponse.public_body()` 取得可 JSON 序列化 copy，避免 `analysis_rate_limited` / `analysis_budget_unavailable` 被錯誤地烘成 503；85 個相關 formal tests passed。
- 本機資料更新已可跑：fetch scheduler 116 個 source/coin 成功、6/6 trust snapshot 更新；6-coin snapshot 一次的實測 wall time 為 869 秒。這表示 production worker/Cloud Scheduler 的時限與資源必須重新量測，不能直接照舊假設每 15 分鐘可完成。
- 本機 worker 已是 launchd 常駐（`com.hurricanesoft.trustforge-local-formal-worker`）；local data refresh 已登錄為 hourly LaunchAgent。
- `TRUSTFORGE_BEDROCK_DAILY_USD_CAP=10` 是 local 為了 formal budget reservation 設的 budget cap；`llm_mode=off` 仍為目前規則式分析。正式 LLM 路線未決。

## 3. 技術設計

### 3.1 Backend selection / fail-closed

新增明確的 `TRUSTFORGE_FORMAL_RUN_BACKEND`：

- `postgres`：GCP production 唯一允許的正式 authority backend；API、worker 都必須設定。
- `sqlite`：僅 test/development，維持目前 local 行為。
- `dynamodb`：legacy code/test 保留；production runtime 拒絕，不再作為 GCP fallback。

規則：

- `TRUSTFORGE_ENV=production` 或 `is_production_environment()` 時，若 backend 不是 `postgres`，或 Postgres 連線環境不足，就 fail closed，不選擇 SQLite/DynamoDB。
- formal store 與 formal budget authority 必須使用同一個 backend 選擇；不可混用。
- Runtime composition 以 lazy import 載入 backend 以避免在 GCP 啟動時初始化不需要的 AWS client。
- `_secret()` 在 postgres backend 只接受 env（由 Secret Manager 注入）且長度 ≥32 bytes；不 fallback 到 AWS SSM。`web._formal_scope_keys()` 的 SSM fallback 也必須在 postgres/production 關閉。
- 公共 error 契約維持 #957：authority unavailable 回 503 `idempotency_unavailable`；budget/rate 錯誤維持各自既有 4xx（本 plan 不新增 error code）。診斷資訊進 structured log、metrics、部署驗證，不以破壞契約的公共 code 表示。

### 3.2 PostgreSQL formal-run store

新增 `PostgresFormalRunIdempotencyStore`（模組名可在實作時決定；獨立模組以避免 SQLite 名稱混用）：

- 實作與 `SqliteFormalRunIdempotencyStore` 相同的 logical contract；以共用 SQL 邏輯 + dialect 層避免複製 888 行：
  - `pglock`：每個 write transaction 在**非 autocommit 的明確交易**上，以 transaction-scoped advisory lock 作為第一個 statement，重現 SQLite `BEGIN IMMEDIATE` 的單 writer 序列化語意。不可用 `pg_shim.connect_analysis_flow()` 的 autocommit=True 連線當 authority（CISO pre-review 指此會使 lock 失效）。初始採固定 key，涵蓋所有 formal authority write transactions；formal 量低，接受序列化成本。加 lock_timeout/statement_timeout 與 bounded connection pool；保留 conditional UPDATE、PK、partial-unique 謂詞。實作需在 API/worker 多實例與測試中驗證。
  - PostgreSQL lease/expiry 以 `timestamptz` 與 DB 時鐘比較，不用 app 的 `now`/SQLite `DOUBLE PRECISION` 作為 lease 判準；回應層仍維持 #957 的 timestamp 表示。
  - 新 Postgres 讀寫採 psycopg 明確交易連線，row wrapper 可沿用等價 sqlite-compatible 行為。
  - `sqlite3.IntegrityError` 的 catch 要參數化為 backend 的 integrity error（Postgres `psycopg.IntegrityError`）；不可把唯一致命錯誤當成成功。
  - `INSERT OR REPLACE` tombstone 改寫成 portable `ON CONFLICT (...) DO UPDATE`，不可留 SQLite-only SQL。
  - Postgres schema 由 migration 預建，不在 runtime 執行 DDL；startup 驗證必要 tables/index 存在，缺者 fail fast。
- `FormalRunIdentity` / receipt / terminal response / HMAC 與內容保護邏輯不變；`public_body` 修正保留。
- 多實例正確性：兩個 API instance 或 API+worker 同時 acquire 同一 key、lease 過期、fencing token、content conflict、tombstone/retention、reserve/commit timeout、settle/replay、failure-terminal 都必須有 Postgres 整合測試。

### 3.3 PostgreSQL formal budget authority

`PostgresFormalBudgetAuthority` 介面與 SQLite/DynamoDB 相同：

- `reserve`：transaction + advisory lock；idempotent reservation_id；不得超出 cap。
- `release` / `settle` / `mark_uncertain` / `lookup`：與既有 SQLite 狀態機一致；重複 release/settle idempotent。
- 用既有的 `budget_guard` 值作為 cap；`spent`/`cost`/`cap` 精確 Decimal 行為不可變成 float。
- 與 formal store 分開交易，維持既有 pending_authority/reconcile 契約；不可以其中一方成功當成另一方成功。
- 在 Postgres 真實環境測試跨連線並發、budget cap、重放、settle mismatch、recovery。

### 3.4 Shared projection 與 worker

- `formal_run_coordinator()`：
  - 若 `ANALYSIS_BACKEND=postgres`：使用 `AnalysisFlow()`（Postgres backend）並不再要求 `TRUSTFORGE_SHARED_ANALYSIS_DB_PATH`。
  - 若 SQLite：維持 absolute path 契約與 local runtime。
  - 若 backend 設定不一致，fail closed。
- `scripts/run_analysis_flow.py`：formal worker 建立條件需辨識 `TRUSTFORGE_FORMAL_RUN_BACKEND=postgres`。worker 以 bounded `--reconcile-once` 或經量測的 Cloud Run Job timeout 執行；不可靠「手動一次性 job」。
- Production 需建立/更新兩個 Cloud Scheduler 路徑（或等價）：
  1. formal/analysis worker job：`scripts/run_analysis_flow.py` 的 bounded reconcile；確認 timeout 足以跑完一次 formal job（local 單一 job 約 2 分鐘級、資料 snapshot 更久，需 production 實測）。
  2. fetch/snapshot 生產者：`scripts/fetch_scheduler.py` + `--snapshot`，遵守 #64，不與 API 共用可變 local disk。
- 觀察性：job 執行次數、最後成功、formal queue、失敗率、reconcile 完成時間；缺任何一項不得假裝持續運作。

### 3.5 Secrets 與 IAM

Secret Manager 建立/掛載：

- `TRUSTFORGE_FORMAL_SCOPE_SECRETS`（JSON keyring；active key id 以 env 指定）
- `TRUSTFORGE_FORMAL_CALLER_SECRETS` + `TRUSTFORGE_FORMAL_CALLER_KEY_ID`
- `TRUSTFORGE_FORMAL_IDEMPOTENCY_SECRETS` + `TRUSTFORGE_FORMAL_IDEMPOTENCY_KEY_ID`
- `TRUSTFORGE_FORMAL_RETENTION_SECRETS` + `TRUSTFORGE_FORMAL_RETENTION_KEY_ID`
- `TRUSTFORGE_FORMAL_FINGERPRINT_SECRETS` + `TRUSTFORGE_FORMAL_FINGERPRINT_KEY_ID`
- `TRUSTFORGE_FORMAL_CONTENT_SECRETS` + `TRUSTFORGE_FORMAL_CONTENT_KEY_ID`

Singular `TRUSTFORGE_FORMAL_*_SECRET` remains a local/legacy fallback; production
uses the plural keyrings and active ids (see `GCP-FORMAL-RUN-KEY-ROTATION.md`).
The worker/data-refresh jobs do not need these HMAC keyrings; the API does.
Additional Secret Manager entries: the app Cloud SQL password (API/worker) and
a separate purge login password for `trustforge_purge_role` (purge job only).

- 所有值獨立生成、至少 32 bytes；不得寫入 git、log、image、report 或聊天。
- Cloud Run API 與 worker job 的 runtime service account 最小 IAM；只給需要的 secret access，不給 owner/DDL。
- Observed 2026-12-15 production: API and worker both use `trustforge-api-runtime`; create a dedicated `trustforge-worker-runtime` for worker/data-refresh (no formal HMAC secrets), a separate purge runtime SA, and grant the API SA only the formal keyring access it needs. Moving the worker SA is part of the release scope.
- 設定/輪替需 versioned secret（新增 version 不覆寫）；輪替與 rollback 程序需在部署前明列。
- **CISO rotation blocker**：目前 caller/idempotency/retention/fingerprint/content 各只有一個 key id；單純新增 Secret Manager version 不能讓舊 receipt 重播。實作/上線前需 candidate-key lookup（新舊 key 重疊期）、overlap/rollback runbook 與測試，避免輪替後同 key 重送變成重新執行或重新計費。
- Cloud Run 上必須設 `TRUSTFORGE_ENV=production`（不能只靠 CACHE_BACKEND=postgres），以確保 production scope cookie 走 `__Host-` + Secure；secrets/DSN 不得進 log/收據。
- Worker/data-refresh jobs that read admin config must set `TRUSTFORGE_ADMIN_CONFIG_BACKEND=postgres` (same as API); the default is DynamoDB and would violate no-AWS/fail closed.
- Production cost cap is `TRUSTFORGE_BEDROCK_DAILY_USD_CAP=3` (the code default); do not copy local `10` or set `0`. Verify the resolved cap/source because admin-config `daily_cap_usd` outranks env. Formal is anonymous/company-funded; BYOK is user-pay and separate; no billing change. See `GCP-FORMAL-RUN-SCHEDULERS.md` and `GCP-FORMAL-RUN-RETENTION.md`.
- Postgres 路徑中，secret 缺漏要 fail closed 並有可診斷 log/metric，不可回 fallback 到 SSM 或用 mock 成功。

### 3.6 DB migration

新增 `docs/db-steps/gcp-formal-run-authority/` 的受控 migration 材料（依現有 gcp-analysis-flow 格式）：

- 新表（`trustforge` schema）：
  - `formal_run_idempotency`（與 SQLite 欄位相同的 logical schema；時間戳 DOUBLE PRECISION；PK namespace/caller_key/key HMAC，同現行）
  - `formal_run_idempotency_tombstone`
  - `formal_run_content_guard`
  - `formal_budget_day`
  - `formal_budget_reservation`
  - `formal_rate_limit`（cross-instance fixed-window anonymous admission counter；hashed client source）
- 既有 partial unique indexes 對應的 Postgres partial indexes（operation/scope、job/scope、reservation/scope、provider_operation/scope）。
- `trustforge_owner_role` owner；app 以 least privilege 授予：budget/content guard tables 不給 DELETE（只有 idempotency cleanup 需要 DELETE，依實際 SQL 審核）；`trustforge_readonly_role` 僅 SELECT。不得使用 runtime DDL；app 不持有 DDL 權限。Migration 的 temporary owner grant 需收回並留 data-check 證據；對 DDL/GRANT 加 audit alert。
- 新 table 權限與 schema migration 需在隔離 restore 驗證；`migration.sql` 需含 pre-check / data-check / rollback / README。
- 沒有 production formal receipt 需要匯入：production `/api/analysis-question` 在任何 authority 前就失敗。實作前仍要唯讀確認既有 DynamoDB/SQLite 無有效 formal 資料，若有則另立 migration，不默默丟棄。

### 3.7 Release / 資料 / QA 依賴

- #74 的 PR 需要在 develop 上完成；正式 release 再把 develop→main/release，並走 pre-push gate、A/B + adversarial、CISO/CPO code review。
- Release 要包含既有 #62（停用 production fallback 假分數）、#64（fetch scheduler worker image）、#65（Cloud SQL 連線/查詢與代理 IP 限流）需要的修正/設定；若 #65 平台層需要升級 DB/連線池，列入 production 授權清單並與本 plan 一起排程。
- Cloud SQL `db-f1-micro`（25 connections 與 17 服務共用）不得因為新 worker / formal store 而耗盡；connection pool、max instances/concurrency、job 併發需在 production 設定前驗證。
- 需要 production DB/Secret/deploy 時，保留 exact migration、備份、還原、rollback、映像／commit、環境變數差異與 Eric 當次批准；不得直接改 DB 或繞過 release gate。

## 4. 本機與 production 的驗收

### 4.1 Local

- [x] local SQLite formal submit → worker → completed（含 result）。
- [x] local worker launchd 常駐；data refresh hourly 已登錄；6/6 trust snapshot 與 overview 更新。
- [x] local error path / pre-merge UI validation：已決定以 **#74 branch source** 做 pre-merge 瀏覽器驗證，不在合併前把 branch 塞進 main；local canonical release 仍是 main 0.30.1，正常促升後才由 local-deploy 套用。source-bound Playwright e2e **65 passed**（zh/en × 1280/390；含 formal flow、J04 source missing/failure、J06b terminal 429 new-key、negative-controls），frontend full **1098 passed**、build 成功。這關閉 §4.1 的 pre-merge UI decision，但不代表 local canonical release 已更新。
- [x] local Postgres adapter 測試：real local PostgreSQL（temp schema；host localhost，不碰 production）已覆蓋 store/budget/rate-limit/purge/rotation/runtime；formal-named backend suite **226 passed**。

### 4.2 Production（全部通過才完成）

- health / version / image SHA 與 release commit 一致。
- API formal submit：無 scope cookie → 428 → 同 key 重送 → 202 receipt；worker 完成後 job status 可讀到 result。
- 同 key replay 回同一 receipt；不同 key/相同內容依 #957 回 reused/relocalized/fresh-created；conflict、lease crash、fencing、tombstone、retention、budget cap、release/settle 全部符合契約。
- 缺 formal secret / DB authority 時 fail closed；不洩漏 secret；不回 mock；公共 error 不被掩成假 success。
- `/api/overview`、`/api/status`、`/api/history` 有真實 production 資料；沒有 snapshot 時顯示誠實空狀態，不出現 FALLBACK_SCORES 假數字。
- Cloud Scheduler formal/analysis worker 與 fetch/snapshot 都有成功 execution 證據，失敗可見。
- 受控備份、隔離還原、migration 結果、角色權限（app 無 DDL、readonly 無寫入）、rollback 演練收據。
- BYOK routes 隨 develop 驗證（若部署），但不作為 formal authority。
- 正式分析仍 `llm_mode=off`（#863 另案），UI/文案不得宣稱已啟用正式的 LLM 分析。

## 5. 測試清單

- **Unit / protocol parity**：Postgres store 與 SQLite store 同輸入同語意；`TerminalSafeResponse.public_body` 與既有 error serialization；正/負向 HMAC/key/scope。
- **Concurrency integration（local Postgres）**：兩個連線同時 acquire；租約到期接管；fencing 舊 token 拒絕；雙 settle；reserve 競賽；content guard 競賽；tombstone retention；terminal replay 不重新 reserve。
- **Budget**：cap 0、>cap、exact cap、release、settle 小於/大於/等於、重複 replay、timeout after commit、重啟 reconcile。
- **Runtime**：production 缺 backend/secret/DB 的 fail-closed；production 拒絕 SQLite/DynamoDB；ANALYSIS_BACKEND=postgres 無 absolute path；worker 接到 formal worker。
- **Migration**：fresh / existing schema；pre-check/data-check/grants/rollback；app 不能 DDL、readonly 不能寫；隔離 restore。
- **API**：既有 formal HTTP tests、428→202、replay、conflict、429 budget/rate、503 精確 authority unavailable（不掩蓋）；不洩漏內部資訊。
- **Local E2E**：local SQLite 與 local Postgres 各一次；非 production。
- **Production E2E**：見 §4.2；由本人（或指定執行者）實際驗證並保存證據。

## 6. 風險與對策

| 風險 | 影響 | 對策 |
|---|---|---|
| Postgres port 改動 fencing/lease/content 語意 | 重複正式任務、重複計費、狀態卡死 | 共用 SQL 邏輯、保留原狀態機；針對每個狀態與競賽寫 Postgres 測試；A/B + adversarial + CISO review |
| 多實例 race | 同一 idempotency key 雙 owner 或預算超額 | transaction-scoped advisory lock + 既有 unique/partial constraints；併發實測 |
| Secret 洩漏/SSM fallback | credential exposure、GCP 嘗試打 AWS | Secret Manager env 注入、只在 postgres 路徑使用環境 secret、缺者 fail closed、日誌/報告掃描 |
| Global advisory lock 吞吐 | formal 請求排隊 | formal 量低；量測 P95/lock wait；超過閾值再評估 per-namespace lock，不在首版增加複雜度 |
| Cloud SQL 連線槽不足 | API 429/502/ timeout | #65 連線池與批次查詢；worker concurrency 有界；部署前量測；平台層升降需 Eric 授權 |
| Worker/scheduler timeout | formal job 卡住不完成 | 量測 pipeline/snapshot 時長（local snapshot 869s）；設定 job timeout/排程與告警；不以手動 job 當長期機制 |
| Migration 失敗 / 角色權限 | production 不可用或權限過大 | pre-check、備份、隔離還原、app 無 DDL；每次正式 migration 前保存 rollback 證據 |
| LLM 路線未決但 UI 暗示 AI | 使用者誤解 | `llm_mode=off` 保持；UI 標示規則式/未啟用 LLM；#863 另案 |
| 錯誤碼契約漂移 | 前端誤解、回歸原 #63 問題 | 公共碼維持 #957；public_body 修正；缺設定用可診斷 log/metric/runbook；不以新 error code 取代 |

## 7. 實作順序

1. 本 plan 的 CISO + CPO/compliance pre-execution review；處理所有 conditions。
2. Postgres store/budget adapter 與 shared projection/runtime 接線；unit + local Postgres integration。
3. Migration 材料與 local Postgres schema/role tests；不得先動 production。
4. Worker/Cloud Scheduler 接線、Secret Manager 清單；API/worker 共用 authority 的 local Postgres E2E。
5. Pre-push gate、A/B + adversarial + CISO/CPO code review；develop→main/release；版本 bump。
6. 取得 production DB/Secret/deploy exact 授權與備份/還原 evidence；依序 migration、Secret Manager、Cloud Run API/worker、Cloud Scheduler、資料回填。
7. Production 實測（§4.2）、rollback 演練、更新 Gitea/文件/收據。

## 8. 先審 review brief

### CISO

請針對以下問題回報 PASS / 條件 PASS / REJECT，列出具體阻擋理由：

1. Postgres adapter 共用 SQL 邏輯 + transaction-scoped advisory lock 是否足以維持 fencing/lease/content/budget 一致性；有無應改為 row-level lock 或更強的隔離級別？
2. formal secret 由 Secret Manager 掛 env、Postgres 路徑禁用 AWS SSM fallback、Cloud Run 最小 IAM；是否有 key rotation、secret 外洩、runtime log 的額外要求？
3. Production DB 權限（owner migration、app CRUD、readonly SELECT、app 無 DDL）與 migration 執行者/備份/rollback 是否符合安全邊界？
4. 既有 503 `idempotency_unavailable` 公共碼與 internal diagnostics 的界線是否可接受？有無 rate limit、replay、content guard、HMAC key 選擇的可濫用性？
5. Formal worker job、Cloud Scheduler、Cloud SQL connection pool 是否有 DoS/資源耗盡的未解風險？是否同意在本 plan 條件下執行 local Postgres 實作，production 變更另經 exact 核准？

### CPO / compliance

請針對以下問題回報 PASS / 條件 PASS / REJECT，列出具體阻擋理由：

1. Scope 是否符合 #74 與目前 goal，且沒有用 fail-closed/停用 UI 冒充完成？production release/DB/secret 的授權邊界是否清楚？
2. 正式分析在 `llm_mode=off`、BYOK 自付解讀維持獨立的情況下，UI/文案宣稱是否會誤導使用者以為 formal LLM 已上線？需要哪些明確標示？
3. Production 資料產出、worker 排程與 #62/#64/#65 的 QA 需求是否完整納入；資料空、舊、缺時是否保持誠實？local snapshot 869s 是否需要在使用者文案/預期上揭露？
4. 成本/預算（daily cap、budget reservation）與使用者可付出（BYOK）是否有需要產品/金流/合約層確認的邊界？
5. 同 key replay、reused/relocalized、retention 與使用者可見的錯誤文案是否符合 #957；有無應補的使用者通知、retention 或 audit 義務？

## 9. Fallback

- Review REJECT 或條件無法全部落實：**不進入 Postgres authority production 實作**；保留 #74 為 blocked，不以停用 formal 假裝完成、不將 #63 fail-closed 分支合併。
- Local 可繼續用 SQLite authority 作開發/測試，但 UI 不宣稱 production formal 已可用。
- 若 implement 後 local Postgres 測試不過：不合併、不部署、不建 production secret/migration。
- 若 production canary/E2E 失敗：先停在受控 rollback（前一版 image/env、保留 additive tables 並依 rollback 材料決定），不得以假 fallback、mock 成功或關閉 monitor 收尾。

## 10. 交付紀錄

- 先前 fail-closed 分支 `fix/63-formal-analysis-fail-closed` e6de4af7：不採用；#63 worktree 已 blocked 封存；branch 保留。
- 目前 #74 分支：`fix/74-gcp-formal-authority`；base `e8fdf7f9c00bbc9988a504bd52f2082e63174484`；已有 commit `44f16538`（terminal error serialization fix）。
- Capacity/Cloud SQL (#65): release must measure connection headroom for the shared `db-f1-micro` before enabling API/worker formal pools, data refresh, and purge; bounded pools are not a substitute for capacity measurement.
- Read-only production preflight（2026-12-15）：public Web `/api/health` 仍是 **0.29.2**；API/Web image 為 `full-5e810b6`，worker `v0.29.2`；API env 缺 `TRUSTFORGE_ENV=production`/formal backend/`ANALYSIS_BACKEND`；無 TrustForge scheduler、無 formal keyring secrets。未做任何 production 寫入。詳細見 `docs/runbooks/GCP-FORMAL-RUN-RELEASE-PREFLIGHT.md`；仍需 Eric exact per-release authorization、CDO migration/backup 批准、CISO/CPO re-review、pre-push/release profile。
- 2026-12-15 pre-execution review 已完成，兩份均 CONDITIONAL PASS（細節見 §11）。
- 實作進度（2026-12-15）：已新增 PostgreSQL store/budget adapter、bounded pool、transaction advisory lock、DB-clock lease 與 local Postgres integration tests；local Postgres tests 5 passed（不依賴 production）。Migration materials 已加入 `docs/db-steps/gcp-formal-run-authority/`，尚未套 production。Runtime selection、API/worker wiring、Secret Manager、CISO/CPO production blockers 與 browser/UI QA 尚待後續 rounds 完成。
- Runtime 接線（2026-12-15）：`TRUSTFORGE_FORMAL_RUN_BACKEND` 明確選擇後端；production 只接受 `postgres`，缺 backend/DB/secret fail closed，無 SQLite/DynamoDB fallback。Store 與 budget 共用 bounded pool；`formal_run_coordinator` 在 `ANALYSIS_BACKEND=postgres` 時直接建立 Postgres `AnalysisFlow()`，不再要求 shared SQLite absolute path；worker script 會辨識 backend postgres 並组成 formal worker；postgres/production 不讀 SSM。Formal-named tests **180 passed**（含 real local PostgreSQL runtime selector test）；atomic-batch script consistency tests 41 passed。尚未部署。
- Key rotation（2026-12-15）：caller/idempotency/retention/fingerprint/content 皆支援 plural JSON keyring + active key id；candidate lookup 覆蓋跨 retention scope、fingerprint 與 content guard（含跨 scope content guard）。FormalRunSecrets 對重複/短/missing active 等 fail closed；legacy Dynamo content rotation 明確拒絕。Overlap/rollback runbook 見 `docs/runbooks/GCP-FORMAL-RUN-KEY-ROTATION.md`；rotation tests、local real PostgreSQL rotation tests 與 all formal-named tests **212 passed**。仍未 production re-review。
- Shared admission + redaction（2026-12-15）：anonymous formal endpoint 在 production/postgres 改用 Cloud SQL `formal_rate_limit` fixed-window 計數（client source hash、跨實例、fail-closed；不信任 caller-mintable scope cookie）；local SQLite 保留 per-instance behavior。Postgres store/budget/rate limiter 的 psycopg 錯誤轉成 generic `IdempotencyUnavailable`，log 只留 operation/type/sqlstate；formal API/context 的 generic failure log 也 redacted。Migration materials 增加 `formal_rate_limit` 與 least-privilege grants。仍需 scheduler/purge、re-review。
- CPO release conditions（2026-12-15）：正式/多角度 UI 改為規則式（未啟用 LLM），confirm dialog 標示分析方式與公司負擔（BYOK 仍為獨立自付）；補正式 428/409/429/503 錯誤 mapping 與 zh/en 文案。terminal 409/429 改提供「建立新請求」，經既有 confirm gate 後以新 request/nonce 產生新 Idempotency-Key；transient scope/in-progress/503 保留同鍵重試。新增 `tests/test_formal_budget_reservation.py` 的 $0 actual settle 釋放 headroom 測試、retention/audit 與 freshness/cost runbook。Frontend full suite **1098 passed**、`npm run build` 成功、targeted lint 0 errors（4 既有 warnings）；browser QA 已在 branch source 執行（Playwright e2e **65 passed**、J06b terminal 429 new-key；source missing/failure J04）；local canonical release 套用與 production re-review 尚待。Retention notice 仍待 CPO/legal 確認（`GCP-FORMAL-RUN-RETENTION.md`）。Retained-result 錯誤 slice 已補：先前結果保留時，正式 409/429 仍顯示 new-request、transient 503 顯示同鍵 retry（`AnalyzePage.resultPreservation.test.tsx` 5 tests；frontend full **1098 passed**）。
- CISO implementation re-review（2026-12-15，independent）：**CONDITIONAL**（production 未批准）。P1：production Web proxy 只轉發 allowlist，漏 Idempotency-Key/formal scope cookie，response 丟 Set-Cookie；且 API 缺 TRUSTFORGE_TRUST_PROXY/MANAGED_INGRESS、proxy 丟 X-Forwarded-For，所有匿名使用者共用一個限流 bucket。已修：proxy 轉發 idempotency key、只轉發 formal scope cookie、轉發 Set-Cookie/Retry-After、由 Cloud Run 最後一個 XFF 產生可信 X-Real-IP；release preflight 要求 API 開 trust-proxy+managed-ingress，production-origin E2E。P2：admission 在 acquire 後—新增 pre-authority `analysis-transport` shared gate（保留 durable replay owner-limiter bypass 契約）；production keyring 強制 plural + explicit active IDs（scope 亦同）；P3：data-check 加 app-login、owner/DDL、purge NOLOGIN 檢查；pgAudit DDL/GRANT alert 材料 `audit-alert.md`。Node proxy tests 9 passed、formal backend **226 passed**、security/BYOK/ops 145 passed。CISO follow-up（reviewed a78fab07）確認上述 P1/P2/P3 已 address；剩餘兩個 contract gaps 已修：proxy 追加轉發 `Idempotency-Replayed`；transport 429 改為 transient `rate_limited`（同鍵 retry，附 `Retry-After`），terminal `analysis_rate_limited` 仍走 new-request。data-check 移除前置 REVOKE 並加 app-login/purge-role direct CREATE 檢查。CISO final follow-up（7eeb5a36）為 **PASS at code/document level for the CISO findings**（production 仍未批准；無 code-level blocker）。仍需 production-origin/cookie/多 client/spoofed-XFF E2E、pre-push/release profile、CDO/Secret/IAM/容量證據與 Eric exact 授權。
- CPO implementation re-review（2026-12-15，independent）：**CONDITIONAL**；rule-based/no-LLM copy PASS；retained-result recovery gap 已修並補測試。仍 open：(1) retention notice / analysis-question retention 需 CPO/legal 決策；(2) `$0 llm-off`/cap 0 policy 需 CPO/ops 明確接受，或另開 zero-reservation contract（現行正 $3 cap，實際 $0 settle 只釋放 transient headroom；已補 Postgres zero-settle test）；(3) J04 的 failure 是 status API 502，不是 scheduler-run failure browser 證據，需 live schedule→freshness QA；(4) local canonical/production E2E 與 exact authorization。
- Retention + scheduler（2026-12-15）：新增 `trustforge_purge_role`、purge DB login contract 與 `scripts/purge_formal_run_authority.py`（terminal 到期轉 tombstone、tombstone 30 天/等 key epoch 關閉、content guard 300s、rate-limit 7 天；advisory lock first）。新增 Cloud Scheduler/worker material：`scripts/run_with_pg_scheduler_lock.py`（session lock 防 overlapping executions）、`scripts/run_gcp_data_refresh.sh`、worker/data-refresh/purge job 與 OIDC Scheduler、無 allUsers、bounded retries、30min freshness target；Runbook `docs/runbooks/GCP-FORMAL-RUN-SCHEDULERS.md`。Formal-named tests **226 passed**（含 real local PG purge/rate-limit tests）。Production scheduler 尚未執行，仍需授權與 live evidence。

## 11. Pre-execution review disposition（2026-12-15）

兩份 independent review 均由未參與本 plan 的 agent 執行，回報 CONDITIONAL PASS；無 PASS 之處不得當成 production 已通過。Local Postgres 實作依 CISO 條件進行；production 在下列 blockers 收斂後需 re-review。

### CISO（CONDITIONAL PASS；local Postgres work only，production 另行 gated）

- 交易/並發：advisory lock 必須是**非 autocommit 明確交易**的第一個 statement；`pg_shim.connect_analysis_flow` 的 autocommit=True 會使 lock 失效。保留 conditional UPDATE/PK/partial-unique 謂詞；加 `lock_timeout`/`statement_timeout` 與 bounded pool。leases 用 `timestamptz` + DB 時鐘，不用 app now/REAL。Row-level lock/SERIALIZABLE 非必要。
- Key rotation：目前 caller/idempotency/fingerprint/content/retention 各僅一個 key id；輪替會使舊 receipt 不可達。需要 candidate-key lookup、重疊期 runbook、測試；Secret Manager version 本身不足。另要求 Cloud Run 設 `TRUSTFORGE_ENV=production` 以取得 Secure/__Host scope cookie；secrets/DSN log redaction。
- DB 最小權限：app 不必對 budget/content guard 有 DELETE；只有 idempotency cleanup 需要。Owner migration 後收回 temporary grant、保留 GRANT/DDL audit。Rollback 不得在 receipts 尚存時直接 drop tables。
- 公共 503 契約可保留，但 psycopg/DB 詳細錯誤必須 redacted。Formal endpoint 目前匿名且 scope cookie 可由呼叫端自行取得；admission 限流是 per-instance in-memory，可被繞過並消耗 global cap。Production 暴露前需 **shared per-caller rate limit 或 auth**。
- Worker/scheduler：trigger 不可 allUsers；bounded retries、非重疊排程、bounded DB pool；新增 expired formal rows 的 scheduled purge/retention。上述完成後才可做 production exposure；CISO 同意先做 local Postgres。

### CPO / compliance（CONDITIONAL PASS；Q1 PASS）

- UI copy 仍暗示 LLM：`hermesI18n.tsx` 與 onboarding 的「AI 分析助手」等；正式分析是 `llm_mode=off`。需把「規則式／未啟用 LLM」寫清楚（zh/en）並做 UI QA；這是 release deliverable，不只是文件。
- 需定義 production fetch cadence、freshness SLA、as-of/stale/missing UI；869 秒只是內部量測，不放使用者文案。補 executed browser QA（formal flow、#62 no-live、scheduler failure），並關掉 §4.1 的 local UI validation 決策。
- Production daily cap：local $10 不是 production 值；GCP-native source/authorizer，default `${budget_guard.py}` $3 需明確設定。$0 llm-off reservation 不得鎖死正式 run。Formal 是匿名/公司負擔，需在 confirm dialog 告知；BYOK 才 user-pay；本 plan 不變更 billing。
- Q5 BLOCKER：UI retry 重用同一 idempotency key，但 terminal 429 budget/rate 會重播 24h，重試無法自然恢復。需 428/409/429/503 的映射文案、可用的「new request」/新的 key recovery，以及測試。另需記錄 retention/GC/tombstone 期間與 audit log（不得含 raw question/key），確認 retention notice 需求。

以上條件已納入本 plan 的實作與 production gate；若 implementation 不能滿足，停在 local 或 rollback，不使用停用/假資料收尾。
