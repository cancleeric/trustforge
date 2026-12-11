# Multi-angle atomic batch migration and rollback（GCP Cloud Run + Cloud SQL 版）

> **適用範圍（2026-12-11，#1171）**：本文件為 **GCP 生產（完整產品 Hermes Dashboard）** 的
> atomic multi-angle batch cutover／rollback 作業程序。AWS 已於 2026-12-09 停用（#1488），
> 舊 EC2 `TRUSTFORGE_SHARED_ANALYSIS_DB_PATH` 共享本機碟檢查與 DynamoDB 步驟**已全部退役**，
> 原文僅保留於文末「附錄：舊 AWS 時代歷史參考（已退役）」供稽核與沙盒契約測試使用，
> **禁止在 GCP 生產執行附錄中的任何 AWS／EC2 指令**。

## 1. 現行架構與不可逾越的邊界

| 項目 | 現行 GCP 生產設定 |
|---|---|
| API | Cloud Run Service `trustforge-api-production`（私有，僅 web SA invoker；`python -m trustforge.web`） |
| Worker | Cloud Run **Job** `trustforge-worker-production`（one-shot，Job spec 覆寫 `command=["python","scripts/run_analysis_flow.py"]`，無 `--daemon`，timeout 600s） |
| 儲存 | Cloud SQL PostgreSQL `squid-postgres-prod` / 資料庫 `trustforge_db` / schema `trustforge` |
| 後端旗標 | `ANALYSIS_BACKEND=postgres`、`CACHE_BACKEND=postgres`、`COST_LEDGER_BACKEND=postgres`（皆須明確設定） |
| Runtime DB 身分 | `trustforge_app`（非 superuser、非 `trustforge_owner_role` 成員、不擁有 schema／table） |
| 密碼契約 | 只有密碼走 Secret Manager 掛載檔（`TRUSTFORGE_DATABASE_PASSWORD_FILE`），host/port 走非密碼 env（`pg_connect`） |

**硬性禁令**：

1. Cloud Run 沒有共享本機碟，容器檔案系統為 ephemeral。設定 `TRUSTFORGE_SHARED_ANALYSIS_DB_PATH`
   或任何 SQLite 路徑（`TRUSTFORGE_SQLITE_PATH`、`TRUSTFORGE_FORMAL_RUN_SQLITE_PATH`、
   `TRUSTFORGE_FORMAL_BUDGET_SQLITE_PATH`）一律視為錯誤組態，preflight 會直接拒絕。
2. **基礎設施就緒 ≠ 功能已啟用 ≠ 已授權 cutover**。Preflight 通過只代表 Cloud SQL schema／權限／連線就緒；
   `TRUSTFORGE_ATOMIC_BATCH_EXCLUSIVE=1` 會關閉所有 legacy live 預算 admission，必須取得明確授權才可開啟。
3. **已知未接項目（cutover 前置阻斷項）**：
   - `docs/db-steps/gcp-analysis-flow*/migration.sql` 目前只涵蓋 20 張 `analysis_*`／`formal_analysis_*`
     投影表與 `trust_feature_values`（`gcp-fullapp-storage` 涵蓋 `connector_cache`、`cost_ledger`）；
     **9 張 `atomic_*` 權威表（`atomic_budget`、`atomic_requests`、`atomic_batches`、`atomic_allocations`、
     `atomic_jobs`、`atomic_settlements`、`atomic_synthesis_claims`、`atomic_call_costs`、`atomic_job_outcomes`）
     尚未有 Cloud SQL migration**。在 CDO／DBA 補上受控 migration 前，preflight 會以 `missing_table` fail-closed。
   - `AnalysisFlow._atomic_store()` 目前仍只有 DynamoDB（production）與本機 SQLite（非 production）兩條路徑，
     **尚未接 PostgreSQL 權威 adapter**。在 PG 權威 adapter 落地並通過本 runbook 所有 gate 之前，
     **禁止在 GCP 生產開啟 `TRUSTFORGE_ATOMIC_BATCH_EXCLUSIVE=1`**。
   - GCP 目前 `llm_mode=off`（#863）、worker 未掛 Cloud Scheduler、`fetch_scheduler` 未部署；
     canary 預期走離線確定性管線（仍須寫入 `$0 cancelled_offline` 原子收據）。

## 2. 前置 Preflight — PostgreSQL 耐久性與權威就緒（Gap 1）

在受控部署環境（或掛載相同 Cloud SQL 連線與 secret 的臨時 Cloud Run Job）執行，**全部為唯讀 SQL**
（`BEGIN READ ONLY` + catalog `SELECT`，不建表、不改資料）：

```bash
python3 scripts/check_atomic_batch_pg_readiness.py --expect-no-exclusive
```

檢查項目：

1. **組態耐久性**：三個 backend env 明確為 `postgres`；拒絕任何 SQLite／本機路徑與已退役的 AWS 權威 env。
2. **連線與身分**：符合 `pg_connect` 契約；`current_database() = 'trustforge_db'`；
   runtime 為 `trustforge_app` 且非 superuser／非 owner／無 `CREATE` schema 權限。
3. **Schema 就緒**：32 張必要資料表、欄位（含 `gcp-analysis-flow-2` 補上的 `analysis_jobs.atomic_batch_id`、
   `atomic_mode`、`formal_*` 等 8 欄）、唯一約束／索引（如 `analysis_atomic_owners(batch_id, mode)`、
   `atomic_call_costs(accounting_token)`、`idx_formal_projection_state`）皆存在。
4. **Append-only trigger**：`analysis_lineage_no_update`／`analysis_lineage_no_delete` 與
   `trust_features_no_update`／`trust_features_no_delete` 皆為 enabled 且綁定正確的 `reject_*_mutation()`。
5. **DML 權限**：runtime 角色對各表具備最小必要 `SELECT/INSERT/UPDATE/DELETE`（`cost_ledger` 僅 `SELECT/INSERT`）。

輸出為單行 JSON：`infrastructure_ready=true` 且 `cutover_authorized=false` 時 exit code 為 `0`；
任何缺表、缺欄位、權限不足或組態錯誤皆 exit code `1` 並列出 `failures[].code`。
若本次變更已獲授權進入 exclusive 階段，可改用 `--expect-exclusive` 驗證旗標狀態。

## 3. Dry-run 雙讀對帳 Gate — Dual-observe / Canary 一致性（Gap 2）

在開放任何流量前，先對 Cloud SQL 執行**唯讀對帳**（預設 dry-run，絕不修改或刪除資料）：

```bash
# 全量基線（cutover 前應為 0 batches、reserved_total=0、無殘留）
python3 scripts/verify_atomic_batch_pg_consistency.py

# 針對單一 canary batch 複核
python3 scripts/verify_atomic_batch_pg_consistency.py --batch-id ma-<24-hex> --stale-seconds 600
```

對帳檢查項目（全部唯讀 `SELECT`，且 SQL 層即排除 `question`、`payload_json`、`owner_token`、`ledger_receipt` 等敏感內容）：

- **Admission 唯一性**：每個 `atomic_batches` 恰好對應 1 筆 `atomic_requests`，fingerprint 一致，無重複 admission。
- **五方向子任務**：每個 batch 恰好 5 筆 `atomic_jobs` 與 5 筆 `atomic_allocations`，涵蓋
  `risk`、`sentiment`、`fundamentals`、`news`、`catalyst`，且 `job_id = sha256(batch_id:mode)[:32]`、
  配置金額總和等於 `batch_cost_usd`。
- **呼叫收據與結算基數**：每個 job 的 `claim_extraction`、`evidence_narrative` 兩個 slot 若已 `consumed`
  必須有對應收據；terminal job 必須有 2 張收據 + 1 筆 `atomic_job_outcomes`；已結算 batch 必須恰好
  5 筆 outcomes + 1 筆 `atomic_settlements`，且 `actual + released = reserved`、`actual <= reserved`。
- **預算與懸空預留**：`atomic_budget.reserved_total` 必須等於當日未結算 batch 預留總和（無在途 batch 時必須為 `0`）；
  不得有過期 `pending_authority`／`collecting`／`claiming` 的 `pre_reserved` 殘留、已消費無收據的 uncertain slot、
  或已物化卻未清除的 `analysis_atomic_projection_queue` 殘留。
- **Projection 與權威一致**：`analysis_jobs`（`atomic_batch_id`）恰好 5 筆且 `snapshot_id`／`coin`／`mode`／`state`
  與權威一致；completed job 有 `analysis_results`；synthesis 完成後有 `multi_angle` 結果且 `analysis_atomic_owners` 已清除。

判定與 exit code：

- `0`（`status="ok"`）：一致，可進入下一階段。
- `1`（`status="inconsistent"`）：發現差異；JSON `findings[]` 僅列出去敏的 `batch_id`／`job_id`／`mode` 與差異代碼
  （如 `missing_job`、`duplicate_job`、`nonzero_reserved_total`、`dangling_pre_reserved`、`projection_state_divergence`）。
- `2`（`status="error"`）：組態、身分不符或缺表（如 `atomic_*` 尚未迁移），fail-closed。

## 4. 手動單次 Canary → 觀察 → 擴大流量

> 前置：第 2、3 節皆通過，且 PG 權威 adapter 與 `atomic_*` migration 已審查上線；LLM 路線若涉及真實花費，
> 需先完成 #863 決策與 harper（CISO）成本／安全審查。

1. **手動單次內部 canary（不開放公開 EXCLUSIVE 流量）**：
   - 以一次性 Cloud Run Job 執行（`gcloud run jobs execute trustforge-worker-production --region asia-east1`
     搭配受控單次 canary 入口，使用專屬內部 `caller_id` 與全新 `Idempotency-Key`，例如 `canary-1171-<date>-01`）。
   - 當日 `atomic_budget` 僅 bootstrap 恰好容納 **1 個 batch** 的額度（`5 × multi_angle_angle_max_cost_usd`），
     並釘住已審查的 `TRUSTFORGE_ATOMIC_BATCH_CONFIG_VERSION`。
   - 以相同 `caller_id` + `Idempotency-Key` 重送一次，確認回傳相同 `snapshot_id` 與 5 個 `job_id`（replay，不新增 batch）。
2. **觀察條件（建議至少 30 分鐘，且涵蓋一次 worker Job 完成與一次重啟恢復）**：
   - API／Job log 無 `multi_angle_authority_unavailable`、`atomic_terminal_recovery_failed`、
     `multi_angle_projection_recovery_failed`、`llm.accounting_uncertain`。
   - 對該 `--batch-id` 執行第 3 節對帳：恰好 1 batch、5 jobs、5 allocations、10 call receipts、
     5 outcomes、1 settlement、1 completed synthesis；`reserved_total=0`；無 projection 分歧。
   - `cost_ledger` 無重複 `run_id`，實際花費不超過保守預留（`llm_mode=off` 時每個 slot 為 `$0 cancelled_offline` 收據）。
   - 佇列無 `queued`/`running` 卡死、`analysis_dead_letters` 無新增、`formal_analysis_projection_queue` 無懸空預留。
3. **擴大流量**：仅在觀察期全綠、留存 JSON 對帳報告，並取得 CEO＋CPO（gray）＋CISO（harper，涉及金流/預算）書面授權後，
   才在 `trustforge-api-production` 與 `trustforge-worker-production` 同步設定 `TRUSTFORGE_ATOMIC_BATCH_EXCLUSIVE=1`
   並部署新 revision。擴大後每 15 分鐘重跑全量 dry-run 對帳，連續 4 次為綠才視為穩定。

## 5. Rollback（GCP 原生回退）

1. **立即停止新 atomic 提交**：將 `trustforge-api-production` 流量切回前一個未啟用 atomic 的 revision
   （`gcloud run services update-traffic trustforge-api-production --to-revisions <prior>=100`），
   或在獲授權的維護窗口將 `TRUSTFORGE_ATOMIC_BATCH_EXCLUSIVE` 設回 `0`／移除。
2. **讓已認領任務完成結算**：已 admitted 的 5 個子 job 由現行 #885 恢復路徑（`reconcile_runtime` →
   `_recover_atomic_projections`／`_recover_atomic_terminals` → `settle_batch`）跑完；
   重複執行第 3 節唯讀對帳直到 `reserved_total=0`。**禁止手動刪除 reservation、job 或偽造 `$0` 收據**；
   consumed-without-receipt 一律維持 `uncertain` 並升級人工成本審查。
3. **嚴禁雙寫分裂**：在舊有 legacy live 預算 admission 重新開放前，必須確認所有 atomic 提交已關閉且
   未結算預留已清零；絕不並行運行 legacy 與 atomic 兩套 live 預算扣減。
4. **回退目標僅限 GCP**：唯一回退入口為 GCP 前一個 Cloud Run revision 與原生 `run.app` origin；
   **舊 AWS EC2 不是回退目標**。任何需要釋放卡死預留或修復歷史資料的動作，皆須另立 issue 與 CDO／CISO 審查 runbook，
   本工具不提供也不執行任何自動清理寫入。

---

## 附錄：舊 AWS 時代歷史參考（已退役）

> ⚠️ 以下為 2026-12-09 AWS 停用前的原始 runbook 原文，**僅保留作為歷史稽核與既有測試契約參考**
> （例如 `tests/test_multi_angle_batch_sandbox.py` 驗證 DynamoDB transaction 底層權限字串）。
> 其中的 DynamoDB 權威表、EC2 activation、共享本機 SQLite 掛載與 IAM 動作在 GCP 生產均已不適用。

### Historical Preconditions (AWS — retired)

1. Provision a non-production table (`pk`/`sk` string keys) through reviewed
   infrastructure code. Bootstrap the authoritative daily budget item with
   `remaining_usd`, `reserved_total=0`, and a reviewed `config_version`.
2. Grant `dynamodb:TransactWriteItems` plus the transaction's underlying
   `dynamodb:PutItem` and `dynamodb:UpdateItem` actions, consistent
   `dynamodb:GetItem`, and `dynamodb:BatchGetItem` on that table to the
   application role. DynamoDB authorizes every item action inside a transaction;
   `TransactWriteItems` alone is insufficient. The proof runner also needs
   `sts:GetCallerIdentity`, `dynamodb:DescribeTable`,
   `DescribeContinuousBackups`, and `ListTagsOfResource`. Never use root
   credentials.
3. Populate and review the version-controlled
   `deploy/config/multi-angle-batch-sandbox.json`; it is committed disabled and
   must pin SHA-256 digests for one exact account, caller ARN, and table ARN,
   plus the region and budget config version. Never commit the raw identifiers.
   The table must be dedicated to the proof, tagged
   `Environment=sandbox`, encrypted, PITR-enabled, and bootstrapped with exactly
   one batch of remaining capacity. Run
   `scripts/run_multi_angle_batch_sandbox.py --confirm-sandbox` once and retain
   CloudTrail/readback evidence. The CloudTrail trail must be logging the exact
   table's DynamoDB write data events before the one-shot transaction runs;
   data events cannot be reconstructed retroactively. Re-running requires a
   separately reviewed sandbox data reset or a fresh dedicated table; the
   runner never resets counters or deletes records.
4. Complete #884 worker integration and #885 reconciliation gates.

### Historical One-shot sandbox allowlist activation (AWS — retired)

1. From the protected deployment environment, compute SHA-256 for the reviewed
   values of `TRUSTFORGE_SANDBOX_ACCOUNT_ID`,
   `TRUSTFORGE_SANDBOX_CALLER_ARN`, and `TRUSTFORGE_SANDBOX_TABLE_ARN`. Commit
   only those three digests, set `enabled=true`, and obtain security review.
   The caller must be the `trustforge-896-sandbox-runner` role and the table
   must be exactly `trustforge-issue896-sandbox-3` in the reviewed account and
   region.
2. Supply the three raw values only through the protected runtime environment.
   Run `scripts/run_multi_angle_batch_sandbox.py --confirm-sandbox`. The runner
   verifies each value against the commit-bound digest before contacting
   DynamoDB and then verifies STS identity, exact ARN, encryption, PITR, and
   sandbox tag.
3. Retain the receipt and CloudTrail evidence, immediately unset the three
   runtime variables, and submit a follow-up reviewed commit restoring
   `enabled=false` and blank digests. Never reuse the one-shot capacity without
   a separately authorized reset/fresh table procedure.

### Historical Migration (AWS / EC2 — retired)

Deploy the adapter dark, then dual-observe without dual-writing cost state.
Enable atomic admission for an internal canary, verify exactly one batch and
five jobs per admitted request, then expand traffic. SQLite remains local-only.

Production activation additionally requires:

- `TRUSTFORGE_ATOMIC_BATCH_EXCLUSIVE=1`; this disables every legacy live budget
  admission path so atomic and legacy counters cannot spend from split truth.
- `TRUSTFORGE_SHARED_ANALYSIS_DB_PATH` set to the exact durable shared
  projection database path used by every web/daemon instance.

The release gate must additionally verify on every instance that this path is
the same shared mount/device (not a repository checkout, `/tmp`, container
ephemeral layer, or instance-local disk), is writable by the runtime role, and
survives an instance replacement/restart. A matching pathname alone is not
durability proof; retain mount/device and restart evidence with the release.

Without either setting, public atomic submission fails closed with HTTP 503.

### Historical Rollback (AWS / EC2 — retired)

Disable new multi-angle submissions first. Allow already claimed jobs to finish
under #885 reconciliation; do not delete reservations or jobs manually. Roll
application traffic back to the prior release. The prior public submission path
must remain disabled until a transaction authority is available—backend
unavailability fails closed.

Before re-enabling the legacy release, unset
`TRUSTFORGE_ATOMIC_BATCH_EXCLUSIVE` only after all atomic submissions are
disabled and #885 has reconciled outstanding reservations. Never run legacy and
atomic live admission concurrently.

This spike does not mutate the existing cost ledger and supplies no cleanup
command. Any data migration or reservation release requires a separate reviewed
runbook and issue.
