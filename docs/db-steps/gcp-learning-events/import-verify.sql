-- import-verify（唯讀，斷言式）：表形狀、唯一鍵、索引、append-only trigger 與三層權限（#1115）
DO $t$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM information_schema.tables
                 WHERE table_schema='trustforge' AND table_name='learning_events') THEN
    RAISE EXCEPTION 'VERIFY FAILED: trustforge.learning_events missing';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint c JOIN pg_class r ON r.oid = c.conrelid
                 JOIN pg_namespace n ON n.oid = r.relnamespace
                 WHERE n.nspname='trustforge' AND r.relname='learning_events'
                   AND c.conname='uq_learning_events_logical_revision' AND c.contype='u') THEN
    RAISE EXCEPTION 'VERIFY FAILED: UNIQUE (logical_key, revision) missing';
  END IF;
  IF (SELECT count(*) FROM pg_indexes WHERE schemaname='trustforge' AND tablename='learning_events'
      AND indexname IN ('idx_learning_events_predictions','idx_learning_events_outcome_lookup',
                        'idx_learning_events_outcome_source')) <> 3 THEN
    RAISE EXCEPTION 'VERIFY FAILED: required indexes missing';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                 JOIN pg_roles r ON r.oid = p.proowner
                 WHERE n.nspname='trustforge' AND p.proname='reject_learning_event_mutation'
                   AND r.rolname='trustforge_owner_role') THEN
    RAISE EXCEPTION 'VERIFY FAILED: trigger function owner must be trustforge_owner_role';
  END IF;
  IF (SELECT count(*) FROM pg_trigger t JOIN pg_class r ON r.oid = t.tgrelid
      JOIN pg_namespace n ON n.oid = r.relnamespace
      WHERE n.nspname='trustforge' AND r.relname='learning_events' AND NOT t.tgisinternal
        AND t.tgname IN ('learning_events_no_update','learning_events_no_delete','learning_events_no_truncate')) <> 3 THEN
    RAISE EXCEPTION 'VERIFY FAILED: append-only triggers missing';
  END IF;
  -- app 僅 SELECT/INSERT，不得 UPDATE/DELETE/TRUNCATE 或 DDL
  IF NOT (has_table_privilege('trustforge_app','trustforge.learning_events','SELECT')
      AND has_table_privilege('trustforge_app','trustforge.learning_events','INSERT')) THEN
    RAISE EXCEPTION 'VERIFY FAILED: app requires SELECT, INSERT';
  END IF;
  IF has_table_privilege('trustforge_app','trustforge.learning_events','UPDATE')
      OR has_table_privilege('trustforge_app','trustforge.learning_events','DELETE')
      OR has_table_privilege('trustforge_app','trustforge.learning_events','TRUNCATE')
      OR has_table_privilege('trustforge_app','trustforge.learning_events','REFERENCES')
      OR has_table_privilege('trustforge_app','trustforge.learning_events','TRIGGER') THEN
    RAISE EXCEPTION 'VERIFY FAILED: app has forbidden write/DDL privilege';
  END IF;
  IF has_schema_privilege('trustforge_app','trustforge','CREATE') THEN
    RAISE EXCEPTION 'VERIFY FAILED: app has CREATE on schema';
  END IF;
  -- readonly 可讀不可寫
  IF NOT has_table_privilege('trustforge_readonly','trustforge.learning_events','SELECT')
      OR has_table_privilege('trustforge_readonly','trustforge.learning_events','INSERT')
      OR has_table_privilege('trustforge_readonly','trustforge.learning_events','UPDATE')
      OR has_table_privilege('trustforge_readonly','trustforge.learning_events','DELETE') THEN
    RAISE EXCEPTION 'VERIFY FAILED: readonly privileges incorrect';
  END IF;
  RAISE NOTICE 'IMPORT-VERIFY OK: learning_events shape + append-only triggers + three-tier privileges';
END $t$;
