# #1565 GCP 連接器密鑰儲存 migration（gcp-connector-credentials）

前置：`gcp-1475`（`trustforge` schema + 三層角色 `trustforge_owner_role` / `trustforge_app_role` / `trustforge_readonly_role`）已套用。
內容：建立 `trustforge.connector_secrets`，供 `PostgresConnectorSecretStore`（`src/trustforge/connector_secret_store.py`）保存 Whale Alert（`whale-alert`）、CoinMarketCap（`cmc`）、Etherscan（`etherscan`）的 AES-256-GCM 加密密鑰與共享撤銷 epoch。
對應程式：`whale_alert_secret.py`、`cmc_secret.py`、`etherscan_secret.py`（設定 `TRUSTFORGE_CONNECTOR_SECRET_BACKEND=postgres` 啟用；預設 `ssm` 不變）。

## 執行順序（DBA 經 cloud-sql-proxy，以 `postgres` 執行）

1. `pre-check.sql` — 唯讀斷言 DB / schema / 三層角色存在，且目標表尚未建立。
2. `migration.sql` — 單一交易建表、收攏 owner、三層最小授權（臨時 `GRANT trustforge_owner_role TO postgres`）。
3. `import-verify.sql` — 唯讀斷言表形狀、owner、app 僅 `SELECT/INSERT/UPDATE`、無 DDL/`DELETE`、readonly 無任何讀寫權限。
4. `data-check.sql` — 確認新表零列與 6 個 CHECK 約束，並 `REVOKE trustforge_owner_role FROM postgres` 收回臨時會籍。
5. `rollback.sql` — **破壞性回滾**：僅 `trustforge_owner_role` 成員可執行，以 `DROP TABLE IF EXISTS` 刪除整表（冪等，表不存在時亦可重跑；密文與 tombstone 無法還原）。執行前須先將 Cloud Run 切回 `ssm` 或停用 PG 後端。

## 表與共享撤銷契約

| 欄位 | 型別 | 說明 |
|---|---|---|
| `provider` | `TEXT` PK | `whale-alert` / `cmc` / `etherscan`（小寫英數與連字號） |
| `secret_version` | `BIGINT` | 單調遞增版本（每次 tombstone 與 activate 各 +1） |
| `ciphertext` | `BYTEA` NULL | AES-256-GCM 密文（含 16B tag）；tombstone 時必為 `NULL` |
| `nonce` | `BYTEA` NULL | 12 bytes 隨機 nonce；tombstone 時必為 `NULL` |
| `epoch` | `TEXT` | `v1:revoked:<32hex>` 或 `v1:active:<secret_version>:<32hex>` |
| `updated_at` | `TIMESTAMPTZ` | DB `now()` |

- **寫入（`put_api_key`）**：需要有效 KEK。先提交 `v1:revoked` tombstone（同時清空密文/nonce）→ 以 `(provider, next_version)` 作為 AES-GCM AAD 加密 → CAS `UPDATE ... WHERE provider AND secret_version AND epoch=tombstone` 發布 `v1:active:<next_version>`。
- **撤銷（`clear_api_key`）**：**不需要 KEK**（僅需 DB DML 權限）。單一 UPSERT 提交 `v1:revoked` tombstone 並清空密文/nonce，不物理刪列；即使 KEK 遺失／損毀仍能緊急撤銷，讓 KEK 正常的 Worker 立即停用舊金鑰。若明確開啟 `TRUSTFORGE_CONNECTOR_SECRET_ALLOW_ENV_FALLBACK=1` 且本地 env/file 仍有有效 key，回傳狀態會如實顯示 `environment`／`file`。
- **讀取（API / Worker 獨立程序）**：每次（含 15s 內暖快取）以**單句 SELECT** 取出 `(secret_version, ciphertext, nonce, epoch)`，單一 MVCC row 在任何隔離層級下皆一致；Python 先解析 `epoch`，`revoked` 或無列時**絕不解密／不採信密文**；`active` 須版本相符才解密，冷讀後再複核 `epoch` 未變且 `_cache_generation` 未推進才回傳／快取。
- **Runtime 不建表**：程式只有 DML；缺表（`42P01`）或權限不足（`42501`）一律 fail-closed。

## 三層權限摘要

| 角色 | 權限 |
|---|---|
| `trustforge_owner_role` | 表擁有者（DDL / migration / rollback 專用） |
| `trustforge_app_role`（runtime `trustforge_app`） | 僅 `SELECT, INSERT, UPDATE`；**無** `DELETE` / `TRUNCATE` / DDL / schema `CREATE` |
| `trustforge_readonly_role` | **無任何權限**（密鑰材料不開放分析唯讀查詢） |
| `PUBLIC` | `REVOKE ALL` |

## 正式啟用受控步驟（需 Eric 生產授權）

1. DBA 依序執行 `pre-check.sql` → `migration.sql` → `import-verify.sql` → `data-check.sql`。
2. 產生 32 bytes KEK（`openssl rand -base64 32` 或 `openssl rand -hex 32`），存入 GCP Secret Manager（如 `trustforge-credential-kek`），掛載至 `trustforge-api-production` 與 ingestion/worker 執行環境。
   - Cloud Run secret volume 預設為 root 擁有 `0444`（容器內唯讀）；程式允許 root 或自身 uid 擁有、具讀取位元且**群組/其他人不可寫**（`mode & 0o022 == 0`）的一般檔案，拒絕 symlink 與可被竄改的權限。
3. 設定 env：
   - **API 後端服務 `trustforge-api-production`**（`python -m trustforge.web`）：
     - `TRUSTFORGE_CONNECTOR_SECRET_BACKEND=postgres`
     - `TRUSTFORGE_CREDENTIAL_KEK_FILE=<掛載路徑>`
     - 沿用既有 `TRUSTFORGE_DATABASE_HOST` / `TRUSTFORGE_DATABASE_PASSWORD_FILE`（`trustforge_app`）
     - `TRUSTFORGE_TRUST_PROXY=1`（啟用 Admin 憑證端點的 HTTPS gate）
     - `TRUSTFORGE_CLOUD_RUN_MANAGED_INGRESS=1`：**僅 API 後端服務需要，前端服務不需要**。Cloud Run 無 nginx sidecar，`web.main()` 預設在 `TRUST_PROXY=1` 時強制綁 `127.0.0.1` 會導致 Cloud Run 健康檢查失敗；此旗標為**預設關閉**的顯式 opt-in，且須偵測到 Cloud Run 自動注入的 `K_SERVICE` 才允許綁定 `0.0.0.0:$PORT`（在本機／非 Cloud Run 環境設定無效，仍強制 `127.0.0.1`）。
     - 預設 PG 模式**不**回落 env/file；若遷移期需短暫相容，須明確設 `TRUSTFORGE_CONNECTOR_SECRET_ALLOW_ENV_FALLBACK=1`。
   - **前端服務 `trustforge-web-production`**（`gcp-full-server.mjs`）：
     - 不需設定上述 API 後端旗標；proxy 已轉發 `x-admin-token`，並對 `x-forwarded-proto` 採 **fail-closed** 正規化：取最後一個非空值且所有值皆為 `https` 才轉發 `https`，缺省、空值、多值混雜或非法值一律轉發 `http`（後端回 426，不 fail-open）。
   - **Ingestion / Worker 環境**：設定 `TRUSTFORGE_CONNECTOR_SECRET_BACKEND=postgres`、`TRUSTFORGE_CREDENTIAL_KEK_FILE` 與 DB 連線 env。
4. 經 Admin UI（`/api/admin/whale-alert`、`/api/admin/cmc`）重新輸入密鑰並執行 `test` 驗證；Etherscan 無 Admin 端點，需由受控後端作業呼叫 `etherscan_secret.put_api_key()` 寫入。
