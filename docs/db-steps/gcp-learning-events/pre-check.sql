-- learning_events migration pre-check（唯讀，斷言式；#1115）
-- 以 pg_namespace 判斷 schema 存在（避免 information_schema 依權限過濾誤判）。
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
    RAISE EXCEPTION 'PRECHECK FAILED: three-tier roles missing（需先跑 gcp-1475）';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_tables WHERE schemaname='trustforge' AND tablename='learning_events') THEN
    RAISE EXCEPTION 'PRECHECK FAILED: trustforge.learning_events already exists; reconcile before re-apply';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname='trustforge' AND p.proname='reject_learning_event_mutation') THEN
    RAISE EXCEPTION 'PRECHECK FAILED: reject_learning_event_mutation already exists';
  END IF;
  RAISE NOTICE 'PRECHECK OK: fresh apply for trustforge.learning_events';
END $t$;
