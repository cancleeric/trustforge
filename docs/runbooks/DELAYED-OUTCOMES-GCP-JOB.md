# Delayed Outcomes（T+1 / T+7 / T+14）GCP Cloud Run Job 部署 Runbook

> Issue: **#1115**（語意依據：#501 / `docs/decisions/OUTCOME-SEMANTICS-2026-07-23.md`）
>
> 狀態：**程式與契約測試就緒；生產排程尚未建立（預設 fail-closed）**
>
> ⛔ **授權邊界**：本文件僅供 Eric 授權後由受控發版流程執行。#1115 本單**不建立任何雲端資源、不執行 DB migration、不連 live DB**。在下列前置全部完成前，禁止開啟 `TRUSTFORGE_DELAYED_OUTCOMES_ENABLED`。

## 1. 架構與執行契約

```text
Cloud Scheduler（UTC cron，建議每小時）
  └─ HTTP POST :run（OAuth2，最小 IAM SA）
       └─ Cloud Run Job：trustforge-delayed-outcomes-production（one-shot）
            image: asia-east1-docker.pkg.dev/squid-com-hurricanesoft/trustforge/worker:<tag>
            command: ["python"]
            args: ["scripts/run_delayed_outcomes.py"]
            ├─ 雙重 flag 檢查（未開啟 → 印 disabled JSON，exit 0，零 DB／零網路）
            ├─ MarketDataAuthorityPort（PIT-safe 交易日曆＋官方收盤價；未配置 → authority_unconfigured，exit 2）
            └─ Cloud SQL PostgreSQL（trustforge.learning_events，冪等狀態機＋單調 revision 鏈）
```

| 元件 | 值／說明 |
|---|---|
| GCP project / region | `squid-com-hurricanesoft` / `asia-east1` |
| Cloud Run Job 名稱 | `trustforge-delayed-outcomes-production`（one-shot，**非** Service，不監聽 `$PORT`） |
| 容器映像 | 與 `trustforge-worker-production` 相同的 `Dockerfile.worker` 映像（須含 #1115 的 `COPY scripts/run_delayed_outcomes.py`） |
| Job command / args 契約 | 統一為 `command=["python"]`、`args=["scripts/run_delayed_outcomes.py"]`（腳本路徑只放 `args`；⚠️ 勿使用 image 預設 `--daemon` CMD，也勿沿用 `run_analysis_flow.py`）。`gcloud run jobs execute` **不支援 `--command`**（exit 2）；操作前先 `gcloud run jobs describe` 記錄原始 `command`/`args`，以 `gcloud run jobs update` 修改後再 `execute --wait`。若現有 Job 的 `command` 已含腳本路徑，`--args` 只能放旗標／參數，**不可重複放腳本路徑** |
| Job timeout / 並發 | timeout `600s`；`max_retries=0`（重試由程式內有界退避控制，避免 Job 層重試放大）；單次執行 `task_count=1` |
| DB | Cloud SQL `squid-postgres-prod` 的 `trustforge_db`（schema `trustforge`） |
| 語意版本 | `delayed-outcome.v1`；邏輯鍵 `(tenant_id, analysis_id, horizon, contract_version, market_data_variant)` |

### 冪等與 revision 狀態機（Cloud SQL PostgreSQL）

1. **邏輯鍵去重**：`logical_key = sha256(tenant_id, prediction_id, horizon, contract_version, market_data_variant)`；實體 `outcome_id = sha256(上述五鍵 + market_data_revision + outcome_version)`。
2. **到期才評估**：`matures_at = target_session.scheduled_close_at + publication_lag_sla`（24/7 UTC 為 1h、session venue 為 4h）。`as_of < matures_at` 且非既有 `unavailable` 恢復檢查時，回報 `not_due`，**不寫入**。
3. **狀態未變不重複寫版**：若最新 revision 的 `(source_event_identity, market_data_revision, maturity, reason_code, start_session, target_session, matures_at)` 與本次計算完全一致，回報 `idempotent`，不新增列、不增加 `outcome_version`。
4. **單調遞增與 supersede 鏈**：
   - `as_first_known`：一旦 `labeled` 或過 72h cutoff 轉缺價 `unavailable` 即為終態（`already_terminal`），後續 provider 修訂不改寫；`CALENDAR_GAP` 不視為永久終態（先給 72h 寬限，且日曆補齊後仍可結案）。
   - `latest_official`：官方收盤修訂（含已準時 labeled 後 >72h 的正式追溯修訂，如拆股回溯調整）或晚到資料（D8）到貨時，新增 `outcome_version + 1` 並設 `supersedes_outcome_id = 前一版 outcome_id`；`outcome_version` 從 1 開始嚴格單調遞增（上限 100 版／邏輯鍵）。
   - 晚到資料（`available_at > matures_at + 72h`）不得直接產生 v1 `labeled`，必須先有 `unavailable(LATE_AFTER_CUTOFF)` 前版才能建立 labeled successor。
   - **候選公平排程（EDF＋輪轉分頁分桶）**：`list_predictions` 以 **EDF** 選取已到期單：未觀測／`pending` horizon 以到期下界（`available_time + 1d/7d/14d`）排程，可恢復的 `unavailable(CALENDAR_GAP/LATE_AFTER_CUTOFF)` 於記錄 **1 小時後**重回每小時 EDF 佇列（排序上未觀測到期單優先於純恢復單，杜絕雙向飢餓）；已 `labeled`（`latest_official` 修訂監測）與暫未到期單則以剩餘名額走 **24 個小時雜湊分桶＋輪轉 `OFFSET ((visit * remaining) % bucket_total)`**（步進與頁大小一致，預設監測窗口 45 天），單桶筆數大於 `limit` 也能逐輪推進直至全量覆蓋。anti-join／LATERAL 走 `idx_learning_events_outcome_source`（含 `source_event_identity`、`market_data_variant`、`contract_version`、`horizon`）。
5. **資料庫層防分叉與跨 `as_of` 收斂**：`INSERT ... ON CONFLICT DO NOTHING` 搭配 `PRIMARY KEY (identity)` 與 `UNIQUE (logical_key, revision)`。兩個 Job 以不同牆鐘 `as_of` 產生同一 `outcome_id` 時，`labeled_at`／`available_time` 等執行時戳差異會在衝突後按 `(logical_key, revision)` 重讀勝出事件並驗證語意等價，收斂為 `idempotent`；若為不同語意內容（如 `latest_official` 新行情），則拋出暫時性衝突，於重試時重讀 `current_outcome` 後 supersede 或收斂，**不需檔案鎖**。
6. **不可冒充生產权威**：runner 會以 NFKC＋`casefold()` 正規化檢查，拒絕 `FixtureAuthorityRegistry`（含子類）及 `authority_id`、`calendar_id`、`provider`／`dataset_version`／`methodology_version` 含 `fixture`／`synthetic`／`mock`／`dummy`／`fake`／`sandbox`／`stub`／`sample` 的來源，也拒絕 `split-v1`／`split_v1` 等變體；並核對 `MarketDataSnapshot.authority_id == authority.authority_id`。
7. **校準下游銜接**：`delayed_outcome_labeler.validate_canonical_delayed_outcome(..., trusted_market_data_authority=...)` 與 `calibration_dataset.build_confidence_calibration_dataset(..., trusted_market_data_authority=...)` 保留原 fixture 路徑不變，新增向後相容的生產权威驗證分支（向权威重取 PIT 日曆與價格快照並做逐位元 canonical 重算比對）。

## 2. 啟用前置檢查清單（全部必要）

- [ ] **CEO／Eric 生產排程授權**：Eric 明確核准建立 Cloud Scheduler 與 Cloud Run Job。
- [ ] **生產價格與日曆权威（#501 §9.1）**：目前 CEO disposition 為 `PRODUCTION SCOPE = EMPTY`。必須先由 CEO/CPO 核准具名 provider、dataset/version、split-adjusted methodology（排除 cash dividend）、授權與 instrument/calendar 對應，並提供通過 `MarketDataAuthorityPort` 契約的 adapter；禁止用 fixture 或 `split-v1` 冒充。
- [ ] **CDO 受控 migration：`trustforge.learning_events`**（CTO 不建表、不改 schema）：
  - 材料已備妥於 **`docs/db-steps/gcp-learning-events/`**（`pre-check.sql`、`migration.sql`、`import-verify.sql`、`data-check.sql`、`rollback.sql`、`README.md`，**僅材料未執行**），由 CDO 依六步異動流程受控執行。
  - 必要欄位與約束：`identity TEXT PRIMARY KEY`、`UNIQUE (logical_key, revision)`、`(tenant_id, available_time DESC, entity_id)` 部分索引、envelope 綁定 `CHECK`、拒絕 `UPDATE`/`DELETE`/`TRUNCATE` 的 append-only trigger。
  - 權限：`trustforge_app_role` 僅 `SELECT, INSERT`；`trustforge_readonly_role` 僅 `SELECT`。
  - ⚠️ 若資料表不存在或權限不足，store 會偵測 SQLSTATE `42P01`／`42501` 並 fail-closed 回報 `store_unconfigured`（exit 2，含單筆寫入階段發生時）。
- [ ] **預測事件來源入庫**：runner 從 `trustforge.learning_events` 讀取 `kind='historical_non_evidentiary'` 且 `event_type='analysis-quality.v1'` 的預測。**#1114／PR #1573 已提供 `PostgresLearningEventStore` 接線**（`three_track_wiring.py` 在設定 `ANALYSIS_BACKEND=postgres` 且完成 CDO `gcp-learning-events` migration 時即寫入同一個 Cloud SQL store，不再落容器 ephemeral 磁碟）；預設仍關閉，待 Eric 授權後依 `THREE-TRACK-GCP-ENABLEMENT.md` 開啟。
- [ ] **LLM 路線（#863）與穩定觀察（#1114）**：確認上游預測品質與觀察期結論，避免在管線未穩定時放大結案量。
- [ ] **安全與成本審查**：依 `AGENTS.md`，涉及安全與成本之變更須完成 harper（CISO）與 gray（CPO）審查及 `/codex-review`。

## 3. 映像打包與 Wiki 服務名稱登記

1. **確認 `Dockerfile.worker` 打包**：本 PR 已加入 `COPY scripts/run_delayed_outcomes.py ./scripts/run_delayed_outcomes.py`。建置新 worker image 前，確認 `tests/test_delayed_outcome_runner.py::test_dockerfile_worker_packages_delayed_outcomes_entrypoint` 通過。
2. **Wiki 服務名稱登記提醒**：建立 Job 與 Scheduler 前，先將新資源名稱登記到 Wiki **`shared/runbooks/gcp-cloud-run-naming`**（project `squid-com-hurricanesoft`、region `asia-east1`）：
   - Cloud Run Job：`trustforge-delayed-outcomes-production`
   - Cloud Scheduler：`trustforge-delayed-outcomes-production-hourly`
   - Runtime SA：`trustforge-worker-runtime@squid-com-hurricanesoft.iam.gserviceaccount.com`（沿用或依 Wiki 登記）
   - Scheduler SA：`trustforge-scheduler-delayed-outcomes@squid-com-hurricanesoft.iam.gserviceaccount.com`
3. 更新 `docs/PRODUCTION-TARGET.md` 與 `docs/architecture/PRODUCTION-ARCHITECTURE-GCP.md` 的「現行未接項目／排程」段落（僅在實際上線驗收後更新，勿提前標記已上線）。

## 4. 最小 IAM（Least Privilege）

| 身分 | 角色／權限 | 範圍 | 說明 |
|---|---|---|---|
| Scheduler SA | 自訂角色（僅 `run.jobs.get`、`run.jobs.run`） | 僅 `trustforge-delayed-outcomes-production` Job | 用於呼叫 Jobs API `:run`；勿授 `roles/owner`、`roles/editor` 或專案級 `run.admin` |
| Runtime SA（worker） | `roles/cloudsql.client` | 專案／Cloud SQL 執行個體 | 經 `/cloudsql/<connection-name>` Unix socket 連線 |
| Runtime SA（worker） | `roles/secretmanager.secretAccessor` | 僅 Secret `trustforge_app`（純 DB 密碼） | 路徑 A：hAuth 掛載 `/var/run/hauth-app/dsn`；路徑 B：env 注入後即寫入 `0600` tmpfs 並從 env 移除（見 §6） |
| Runtime SA（worker） | Cloud SQL `trustforge_app` | `trustforge.learning_events` 的 `SELECT, INSERT` | 無 DDL、無 TEMP、無 UPDATE/DELETE、無密碼讀取以外的 Secret 權限 |

## 5. 環境變數契約

| 變數 | 預設 | 說明 |
|---|---|---|
| `TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED` | 未設（關） | 三重學習總開關；必須為 `1` |
| `TRUSTFORGE_DELAYED_OUTCOMES_ENABLED` | 未設（關） | 本 Job 專用開關；必須為 `1` 才會執行 |
| `TRUSTFORGE_MARKET_DATA_AUTHORITY` | 未設 | 生產权威選擇器；未設或 `fixture*`／`synthetic*` → `authority_unconfigured`（exit 2） |
| `TRUSTFORGE_DATABASE_HOST` | 無（必填） | `/cloudsql/<project>:<region>:<instance>` |
| `TRUSTFORGE_DATABASE_PORT` | `5432` | PostgreSQL port |
| `TRUSTFORGE_DATABASE_PASSWORD_FILE` | 無（必填） | `/var/run/hauth-app/dsn`（純密碼檔，禁止記錄內容） |
| `TRUSTFORGE_DELAYED_OUTCOMES_VARIANT` | `as_first_known` | `as_first_known` 或 `latest_official` |
| `TRUSTFORGE_DELAYED_OUTCOMES_TENANT` | `trustforge` | 受信 tenant id |
| `TRUSTFORGE_DELAYED_OUTCOMES_LIMIT` | `200` | 單批預測上限（1..1000） |
| `TRUSTFORGE_DELAYED_OUTCOMES_MAX_ATTEMPTS` | `3` | 單筆最大嘗試次數（1..10） |
| `TRUSTFORGE_DELAYED_OUTCOMES_RETRY_BUDGET_SEC` | `45` | 單筆重試總牆鐘預算秒數（硬上限 `120`s；指數退避＋jitter 的 sleep 不逾剩餘單筆／批次預算） |
| `TRUSTFORGE_DELAYED_OUTCOMES_DEADLINE_SEC` | `480` | 批次總牆鐘截止秒數（硬上限 `540`s < Cloud Run `600`s timeout）；到期停止領取新工作 |

### Exit code 與去敏 summary JSON

| Exit code | `status` | 意義與 Cloud Scheduler 處置 |
|---:|---|---|
| `0` | `disabled` | 任一開關未開；零副作用，正常結束 |
| `0` | `completed` | 批次完成且 `failed=0`（含 `dry_run=true` 或 0 筆到期） |
| `1` | `completed_with_failures` / `failed` / `deadline_exceeded` | 單筆重試耗盡／驗證失敗（已隔離，其餘筆數仍完成），或批次達 `deadline_exceeded`（停止領取新工作，已處理部分保留）；需查 Cloud Logging 的 `error_code` |
| `2` | `authority_unconfigured` / `store_unconfigured` / `invalid_configuration` | 前置未配置、缺表／權限不足（含單筆 `42P01`／`42501`）或參數／env 錯誤（含 argparse 錯誤，皆輸出單行 JSON）；**絕不编造 outcome**，應停止排程並補齊前置 |

stdout 只輸出一行 JSON summary；日誌僅含 `analysis_digest`（SHA-256 前 16 碼）、`horizon`、`maturity`、`outcome_version`、`attempts`、`error_code`，**不記錄**原始 `analysis_id`、問題文字、DB 密碼／連線字串或原始例外訊息。

## 6. 部署與 dry-run 驗收（Eric 授權後執行）

⚠️ **Secret 掛載路徑二擇一（授權前提不同）**：`gcloud run jobs` v2 **不支援**以 `/` 開頭的 key 掛載 secret volume（會拋 `ConfigurationError`）；`/var/run/hauth-app/dsn` 是由集團 **hAuth 部署控制面**掛載的。

- **路徑 A（首選，正式上線）— 經 hAuth 受控部署**：由 Eric 授權走 hAuth release workflow，將 `trustforge_app`（純密碼）掛載至 `/var/run/hauth-app/dsn`，並設定 `TRUSTFORGE_DATABASE_PASSWORD_FILE=/var/run/hauth-app/dsn`（密碼不進容器 env）。
- **路徑 B（僅限手動 gcloud 應急／驗收，需 Eric 授權）**：以 `--set-secrets=TRUSTFORGE_DB_PASSWORD=trustforge_app:latest` 注入，並直接呼叫受版控的 **`scripts/run_delayed_outcomes_gcp.py`**（已隨 `Dockerfile.worker` 打包）。該腳本以 `os.open(..., 0o600 | O_EXCL)` 將密碼寫入 `/tmp/.tf-db-pw-<pid>` tmpfs 檔、`os.environ.pop` 清除環境變數後 `exec` 主程式；`--args` 不含任何 `;` 或程式碼字串，不會被 gcloud 分隔符切斷：
  ```bash
  --command="python" --args="scripts/run_delayed_outcomes_gcp.py,--dry-run,--limit,50"
  ```
  ⚠️ **殘留邊界**：`--set-secrets=ENV=...` 在容器啟動瞬間會將密碼注入 bootstrap 行程的 env（僅存在於記憶體，不進 argv／日誌）；entrypoint 在 `exec` 前已將其從 env 移除，因此長駐執行的 runner 行程 env 與 `/proc/<pid>/environ` 皆不含明文密碼，tmpfs 檔權限為 `0600`。若要求連啟動瞬間都不經 env，必須使用路徑 A（hAuth 檔案掛載）。

以下指令以**路徑 B** 為例（先保持雙重開關關閉）：

```bash
PROJECT=squid-com-hurricanesoft
REGION=asia-east1
JOB=trustforge-delayed-outcomes-production
IMAGE=asia-east1-docker.pkg.dev/${PROJECT}/trustforge/worker:<approved-tag>

# 1) 建立 one-shot Job（路徑 B：受版控 entrypoint；正式上線請改用路徑 A hAuth）
gcloud run jobs create "${JOB}" \
  --project="${PROJECT}" --region="${REGION}" \
  --image="${IMAGE}" \
  --service-account="trustforge-worker-runtime@${PROJECT}.iam.gserviceaccount.com" \
  --set-cloudsql-instances="<project>:${REGION}:squid-postgres-prod" \
  --set-secrets="TRUSTFORGE_DB_PASSWORD=trustforge_app:latest" \
  --set-env-vars="TRUSTFORGE_DATABASE_HOST=/cloudsql/<project>:${REGION}:squid-postgres-prod,CACHE_BACKEND=postgres" \
  --command="python" \
  --args="scripts/run_delayed_outcomes_gcp.py,--dry-run,--limit,50" \
  --task-timeout=600s --max-retries=0

# 2) 雙重開關關閉時驗收：exit 0、status="disabled"、零 DB 連線
gcloud run jobs execute "${JOB}" --project="${PROJECT}" --region="${REGION}" --wait

# 3) 前置全部完成後，暫時以 Job 層 env 做受控 dry-run（仍不寫入；路徑 B 保留原 bootstrap args 即可）
gcloud run jobs update "${JOB}" \
  --project="${PROJECT}" --region="${REGION}" \
  --update-env-vars="TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED=1,TRUSTFORGE_DELAYED_OUTCOMES_ENABLED=1,TRUSTFORGE_MARKET_DATA_AUTHORITY=<approved-authority-id>"
gcloud run jobs execute "${JOB}" --project="${PROJECT}" --region="${REGION}" --wait
```

**Dry-run 分階段驗收標準**：
- **階段 A（权威 adapter 尚未註冊前）**：`resolve_market_data_authority` 預設無任何內建 adapter（#501 §9.1 scope 仍為 EMPTY），即使設定 `TRUSTFORGE_MARKET_DATA_AUTHORITY=<approved-authority-id>`，預期行為為 **exit 2** 且 stdout 為單行 `{"status":"authority_unconfigured",...}`，在連 DB 前停止、零寫入。程式測試可透過 `register_market_data_authority(name, factory)` 註冊測試用权威驗證完整 dry-run 流程（生產禁用 fixture 註冊）。
- **階段 B（核准的生產权威 adapter 註冊並完成 CDO migration 後）**：
  - Cloud Logging 無任何 DB 寫入；`trustforge.learning_events` 筆數前後不變。
  - stdout summary 為 **exit 0**：`dry_run=true`、`status="completed"`、`created=0`、`closed=0`，且 `would_create`／`would_close`／`due_by_horizon`（`T+1`／`T+7`／`T+14`）與抽樣預測的預期到期日一致。
- 兩階段的日誌與 summary 皆不得含任何密碼、DSN、原始問題或完整 `analysis_id`。

## 7. 正式啟用與 Cloud Scheduler 掛載

1. 將 Job 改為正式執行（路徑 A hAuth：`command=["python"], args=["scripts/run_delayed_outcomes.py"]`；路徑 B：`command=["python"], args=["scripts/run_delayed_outcomes_gcp.py"]`，移除 `--dry-run`／`--limit` 後 `gcloud run jobs update`）。
2. 手動執行一次 one-shot 並確認 exit 0、`failed=0`、重跑同一 `--as-of` 時 `created=0`（冪等驗收）。
3. 建立每小時 Cloud Scheduler（UTC 每小時第 15 分，避開整點分析高峰）：
   ```bash
   gcloud scheduler jobs create http trustforge-delayed-outcomes-production-hourly \
     --project="${PROJECT}" --location="${REGION}" \
     --schedule="15 * * * *" --time-zone="UTC" \
     --uri="https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT}/jobs/${JOB}:run" \
     --http-method=POST \
     --oauth-service-account-email="trustforge-scheduler-delayed-outcomes@${PROJECT}.iam.gserviceaccount.com" \
     --attempt-deadline=600s
   ```
4. 觀察首 24–72 小時（涵蓋 T+1 與 72h late cutoff 邊界）的 `completed`／`failed`／`authority_unconfigured` 指標後，再回報正式上線。

## 8. 回退（Rollback）

1. **立即停用排程**：`gcloud scheduler jobs pause trustforge-delayed-outcomes-production-hourly --project="${PROJECT}" --location="${REGION}"`。
2. **關閉寫入開關**：將 Job env `TRUSTFORGE_DELAYED_OUTCOMES_ENABLED` 設為 `0`（或移除）；後續觸發會在連 DB 前直接回報 `disabled` 並 exit 0。
3. **已寫入資料處置**：`delayed_outcome` 為 append-only、非證據性（`eligible_as_evidence=false`）審計事件，**禁止**以 `DELETE`／`UPDATE` 回退；若發現权威或語意異常，保留現場供 CDO／CISO 稽核，待修正後以新 revision 或新 `contract_version` 處理。
4. **映像回退**：若需回退 worker image，注意 `trustforge-worker-production` 與本 Job 共用映像時須確認兩者 entrypoint 皆相容；回退映像不影響已提交的 append-only 事件。
