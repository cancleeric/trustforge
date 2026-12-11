-- rollback（⚠️ 破壞性；僅限 fresh apply 驗收失敗且尚未啟用 postgres 後端時，經 Eric＋CDO 核准執行）
-- 若已有任何 admin_config / admin_audit 資料（= 已用 TRUSTFORGE_ADMIN_CONFIG_BACKEND=postgres
-- 服務過請求），禁止 DROP；應保留現場並以前向修復處理。
BEGIN;
DO $t$ BEGIN
  IF EXISTS (SELECT 1 FROM trustforge.admin_config LIMIT 1) THEN
    RAISE EXCEPTION 'ROLLBACK REFUSED: trustforge.admin_config contains rows; use forward-fix';
  END IF;
  IF EXISTS (SELECT 1 FROM trustforge.admin_audit LIMIT 1) THEN
    RAISE EXCEPTION 'ROLLBACK REFUSED: trustforge.admin_audit contains rows; use forward-fix';
  END IF;
END $t$;
DROP TRIGGER IF EXISTS admin_audit_no_truncate ON trustforge.admin_audit;
DROP TRIGGER IF EXISTS admin_audit_no_delete ON trustforge.admin_audit;
DROP TRIGGER IF EXISTS admin_audit_no_update ON trustforge.admin_audit;
DROP TABLE IF EXISTS trustforge.admin_audit;
DROP TABLE IF EXISTS trustforge.admin_config;
DROP FUNCTION IF EXISTS trustforge.reject_admin_audit_mutation();
COMMIT;
