-- #1565 rollback（破壞性，僅 DBA／owner 可執行）
-- ⚠️ 會永久刪除所有已保存的加密連接器密鑰與撤銷 tombstone（不含明文，無法還原密鑰）。
-- 執行前必須先將 Cloud Run env `TRUSTFORGE_CONNECTOR_SECRET_BACKEND` 切回 `ssm`（或停用），
-- 否則 runtime 會因缺表 fail-closed（resolve → unavailable；put/clear → 502）。
-- 由 DBA 經 cloud-sql-proxy 執行；單一交易。

BEGIN;

DO $t$ BEGIN
  IF NOT pg_has_role(current_user, 'trustforge_owner_role', 'MEMBER') THEN
    RAISE EXCEPTION 'ROLLBACK REFUSED: current_user=% is not a member of trustforge_owner_role', current_user;
  END IF;
END $t$;

REVOKE ALL ON trustforge.connector_secrets FROM trustforge_app_role;
REVOKE ALL ON trustforge.connector_secrets FROM trustforge_readonly_role;
DROP TABLE IF EXISTS trustforge.connector_secrets;

COMMIT;
