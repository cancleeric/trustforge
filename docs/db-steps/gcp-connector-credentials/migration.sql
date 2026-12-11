-- #1565 連接器密鑰儲存 migration：trustforge.connector_secrets
-- 前置：gcp-1475 已建 trustforge schema + 三層角色（owner/app/readonly）。
-- 單一交易、additive-only；以 DBA（postgres）經 cloud-sql-proxy 執行。
-- Runtime（trustforge_app_role）僅獲必要 DML，絕無 DDL 或 DELETE（保留撤銷 tombstone）。

BEGIN;

-- ══ 0/3：執行身分（postgres，Cloud SQL 非真正 superuser）臨時加入 owner_role
--         以便在 trustforge schema 建表並 ALTER OWNER；data-check 收尾收回。
GRANT trustforge_owner_role TO postgres;

-- ══ 1/3：connector_secrets（每個 provider 一列，AES-256-GCM envelope + 共享撤銷 epoch）
--   epoch = v1:revoked:<32 hex>            → ciphertext / nonce 必為 NULL（tombstone）
--   epoch = v1:active:<secret_version>:<32 hex>
--                                          → ciphertext（含 16B GCM tag）與 12B nonce 必非 NULL，
--                                            且 epoch 內版本必等於 secret_version（單調遞增）
CREATE TABLE trustforge.connector_secrets (
    provider      TEXT        NOT NULL,
    secret_version BIGINT     NOT NULL,
    ciphertext    BYTEA,
    nonce         BYTEA,
    epoch         TEXT        NOT NULL,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT pk_connector_secrets PRIMARY KEY (provider),
    CONSTRAINT connector_secrets_provider_check
        CHECK (provider ~ '^[a-z0-9][a-z0-9-]{0,63}$'),
    CONSTRAINT connector_secrets_version_check
        CHECK (secret_version >= 1),
    CONSTRAINT connector_secrets_ciphertext_check
        CHECK (ciphertext IS NULL OR octet_length(ciphertext) BETWEEN 17 AND 4096),
    CONSTRAINT connector_secrets_nonce_check
        CHECK (nonce IS NULL OR octet_length(nonce) = 12),
    CONSTRAINT connector_secrets_epoch_check
        CHECK (
            epoch ~ '^v1:revoked:[0-9a-f]{32}$'
            OR epoch ~ '^v1:active:[1-9][0-9]*:[0-9a-f]{32}$'
        ),
    CONSTRAINT connector_secrets_state_check
        CHECK (
            (epoch ~ '^v1:revoked:[0-9a-f]{32}$'
             AND ciphertext IS NULL AND nonce IS NULL)
            OR
            (epoch ~ ('^v1:active:' || secret_version::text || ':[0-9a-f]{32}$')
             AND ciphertext IS NOT NULL AND nonce IS NOT NULL)
        )
);

-- ══ 2/3：擁有權收攏到 owner_role
ALTER TABLE trustforge.connector_secrets OWNER TO trustforge_owner_role;

-- ══ 3/3：三層授權（最小權限）
-- PUBLIC 預設無表權限，顯式撤銷作縱深防禦。
REVOKE ALL ON trustforge.connector_secrets FROM PUBLIC;
-- app：UPSERT tombstone（INSERT/UPDATE）＋ 讀取 epoch/密文（SELECT）。
--      刻意不授 DELETE/TRUNCATE：撤銷必須留下 tombstone，不得物理刪列抹除撤銷狀態。
GRANT SELECT, INSERT, UPDATE ON trustforge.connector_secrets TO trustforge_app_role;
-- readonly：密鑰材料（含密文）不屬分析資料，不授予任何 SELECT 或寫入權限。
REVOKE ALL ON trustforge.connector_secrets FROM trustforge_readonly_role;

COMMIT;
