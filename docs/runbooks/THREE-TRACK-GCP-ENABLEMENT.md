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
  `logical_key = canonical_integrity_checksum({"tenant_id", "prediction_id": analysis_id, "horizon", "contract_version", "market_data_variant"})`。雙 writer 共用 `delayed_outcome_runner.outcome_logical_key_fields()`＋`logical_outcome_key()`：`contract_version` 與 `market_data_variant` 必須為非空 `str`，缺漏或型別錯誤（如 `1`、`None`）**雙邊一致拒絕**（`LearningEventError`），不靜默補預設值、不以 `str()` 強轉。

冪等、不可變與讀取保證：

1. `INSERT ... ON CONFLICT DO NOTHING` 寫入成功回 `"created"`；衝突時重讀**完整 8 欄**並核對實際 DB 欄位與 envelope 綁定（拒絕欄位遭竄改的列）。
2. 同 `identity` 符合以下任一情形 → 回 `"idempotent"`：
   - canonical bytes 完全一致；
   - 僅有 PostgreSQL `JSONB numeric` 無損表示差異（如 `1e20` vs 展開整數 `100000000000000000000`、`1.0` vs `1`；布林、字串、null 仍嚴格區分，不會把 `true` 當成 `1`）；
   - `delayed_outcome` 重試（`labeled_at`／`canonical_as_of` 牆鐘不同）經 #1115 `_semantically_equivalent_outcome` 判定語意等價且時間線合法。
3. 同 `identity` 但實質內容不同 → 呼叫 `assert_append_only` 語意拋 `LearningEventError`；同 `(logical_key, revision)` 不同 `identity` → 拋 `LearningEventError`（拒絕版本分叉）。
4. DB 層 append-only trigger 禁止任何 `UPDATE`／`DELETE`／`TRUNCATE`（含 owner）；`trustforge_app` 僅有 `SELECT, INSERT`。
5. `replay(trusted_tenant_id=...)` 以 `WHERE tenant_id = %s ORDER BY available_time ASC, identity ASC LIMIT %(maximum_event_count + 1)s` 讀取（依時間排序，異於檔案版的檔名雜湊排序）；decode 前檢查單筆 ≤ `maximum_event_bytes`、總量 ≤ `maximum_total_bytes`。對 `analysis-quality.v1` 額外驗證：
   - `source_record` ↔ `payload` 鏡像欄位（`analysis_id`、`run_id`、`question_id`、`answer_id`、`evidence_snapshot_id`、`versions`）與 PIT 三時間戳；
   - `canonical_integrity_checksum(payload.evidence_snapshot) == source_record.evidence_snapshot_id`，且 `evidence_stats` 筆數／來源分佈加總一致；
   - `analysis-flow` 的 `real-question-<sha256(question)[:16]>` 問題摘要綁定、`real-analysis-<run_id>` 綁定；
   - 與 `build_analysis_quality_event()` 完全對齊的型別與範圍檢查：`decision.direction`／`decision.state` 為非空字串（不限列舉，如 `hold`／`long` 皆合法）；`confidence.raw`／`calibrated`、`evidence_stats.average_trust`、`quality.missingness`、evidence `trust` 為 `[0, 1]` 有限數；`evidence_stats` 各計數、`source_distribution` 值、`stage_metrics.attempts`（正整數）、`latency_ms`（非負整數）皆拒絕布林冒充整數；`partial` 頂層 `failure`（可為摘要）與失敗 stage metric（可為詳細錯誤）各自欄位非空且 `failed_stage` 對應失敗 stage。
6. 缺表（SQLSTATE `42P01`）、權限不足（`42501`）、缺 DB 設定或未知 backend → fail-closed 拋出去敏錯誤（不含密碼／DSN／原始 DB 錯誤字串）。外層 `three_track_wiring` 對這類**可預期錯誤**輸出**單行去敏 ERROR（無 traceback），且每 `(hook, 錯誤簽章)` 在程序內 60 秒至多記錄 1 次**；只有未預期 bug 才保留 `logger.exception` 完整堆疊。分析主路徑照常完成並回 `None`。

### 無金鑰 SHA-256 的信任邊界（CISO 審查必讀）

- `learning-event.v1` 的 `provenance.checksum` 與 `evidence_snapshot_id` 是**無金鑰 SHA-256 完整性雜湊**，用於證明確定性 bytes 自洽與防止部分竄改／損毀，**不是**數位簽章或訊息鑑別碼（MAC）。
- `analysis_quality_event.py` 的 `source_record` 未包含整包 `payload_checksum`。若在 `source_record` 內新增 `payload_checksum`，會改變所有既有合法 `analysis-quality.v1` 事件的 canonical bytes 與 `provenance.checksum`，破壞既有 fixture 與跨版本重放；因此 #1114 **不變更事件格式**，改以上述鏡像欄位＋`evidence_snapshot_id`＋問題摘要＋失敗區塊交叉校驗攔截竄改。
- **受信主體（Trusted Principal）**：持有 `trustforge_owner_role`／`postgres` 或能修改 `session_replication_role`／停用 trigger 的 DB owner 有能力重算無金鑰雜湊，屬於受信主體。生產必須落實：
  1. **最小化 owner 會籍**：migration 的 `data-check.sql` 必須確認 `REVOKE trustforge_owner_role FROM postgres` 已收回臨時會籍；例行應用與排程一律使用 `trustforge_app`（無 DDL、無 UPDATE/DELETE、非 owner 鏈），禁止以 owner 身分執行日常查詢。
  2. **Cloud SQL Audit Log 即時告警**：對 `SET session_replication_role`、`ALTER TABLE ... DISABLE TRIGGER`、`DROP TRIGGER`、`CREATE OR REPLACE FUNCTION trustforge.reject_learning_event_mutation()`、以及任何 `GRANT trustforge_owner_role` 建立 Cloud Logging 告警（通知 CISO／CDO）。

## 4. 啟用前置檢查清單（全部必要）

- [ ] **Eric 生產授權**：Eric 明確核准在 GCP 生產開啟 `TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED=1`。
- [ ] **安全與成本審查**：harper（CISO）、gray（CPO）審查及 `/codex-review` 完成且無未解決 findings。
- [ ] **CDO 受控 migration：`trustforge.learning_events`**（CTO 不建表、不改 schema）：
  - 前置 `gcp-1475`（`trustforge` schema＋三層角色）已就位。
  - 由 CDO／DBA 經 cloud-sql-proxy 依序執行 `docs/db-steps/gcp-learning-events/` 的 `pre-check.sql` → `migration.sql` → `import-verify.sql` → `data-check.sql`（六步異動流程，單一交易）。
  - 確認 `trustforge_app` 對 `trustforge.learning_events` 僅有 `SELECT, INSERT`，無 DDL／UPDATE／DELETE／TEMP 權限。
  - 確認 `REVOKE trustforge_owner_role FROM postgres` 已執行（owner 會籍最小化），且 Cloud SQL Audit Log 對 `session_replication_role`／trigger 變更的告警已啟用。
- [ ] **API／Worker 後端與連線設定**：
  - `trustforge-worker-production`（Cloud Run Job）與 `trustforge-api-production`（Cloud Run Service）皆設定 `ANALYSIS_BACKEND=postgres`。
  - 兩者皆掛載 Cloud SQL 連線（`--set-cloudsql-instances`）與上述 `TRUSTFORGE_DATABASE_*` 環境變數／Secret。
- [ ] **下游 #1115 節奏對齊**：`trustforge-delayed-outcomes-production` 可共用同一張表，但在其自身前置（含 CEO/CPO 核准的生產 `MarketDataAuthorityPort`，見 `DELAYED-OUTCOMES-GCP-JOB.md`）完成前，維持 `TRUSTFORGE_DELAYED_OUTCOMES_ENABLED=0`。

## 5. 受控啟用與真實分析驗收（Eric 授權後執行）

以下指令中的 project／region／instance 請對齊 `docs/architecture/PRODUCTION-ARCHITECTURE-GCP.md`（`squid-com-hurricanesoft`／`asia-east1`）。

> **執行範圍說明**：`scripts/run_analysis_flow.py` one-shot 模式未帶 `--coin` 時預設對 **5 幣（BTC、ETH、SOL、BNB、XRP）**各跑一輪 `enqueue_matrix`；受控驗收建議加上 **`--coin BTC`** 限定單幣。現行生產 `llm_mode=off` 且 `connector_cache` 若尚未刷新，`CachedSource` 可能拋 `CacheMissError` 使任務進入 `analysis_dead_letters`，此時會寫入 `failure.status='partial'` 事件（不會被 #1115 當成可結案預測）；若要驗證 `complete` 預測，須確保快取有新鮮資料。

### 步驟 1：Flag OFF 基線確認（記錄基線時間）

確認 Worker Job 目前未開啟三軌學習（明確設為 `0`），並記錄基線時間 `$BASELINE_AT`：

```bash
PROJECT=squid-com-hurricanesoft
REGION=asia-east1
WORKER=trustforge-worker-production
BASELINE_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

gcloud run jobs update "${WORKER}" --project="${PROJECT}" --region="${REGION}" \
  --update-env-vars="ANALYSIS_BACKEND=postgres,TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED=0"
gcloud run jobs execute "${WORKER}" --project="${PROJECT}" --region="${REGION}" --wait
```

預期：`trustforge.learning_events` 中 `analysis-quality.v1` 筆數為 **0**。
⚠️ **注意**：步驟 1 會留下一批「已完成但無學習事件」的 `analysis_jobs`。因此後續「1:1 對應」驗收**僅適用於步驟 2 開啟 flag 之後（`available_time >= FLAG_ON_AT`）完成的 `analysis_jobs`**，不得把步驟 1 的基線任務誤判為缺漏。

### 步驟 2：記錄原始 Job 規格，開啟 flag 並執行受控單幣分析

先記錄 Worker Job 原始 `command`／`args`（建議正式規格統一為 `command=["python"]`、`args=["scripts/run_analysis_flow.py"]`，即腳本路徑只放 `args` 的 5 幣 one-shot），再以 `gcloud run jobs update` 帶上 `--command="python"`、`ANALYSIS_BACKEND=postgres`，記錄 `$FLAG_ON_AT`，並以 `--coin BTC` 執行一次受控分析（每幣會依 `enqueue_matrix` 產生多個 mode 的 job，每個完成的 job 各寫 1 筆事件）。

> ⚠️ **Cloud Run Job CLI 契約**：`gcloud run jobs execute` **不支援 `--command`**（會 exit 2），只能先 `describe` 記錄原始規格 → `gcloud run jobs update` 修改 `command`/`args` → `gcloud run jobs execute --wait` → 驗畢還原。若現有線上 Job 的 `command` 已含腳本路徑（`["python","scripts/run_analysis_flow.py"]`），則 `--args` 只能放旗標／參數（如 `["--coin","BTC"]`），**不可重複放腳本路徑**，否則會因 `unrecognized arguments` 而 exit 2：

```bash
gcloud run jobs describe "${WORKER}" --project="${PROJECT}" --region="${REGION}" \
  --format="json(spec.template.spec.template.spec.containers[0].command,spec.template.spec.template.spec.containers[0].args)"

FLAG_ON_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
gcloud run jobs update "${WORKER}" --project="${PROJECT}" --region="${REGION}" \
  --update-env-vars="ANALYSIS_BACKEND=postgres,TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED=1" \
  --command="python" \
  --args="scripts/run_analysis_flow.py,--coin,BTC"
gcloud run jobs execute "${WORKER}" --project="${PROJECT}" --region="${REGION}" --wait
```

### 步驟 3：驗證真實分析寫入 `analysis-quality.v1`（僅限 `$FLAG_ON_AT` 之後）

由授權操作人員／CDO 以唯讀帳號（`trustforge_readonly_role`）查詢 Cloud SQL：

```sql
-- 1) 步驟 2 開啟 flag 後寫入的 analysis-quality.v1 事件
SELECT identity, tenant_id, kind, entity_id, revision, logical_key, available_time,
       event_json->'payload'->>'event_type' AS event_type,
       event_json->'payload'->>'analysis_id' AS analysis_id,
       event_json->'payload'->'failure'->>'status' AS failure_status
FROM trustforge.learning_events
WHERE tenant_id = 'trustforge'
  AND kind = 'historical_non_evidentiary'
  AND event_json->'payload'->>'event_type' = 'analysis-quality.v1'
  AND available_time >= TIMESTAMPTZ '<FLAG_ON_AT>'
ORDER BY available_time ASC, identity ASC;

-- 2) 缺漏檢查：FLAG_ON_AT 後 completed 但無對應 analysis-quality.v1 的 job 數（閾值 = 0）
SELECT COUNT(*) AS missing_quality_events
FROM trustforge.analysis_jobs j
WHERE j.state = 'completed'
  AND to_timestamp(j.updated_at) >= TIMESTAMPTZ '<FLAG_ON_AT>'
  AND NOT EXISTS (
    SELECT 1 FROM trustforge.learning_events e
    WHERE e.tenant_id = 'trustforge'
      AND e.kind = 'historical_non_evidentiary'
      AND e.event_json->'payload'->>'analysis_id' = 'real-analysis-' || j.job_id
      AND e.event_json->'payload'->>'event_type' = 'analysis-quality.v1'
  );
```

**驗收標準**：
- 缺漏檢查 `missing_quality_events = 0`；每筆 `$FLAG_ON_AT` 後完成的 job 對應 **恰好一筆** `analysis-quality.v1`（`analysis_id = 'real-analysis-<job_id>'`，`revision = 1`；成功為 `failure_status='complete'`，進 dead-letter 為 `'partial'`）。
- `logical_key` 符合 `^sha256:[0-9a-f]{64}$`，`available_time` 與 `analysis_results.published_at` 一致。
- Cloud Logging 出現 `three_track_wiring emitted analysis-quality.v1 ... status=created`，且**無** `fail-soft` 錯誤。

**冪等複驗（⚠️ 不可重跑 Job 驗證冪等）**：
重跑 Worker Job 會產生**新的 `job_id` → 新的 `analysis_id` → 新的 `identity`**，本來就會新增列，**不能**用來驗證冪等！冪等證據與受控複驗方式如下：

1. **整合測試證據（本機離線已驗證）**：
   - `tests/test_pg_learning_event_store.py::TestBuildStoreSelection::test_completed_job_writes_to_pg_and_is_idempotent`（真實管線重送同一 `job_id` → 列數不變）。
   - `tests/test_pg_learning_event_store.py::TestPostgresLearningEventStore::test_append_created_then_idempotent`（含 JSONB 數值正規化）。
   - `tests/test_pg_learning_event_store.py::TestPostgresLearningEventStore::test_delayed_outcome_retry_with_new_labeled_at_converges_across_writers`（跨 writer `delayed_outcome` 重試收斂）。
2. **受控一次性 Job override（對同一 `<JOB_ID>` 重送 emission，Eric 授權下執行）**：
   ⚠️ `gcloud --args` 預設以逗號 `,` 切分參數；`python -c` 程式碼內含逗號（如 `print('REEMIT', ...)`），直接使用 `--args="-c,..."` 會被切成多段導致 `SyntaxError`。必須使用 gcloud 自訂分隔符語法 **`^~^`**（程式碼內不得含 `~`），使 `--args` 只切出 `["-c", "<code>"]` 兩個參數：
   ```bash
   JOB_ID="<步驟 3 查到的 job_id>"
   gcloud run jobs update "${WORKER}" --project="${PROJECT}" --region="${REGION}" \
     --command="python" \
     --args="^~^-c~import os; from trustforge.analysis_flow import AnalysisFlow; from trustforge import three_track_wiring as w; os.environ['TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED']='1'; f=AnalysisFlow(readonly=True); print('REEMIT', w.emit_for_completed_job(f, '${JOB_ID}')); f.stop()"
   gcloud run jobs execute "${WORKER}" --project="${PROJECT}" --region="${REGION}" --wait
   # 預期日誌出現 REEMIT le1/... 且列數不變；驗畢立即還原為正式 5 幣 one-shot Job 規格（移除 --coin BTC）：
   gcloud run jobs update "${WORKER}" --project="${PROJECT}" --region="${REGION}" \
     --command="python" --args="scripts/run_analysis_flow.py"
   ```

### 步驟 4：下游可讀性驗證（#1115）

以 `PostgresDelayedOutcomeStore.list_predictions(tenant_id="trustforge", as_of=<available_time + 2 days>, limit=50)` 查詢，確認 `failure_status='complete'` 的預測被正確選為 T+1 到期候選（且 T+7／T+14 尚未到期）；`partial` 事件不得入選。

## 6. 回退（Rollback）

1. **立即關閉總開關**：將 Worker／API 的 `TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED` 設為 `0`（或移除該變數）：
   ```bash
   gcloud run jobs update "${WORKER}" --project="${PROJECT}" --region="${REGION}" \
     --update-env-vars="TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED=0"
   ```
   **生效時機**：flag 在每次呼叫時讀取 `os.environ`，但**只有在長駐程序內動態修改 `os.environ` 才會即時生效**；在 Cloud Run 上更新 env 對 **Service 會建立新 revision，須待新實例就緒並切換流量後才生效**（切換前舊實例仍沿用舊 flag），對 **Job 則於下一次執行**生效。關閉後**零下游 import、零 DB 寫入**，分析輸出與未啟用時逐位元一致。
2. **已寫入資料處置**：`trustforge.learning_events` 為 append-only 審計表，**禁止**以 `UPDATE`／`DELETE`／`TRUNCATE` 回退（DB trigger 亦會拒絕）。若發現異常，保留現場供 CDO／CISO 稽核，必要時以新 revision 修正。
3. **緊急停止下游結案**：若異常影響結案，一併將 `trustforge-delayed-outcomes-production` 的 `TRUSTFORGE_DELAYED_OUTCOMES_ENABLED` 設為 `0` 並暫停其 Cloud Scheduler。

## 7. 正式啟用後的 T+1／T+7／T+14 觀察閘門

生產開啟 `TRUSTFORGE_THREE_TRACK_LEARNING_ENABLED=1` 不是終點。以下唯讀查詢（將 `<FLAG_ON_AT>` 代入實際開啟時間）與明確閾值須逐項達標，並回報 CEO／Eric：

### 7.1 上游預測落庫完整性（T+1 起每日檢查，閾值：缺漏 = 0、重複 = 0）

```sql
-- 缺漏數（應 = 0）與每個 analysis_id 重複列數（應 = 0）
SELECT
  (SELECT COUNT(*)
   FROM trustforge.analysis_jobs j
   WHERE j.state = 'completed'
     AND to_timestamp(j.updated_at) >= TIMESTAMPTZ '<FLAG_ON_AT>'
     AND NOT EXISTS (
       SELECT 1 FROM trustforge.learning_events e
       WHERE e.tenant_id = 'trustforge'
         AND e.kind = 'historical_non_evidentiary'
         AND e.event_json->'payload'->>'analysis_id' = 'real-analysis-' || j.job_id
         AND e.event_json->'payload'->>'event_type' = 'analysis-quality.v1'
     )) AS missing_predictions,
  (SELECT COUNT(*)
   FROM (
     SELECT event_json->'payload'->>'analysis_id' AS analysis_id
     FROM trustforge.learning_events
     WHERE tenant_id = 'trustforge'
       AND available_time >= TIMESTAMPTZ '<FLAG_ON_AT>'
       AND event_json->'payload'->>'event_type' = 'analysis-quality.v1'
     GROUP BY 1 HAVING COUNT(*) > 1
   ) dup) AS duplicate_predictions;
```

Cloud Logging 檢核（閾值：`fail-soft` = 0、容器本機 `learning_events/` 寫入 = 0）：
```bash
gcloud logging read 'resource.type="cloud_run_job" AND resource.labels.job_name="trustforge-worker-production" AND ("fail-soft" OR "42P01" OR "42501")' \
  --project="${PROJECT}" --freshness=24h --limit=20
```

### 7.2 T+1／T+7／T+14 到期結案覆蓋率與版本鏈（閾值：過截止寬限期仍未終態 = 0、邏輯鍵分叉 = 0）

```sql
-- 各 horizon 結案狀態分佈（僅統計 FLAG_ON_AT 後的預測）
WITH preds AS (
  SELECT identity, available_time
  FROM trustforge.learning_events
  WHERE tenant_id = 'trustforge'
    AND kind = 'historical_non_evidentiary'
    AND available_time >= TIMESTAMPTZ '<FLAG_ON_AT>'
    AND event_json->'payload'->>'event_type' = 'analysis-quality.v1'
    AND event_json->'payload'->'failure'->>'status' = 'complete'
), horizons(h) AS (SELECT unnest(ARRAY['T+1','T+7','T+14']))
SELECT h.h AS horizon,
       o.event_json->'payload'->>'maturity' AS maturity,
       COUNT(*) AS outcomes
FROM preds p
CROSS JOIN horizons h
LEFT JOIN LATERAL (
  SELECT o.event_json
  FROM trustforge.learning_events o
  WHERE o.tenant_id = 'trustforge'
    AND o.kind = 'delayed_outcome'
    AND o.event_json->'payload'->>'source_event_identity' = p.identity
    AND o.event_json->'payload'->>'horizon' = h.h
    AND o.event_json->'payload'->>'contract_version' = 'delayed-outcome.v1'
    AND o.event_json->'payload'->>'market_data_variant' = 'as_first_known'
  ORDER BY o.revision DESC LIMIT 1
) o ON TRUE
GROUP BY 1, 2 ORDER BY 1, 2;

-- 同一 (logical_key, revision) 對應多個 identity 的分叉數（DB 唯一鍵保證應 = 0）
SELECT COUNT(*) AS revision_forks
FROM (
  SELECT logical_key, revision
  FROM trustforge.learning_events
  WHERE tenant_id = 'trustforge' AND available_time >= TIMESTAMPTZ '<FLAG_ON_AT>'
  GROUP BY 1, 2 HAVING COUNT(DISTINCT identity) > 1
) forks;

-- 資料表與索引儲存增長（bytes；單筆事件上限 1 MiB）
SELECT pg_size_pretty(pg_total_relation_size('trustforge.learning_events')) AS total_size,
       pg_total_relation_size('trustforge.learning_events') AS total_bytes;
```

| 時間點 | 觀察重點 | 明確通過閾值 |
|---|---|---|
| **T+1（24 小時）** | 預測落庫 1:1、`fail-soft` 日誌、T+1 到期結案（須過 `matures_at = scheduled_close + publication_lag`，24/7 為收盤後 1h） | `missing_predictions = 0`、`duplicate_predictions = 0`；`fail-soft = 0`；已過 `matures_at + 72h` 晚到截止線的 T+1 預測 100% 有終態 `delayed_outcome`（`labeled` 或合法 `unavailable`） |
| **T+7（7 天）** | T+7 結案率、跨 writer 重試收斂、儲存增長 | T+1／T+7 過截止線預測終態覆蓋率 **100%**；`revision_forks = 0`；無 `immutable`／`logical revision conflict` 非預期錯誤；儲存增長與事件筆數 × 平均事件大小相符（無異常膨脹） |
| **T+14（14 天）** | T+14 結案率、校準資料集（`calibration_dataset.build_confidence_calibration_dataset`）可用性 | T+1／T+7／T+14 過截止線預測終態覆蓋率 **100%**；校準資料集可成功建置且樣本數與 `labeled` 結果一致；向 CEO／Eric 提交觀察報告後再決定後續自動化或擴大範圍 |
