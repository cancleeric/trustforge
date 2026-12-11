# admin_config / admin_audit migration 材料（gcp-admin-config，#1577）

> ⛔ **僅材料，未執行**。DB schema／migration 由 CDO 依六步異動流程受控執行；生產執行前需 Eric 授權。

- **前置**：`gcp-1475`（`trustforge` schema + `trustforge_owner_role`／`trustforge_app_role`／`trustforge_readonly_role` 三層角色）。
- **動機**：管理控制台（`/api/admin/*`）設定與審計儲存原綁 AWS DynamoDB（`admin_config.py::AdminConfigStore`），GCP 生產無此前端 → `/api/admin/audit` 502、`PUT /api/admin/config` 不可用。
- **內容**：`trustforge.admin_config`（單列：id PK 固定 `__admin_config__`、`version` int CAS、`payload` jsonb 整包設定）＋`trustforge.admin_audit`（`sk` PK＝`{ISO ts}#{uuid8}` 字典序時間序、append-only）＋`idx_admin_audit_ts`＋`UPDATE`／`DELETE`／`TRUNCATE` 拒絕 trigger＋三層授權。
- **對應程式**：`src/trustforge/admin_config.py::PgAdminConfigStore`（DML-only；runtime 不建表，缺表／缺權限時 raise `AdminConfigWriteError`/`AdminConfigReadError`）。後端選擇走 env `TRUSTFORGE_ADMIN_CONFIG_BACKEND`（預設 `dynamodb` 向後相容；`postgres` 需明確 opt-in）。
- **關鍵約束**：
  - `admin_config` 單列 CHECK（`id = '__admin_config__'`）：設定檔全域唯一一筆，清除欄位走 payload 更新而非刪列。
  - `version` int NOT NULL + CAS（`expected_version=0` → `INSERT ON CONFLICT DO NOTHING`；`>0` → `UPDATE ... WHERE id AND version`），與 DynamoDB 樂觀鎖語意一致。
  - `admin_audit` append-only：任何人（含 owner）不可 `UPDATE`／`DELETE`／`TRUNCATE`；審計修正只能向前新增。
  - app：`admin_config` 需 `SELECT, INSERT, UPDATE`（CAS），明確不授 `DELETE`／`TRUNCATE`；`admin_audit` 僅 `SELECT, INSERT`；readonly 兩表皆僅 `SELECT`。

## 受控執行順序（DBA 經 cloud-sql-proxy）

1. `pre-check.sql`（唯讀斷言：全新套用、三層角色就緒）
2. `migration.sql`（單一交易；臨時 `GRANT trustforge_owner_role TO postgres`）
3. `import-verify.sql`（唯讀斷言：表形狀、單列／sk 約束、索引、append-only trigger、三層權限）
4. `data-check.sql`（零列檢查＋`REVOKE trustforge_owner_role FROM postgres`）
5. `rollback.sql`（**僅** fresh apply 驗收失敗且表內零列時，經 Eric＋CDO 核准使用）

## 啟用（migration 完成、驗收通過後，另行授權執行）

```bash
# 需 Eric 當次生產授權（與 #1565 connector secret 啟用同級）
gcloud run services update trustforge-api-production \
  --project=squid-com-hurricanesoft --region=asia-east1 \
  --update-env-vars=TRUSTFORGE_ADMIN_CONFIG_BACKEND=postgres
```

啟用後驗收（對應 issue #1577 驗收條款）：

- `curl -H "X-Admin-Token: <token>" https://trustforge.hurricanesoft.com.tw/api/admin/audit` → 200 且含 records
- `PUT /api/admin/config`（CAS）→ 200。**409 `version_conflict` 的觸發方式**：攜帶「過期的 expected_version」且「變更值」才會 409；完全相同的重送會命中 same-value noop → 200（不產生新版本/審計），這是正常行為不是 CAS 失效
- 該次 PUT 出現在 audit 列表、token 欄位遮罩
- `scripts/hermes_production_audit.py` 簽名 bundle 出現 `admin-config-backend-mismatch` warning（有聲降級屬預期——admin-config 證據來源已遷 PG，DynamoDB 快照不再背書）
- 回滾語意（GCP 誠實版）：前向修復為主。GCP 生產本就無 DynamoDB（本 issue 的起點），所以「回 dynamodb」＝回到 #1577 修復前的故障態，**不是**可用回滾。env 還原指令（回到預設 dynamodb 行為）：`gcloud run services update trustforge-api-production --project=squid-com-hurricanesoft --region=asia-east1 --remove-env-vars=TRUSTFORGE_ADMIN_CONFIG_BACKEND`。注意：啟用後 PG 的 admin_config 為 fresh start（全新空列＝全部回落 env/DEFAULT），cutover 前的管理設定（如有）不會自動帶過來，啟用後需逐項重新確認/重設；DynamoDB 側舊 item 僅供對帳，不再被服務讀取。
