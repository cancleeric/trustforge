-- #1565 連接器密鑰儲存 migration pre-check（唯讀，斷言式）
-- 以 pg_namespace 判斷 schema 存在（避免 information_schema 依權限過濾造成誤判）。
SELECT current_database(), current_user, now();
DO $t$ BEGIN
  IF current_database() <> 'trustforge_db' THEN
    RAISE EXCEPTION 'PRECHECK FAILED: db=% (expected trustforge_db)', current_database();
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'trustforge') THEN
    RAISE EXCEPTION 'PRECHECK FAILED: schema trustforge absent（需先跑 gcp-1475）';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'trustforge_owner_role')
     OR NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'trustforge_app_role')
     OR NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'trustforge_readonly_role') THEN
    RAISE EXCEPTION 'PRECHECK FAILED: three-tier roles absent（需先跑 gcp-1475）';
  END IF;
  IF NOT has_schema_privilege('trustforge_app_role', 'trustforge', 'USAGE') THEN
    RAISE EXCEPTION 'PRECHECK FAILED: trustforge_app_role lacks USAGE on schema trustforge';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_tables WHERE schemaname = 'trustforge' AND tablename = 'connector_secrets') THEN
    RAISE EXCEPTION 'PRECHECK FAILED: trustforge.connector_secrets already exists; reconcile before re-apply';
  END IF;
  RAISE NOTICE 'PRECHECK OK: fresh apply for trustforge.connector_secrets';
END $t$;
