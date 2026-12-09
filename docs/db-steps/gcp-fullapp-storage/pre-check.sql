-- 完整產品儲存 migration pre-check（唯讀，斷言式）
SELECT current_database(), current_user, now();
DO $t$ BEGIN
  IF current_database() <> 'trustforge_db' THEN
    RAISE EXCEPTION 'PRECHECK FAILED: db=% (expected trustforge_db)', current_database();
  END IF;
  IF NOT EXISTS (SELECT 1 FROM information_schema.schemata WHERE schema_name='trustforge') THEN
    RAISE EXCEPTION 'PRECHECK FAILED: schema trustforge absent（需先跑 gcp-1475）';
  END IF;
  IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='trustforge' AND table_name IN ('connector_cache','cost_ledger')) THEN
    RAISE EXCEPTION 'PRECHECK FAILED: target tables already exist; reconcile before re-apply';
  END IF;
  RAISE NOTICE 'PRECHECK OK: fresh apply on trustforge schema';
END $t$;
