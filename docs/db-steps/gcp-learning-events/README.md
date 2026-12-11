# learning_events migration 材料（gcp-learning-events，#1115）

> ⛔ **僅材料，未執行**。DB schema／migration 由 CDO 依六步異動流程受控執行；生產執行前需 Eric 授權。

- **前置**：`gcp-1475`（`trustforge` schema + `trustforge_owner_role`／`trustforge_app_role`／`trustforge_readonly_role` 三層角色）。
- **內容**：`trustforge.learning_events`（canonical three-track learning events 的 Cloud SQL append-only 儲存）＋兩個部分索引＋`UPDATE`／`DELETE`／`TRUNCATE` 拒絕 trigger＋三層授權。
- **對應程式**：`src/trustforge/delayed_outcome_runner.py::PostgresDelayedOutcomeStore`（DML-only；缺表或權限不足時 fail-closed 回報 `store_unconfigured`）。
- **關鍵約束**：
  - `PRIMARY KEY (identity)`：相同 canonical identity 冪等；執行時戳不同但語意等價的 `delayed_outcome` 由程式收斂為 `idempotent`。
  - `UNIQUE (logical_key, revision)`：防止並發 Job 對同一 `(tenant_id, analysis_id, horizon, contract_version, market_data_variant)` 分叉 `outcome_version`。
  - `ck_learning_events_envelope_binding`：欄位與 `event_json` envelope 的 `identity`／`tenant_id`／`kind`／`entity_id`／`revision` 必須一致。
  - `idx_learning_events_predictions (tenant_id, available_time ASC, entity_id) WHERE kind = 'historical_non_evidentiary'`：支撐 `list_predictions` 候選掃描。
  - `idx_learning_events_outcome_source (tenant_id, (event_json->'payload'->>'source_event_identity'), (event_json->'payload'->>'market_data_variant'), (event_json->'payload'->>'contract_version'), (event_json->'payload'->>'horizon'), revision DESC) WHERE kind = 'delayed_outcome'`：支撐 EDF 未終態 anti-join 走 B-tree 索引（避免 JSON 全表掃描）。
  - app 僅 `SELECT, INSERT`；readonly 僅 `SELECT`；任何人（含 owner）皆不可 `UPDATE`／`DELETE`／`TRUNCATE`。

## 受控執行順序（DBA 經 cloud-sql-proxy）

1. `pre-check.sql`（唯讀斷言：全新套用）
2. `migration.sql`（單一交易；臨時 `GRANT trustforge_owner_role TO postgres`）
3. `import-verify.sql`（唯讀斷言：表形狀、唯一鍵、索引、trigger、三層權限）
4. `data-check.sql`（零列檢查＋`REVOKE trustforge_owner_role FROM postgres`）
5. `rollback.sql`（**僅** fresh apply 驗收失敗且表內零列時，經 Eric＋CDO 核准使用）

後續（另案）：將 `three_track_wiring.py` 的 `analysis-quality.v1` emission 從本機 `FileLearningEventStore` 接至本表，並由 CEO/Eric 核准生產 `MarketDataAuthorityPort` 後，方可啟用 `TRUSTFORGE_DELAYED_OUTCOMES_ENABLED=1`。
