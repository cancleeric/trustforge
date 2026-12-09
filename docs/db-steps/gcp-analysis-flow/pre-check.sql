-- analysis_flow schema migration pre-check（唯讀）
SELECT current_database(), current_user, now();
DO $t$ BEGIN
  IF current_database() <> 'trustforge_db' THEN
    RAISE EXCEPTION 'PRECHECK FAILED: db=% (expected trustforge_db)', current_database(); END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname='trustforge') THEN
    RAISE EXCEPTION 'PRECHECK FAILED: schema trustforge absent（需先跑 gcp-1475）'; END IF;
  IF EXISTS (SELECT 1 FROM pg_tables WHERE schemaname='trustforge' AND tablename='analysis_snapshots') THEN
    RAISE EXCEPTION 'PRECHECK FAILED: analysis tables already exist; reconcile before re-apply'; END IF;
  RAISE NOTICE 'PRECHECK OK: fresh apply of analysis_flow schema';
END $t$;
