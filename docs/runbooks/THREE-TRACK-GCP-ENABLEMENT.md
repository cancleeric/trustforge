# Three-Track Learning（`analysis-quality.v1`）GCP Cloud SQL 啟用 Runbook

> Issue: **#1114**（Wave 3 關鍵缺口；下游銜接 **#1115** Delayed Outcomes）
>
> 狀態：**程式與契約測試就緒；生產尚未啟用（預設 fail-closed）**
>
> ⛔ **授權邊界**：本文件僅供 **Eric 明確授權**後由受控發版流程執行。#1114 本單**不連 live DB、不執行 DB migration、不部署、不開啟任何生產 flag**。DB schema／migration 全歸 **CDO** 依六步異動流程執行。依 `AGENTS.md`，涉及安全與成本的變更須完成 **harper（CISO）** 與 **gray（CPO）** 審查及 `/codex-review`。

## 1. 背景與修復內容

在 #1114 之前，`src/trustforge/three_track_wiring.py::_build_store(flow)` 無條件建立 `FileLearningEventStore`，把 `analysis-quality.v1` 事件寫到 `Path(flow.path).parent / "learning_events"`：

- **Cloud Run Job 資料遺失**：`trustforge-worker-production` 是 one-shot Job，容器檔案系統為 **ephemeral**。即使設定 `TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED=1`，寫入的事件也會隨 Job 結束消失。
- **下游永遠讀不到預測**：#1115 的 `PostgresDelayedOutcomeStore.list_predictions()` 掃描 Cloud SQL `trustforge.learning_events`，若上游只寫本機檔案，T+1／T+7／T+14 結案永遠沒有輸入。

#1114 新增 **`src/trustforge/pg_learning_event_store.py::PostgresLearningEventStore`**（DML-only，runtime 零 DDL），並在 `_build_store(flow)` 依後端設定選擇儲存引擎，讓預測事件直接落入 Cloud SQL `trustforge_db.trustforge.learning_events`。

## 2. 後端選擇契約

| `TRUSTFORGE_LEARNING_EVENT_BACKEND` | `ANALYSIS_BACKEND` | 實際 Store | 說明 |
|---|---|---|---|
| 未設（預設） | 未設／`sqlite` | `FileLearningEventStore` | 本機開發／測試行為完全不變（`Path(flow.path).parent / "learning_events"`） |
| 未設 | `postgres` | `PostgresLearningEventStore` | **GCP 正式路徑**；不讀取、不檢查、不建立 `flow.path` 或任何本機目錄 |
| `postgres` | 任意 | `PostgresLearningEventStore` | 明確指定 PG 學習事件後端 |
| `file`／`sqlite` | `postgres` | `FileLearningEventStore` | 僅限本機除錯明確覆寫；**禁止用於 Cloud Run** |
| 其他非法值（如拼字錯誤） | 任意 | 拒絕建立（fail-closed） | 拋 `ValueError`，由 `three_track_wiring` 既有 broad catch 記錄去敏例外並回 `None`，**不會靜默退回本機 ephemeral 磁碟，也不影響分析主路徑** |

DB 連線沿用共用「**密碼才進 Secret**」契約（`src/trustforge/pg_connect.py`）：

- `TRUSTFORGE_DATABASE_HOST=/cloudsql/<project>:<region>:squid-postgres-prod`（必填）
- `TRUSTFORGE_DATABASE_PORT=5432`（選填，預設 `5432`）
- `TRUSTFORGE_DATABASE_PASSWORD_FILE=/var/run/hauth-app/dsn`（必填，純密碼檔）
- dbname／user 固定為 `trustforge_db`／`trustforge_app`。

## 3. 與 #1115 的資料表及 `logical_key` 相容性

資料表 **`trustforge.learning_events`** 由 #1115 的材料 `docs/db-steps/gcp-learning-events/migration.sql` 定義。兩個 PG store 使用**完全相同**的 `logical_key` 規則，確保 `UNIQUE (logical_key, revision)` 在跨 writer 下仍能防止版本分叉：

- **`analysis-quality.v1`（`kind='historical_non_evidentiary'`）及其他非結案事件**：
  `logical_key = canonical_integrity_checksum({"tenant_id": tenant_id, "kind": kind, "entity_id": entity_id})`
  - `entity_id = "analysis-quality:<analysis_id>"`、`revision = 1`
  - `identity = "le1/<tenant>/historical_non_evidentiary/analysis-quality%3A<analysis_id>/v1"`
  - `available_time` 直接寫入事件 envelope 的 canonical UTC 時間（對應 `TIMESTAMPTZ`），與 `event_json->>'available_time'` 滿足 `ck_learning_events_envelope_binding`。
  - `event_json` 為完整 canonical `learning-event.v1` JSONB（含 `payload.event_type='analysis-quality.v1'`、`payload.failure.status`）。
- **`delayed_outcome` 事件（若經本 store 寫入）**：
  `logical_key = canonical_integrity_checksum({"tenant_id", "prediction_id": analysis_id, "horizon", "contract_version", "market_data_variant"})`（與 #1115 `logical_outcome_key()` 一致）。

冪等與不可變保證：

1. `INSERT ... ON CONFLICT DO NOTHING` 寫入成功回 `"created"`。
2. 同 `identity` 且 canonical bytes 完全一致 → 回 `"idempotent"`，不重複寫入。
3. 同 `identity` 但內容不同 → 呼叫 `assert_append_only` 語意拋 `LearningEventError`；同 `(logical_key, revision)` 不同 `identity` → 拋 `LearningEventError`（拒絕版本分叉）。
4. DB 層 append-only trigger 禁止任何 `UPDATE`／`DELETE`／`TRUNCATE`（含 owner）；`trustforge_app` 僅有 `SELECT, INSERT`。
5. `replay(trusted_tenant_id=...)` 以 `WHERE tenant_id = %s ORDER BY available_time ASC, identity ASC` 讀取，逐筆驗證 `provenance.checksum`、canonical identity、欄位與 envelope 綁定及租戶一致性，拒絕跨租戶或竄改列。
6. 缺表（SQLSTATE `42P01`）或權限不足（`42501`）→ fail-closed 拋出去敏 `PostgresLearningEventStoreError`（不含密碼／DSN／原始 DB 錯誤字串）；外層 `three_track_wiring` 記錄 `fail-soft` 並回 `None`，分析主路徑照常完成。

## 4. 啟用前置檢查清單（全部必要）

- [ ] **Eric 生產授權**：Eric 明確核准在 GCP 生產開啟 `TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED=1`。
- [ ] **安全與成本審查**：harper（CISO）、gray（CPO）審查及 `/codex-review` 完成且無未解決 findings。
- [ ] **CDO 受控 migration：`trustforge.learning_events`**（CTO 不建表、不改 schema）：
  - 前置 `gcp-1475`（`trustforge` schema＋三層角色）已就位。
  - 由 CDO／DBA 經 cloud-sql-proxy 依序執行 `docs/db-steps/gcp-learning-events/` 的 `pre-check.sql` → `migration.sql` → `import-verify.sql` → `data-check.sql`（六步異動流程，單一交易）。
  - 確認 `trustforge_app` 對 `trustforge.learning_events` 僅有 `SELECT, INSERT`，無 DDL／UPDATE／DELETE／TEMP 權限。
- [ ] **API／Worker 後端與連線設定**：
  - `trustforge-worker-production`（Cloud Run Job）與 `trustforge-api-production`（Cloud Run Service）皆設定 `ANALYSIS_BACKEND=postgres`。
  - 兩者皆掛載 Cloud SQL 連線（`--set-cloudsql-instances`）與上述 `TRUSTFORGE_DATABASE_*` 環境變數／Secret。
- [ ] **下游 #1115 節奏對齊**：`trustforge-delayed-outcomes-production` 可共用同一張表，但在其自身前置（含 CEO/CPO 核准的生產 `MarketDataAuthorityPort`，見 `DELAYED-OUTCOMES-GCP-JOB.md`）完成前，維持 `TRUSTFORGE_DELAYED_OUTCOMES_ENABLED=0`。

## 5. 受控啟用與單筆真實分析驗收（Eric 授權後執行）

以下指令中的 project／region／instance 請對齊 `docs/architecture/PRODUCTION-ARCHITECTURE-GCP.md`（`squid-com-hurricanesoft`／`asia-east1`）。

### 步驟 1：Flag OFF 基線確認

確認 Worker Job 目前未開啟三軌學習（或明確為 `0`）：

```bash
PROJECT=squid-com-hurricanesoft
REGION=asia-east1
WORKER=trustforge-worker-production

gcloud run jobs update "${WORKER}" --project="${PROJECT}" --region="${REGION}" \
  --update-env-vars="ANALYSIS_BACKEND=postgres,TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED=0"
gcloud run jobs execute "${WORKER}" --project="${PROJECT}" --region="${REGION}" --wait
```

預期：分析正常完成；`trustforge.learning_events` 中 `analysis-quality.v1` 筆數為 **0**（且容器本機不產生持久事件）。

### 步驟 2：開啟 flag 並執行一筆受控分析

```bash
gcloud run jobs update "${WORKER}" --project="${PROJECT}" --region="${REGION}" \
  --update-env-vars="TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED=1"
gcloud run jobs execute "${WORKER}" --project="${PROJECT}" --region="${REGION}" --wait
```

### 步驟 3：驗證真實分析寫入 `analysis-quality.v1`

由授權操作人員／CDO 以唯讀帳號查詢 Cloud SQL：

```sql
SELECT identity, tenant_id, kind, entity_id, revision, logical_key, available_time,
       event_json->'payload'->>'event_type' AS event_type,
       event_json->'payload'->>'analysis_id' AS analysis_id,
       event_json->'payload'->'failure'->>'status' AS failure_status
FROM trustforge.learning_events
WHERE tenant_id = 'trustforge'
  AND kind = 'historical_non_evidentiary'
  AND event_json->'payload'->>'event_type' = 'analysis-quality.v1'
ORDER BY available_time DESC, identity ASC
LIMIT 20;
```

**驗收標準**：
- 每一筆完成的 `analysis_jobs` 對應 **恰好一筆** `analysis-quality.v1` 列（`analysis_id = 'real-analysis-<job_id>'`，`revision = 1`，`failure_status = 'complete'`；失敗進 dead-letter 者為 `'partial'`，不會被 #1115 當成可結案預測）。
- `logical_key` 符合 `^sha256:[0-9a-f]{64}$`，`available_time` 與 `analysis_results.published_at` 一致。
- Cloud Logging 出現 `three_track_wiring emitted analysis-quality.v1 ... status=created`，且**無** `fail-soft` 例外。
- **冪等複驗**：對同一 `job_id` 重送 emission（或重跑相同輸入），回傳 `"idempotent"`，表內列數不增加。

### 步驟 4：下游可讀性驗證（#1115 就緒後）

以 `PostgresDelayedOutcomeStore.list_predictions(tenant_id="trustforge", as_of=<available_time + 2 days>, limit=50)` 查詢，確認該筆預測被正確選為 T+1 到期候選（且 T+7／T+14 尚未到期）。

## 6. 回退（Rollback）

1. **立即關閉總開關**：將 Worker／API 的 `TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED` 設為 `0`（或移除該變數）：
   ```bash
   gcloud run jobs update "${WORKER}" --project="${PROJECT}" --region="${REGION}" \
     --update-env-vars="TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED=0"
   ```
   該 flag 於每次呼叫時即時讀取（長駐行程免重啟即生效；Cloud Run Job／Service 以更新 env 為準）。關閉後**零下游 import、零 DB 寫入**，分析輸出與未啟用時逐位元一致。
2. **已寫入資料處置**：`trustforge.learning_events` 為 append-only 審計表，**禁止**以 `UPDATE`／`DELETE`／`TRUNCATE` 回退（DB trigger 亦會拒絕）。若發現異常，保留現場供 CDO／CISO 稽核，必要時以新 revision 修正。
3. **緊急停止下游結案**：若異常影響結案，一併將 `trustforge-delayed-outcomes-production` 的 `TRUSTFORGE_DELAYED_OUTCOMES_ENABLED` 設為 `0` 並暫停其 Cloud Scheduler。

## 7. 正式啟用後的 T+1／T+7／T+14 觀察閘門

生產開啟 `TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED=1` 不是終點，必須完成以下觀察並回報 CEO／Eric：

| 時間點 | 觀察重點 | 通過標準 |
|---|---|---|
| **T+1（24 小時）** | 預測落庫完整性、flag-off／on 分析一致性、`fail-soft` 日誌、#1115 T+1 結案（須過 `scheduled_close + publication_lag` 才評估） | 完成任務與 `analysis-quality.v1` 列 1:1 對應；無 ephemeral 檔案依賴；無 `42P01`／`42501`／`fail-soft` 異常；到期 T+1 正常結案 |
| **T+7（7 天）** | T+7 結案率、`idempotent`／revision 單調性、DB 儲存與索引增長、延遲與成本 | 無非預期 revision 分叉或衝突；`UNIQUE (logical_key, revision)` 無違規；儲存與查詢延遲在預算內 |
| **T+14（14 天）** | T+14 結案率、校準資料集（`calibration_dataset.build_confidence_calibration_dataset`）可用性、整體三軌閉環 | T+1／T+7／T+14 閉環數據完整且可稽核，向 CEO／Eric 提交觀察報告後再決定後續自動化或擴大範圍 |
