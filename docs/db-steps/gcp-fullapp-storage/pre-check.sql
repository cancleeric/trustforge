-- 完整產品儲存 migration pre-check（唯讀，斷言式）
-- 注意：以 pg_namespace 判斷 schema 存在（information_schema.schemata 會依
-- 權限過濾，執行身分 postgres 非 owner_role 成員時看不到 trustforge schema）。
SELECT current_database(), current_user, now();
DO $t$ BEGIN
  IF current_database() <> 'trustforge_db' THEN
    RAISE EXCEPTION 'PRECHECK FAILED: db=% (expected trustforge_db)', current_database();
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'trustforge') THEN
    RAISE EXCEPTION 'PRECHECK FAILED: schema trustforge absent（需先跑 gcp-1475）';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_tables WHERE schemaname='trustforge' AND tablename IN ('connector_cache','cost_ledger')) THEN
    RAISE EXCEPTION 'PRECHECK FAILED: target tables already exist; reconcile before re-apply';
  END IF;
  RAISE NOTICE 'PRECHECK OK: fresh apply on trustforge schema';
END $t$;
