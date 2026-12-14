-- import-verify（唯讀，斷言式）：表形狀、單列/PK/sk 約束、索引、audit append-only
-- trigger 與三層權限（#1577）
DO $t$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM information_schema.tables
                 WHERE table_schema='trustforge' AND table_name='admin_config') THEN
    RAISE EXCEPTION 'VERIFY FAILED: trustforge.admin_config missing';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM information_schema.tables
                 WHERE table_schema='trustforge' AND table_name='admin_audit') THEN
    RAISE EXCEPTION 'VERIFY FAILED: trustforge.admin_audit missing';
  END IF;
  -- admin_config 單列約束（id = '__admin_config__' CHECK）
  -- PG15+ conbin 僅 superuser 可讀（Cloud SQL postgres=cloudsqlsuperuser 無 superuser 位元，
  -- conbin 回空導致 LIKE 判 NULL 誤判），改用 pg_get_constraintdef（表 owner 可 deparse）。
  IF NOT EXISTS (SELECT 1 FROM pg_constraint c JOIN pg_class r ON r.oid = c.conrelid
                 JOIN pg_namespace n ON n.oid = r.relnamespace
                 WHERE n.nspname='trustforge' AND r.relname='admin_config'
                   AND c.contype='c' AND pg_get_constraintdef(c.oid) LIKE '%__admin_config__%') THEN
    RAISE EXCEPTION 'VERIFY FAILED: admin_config single-row check missing';
  END IF;
  -- admin_audit sk 格式約束（{ts}#{8hex}）
  IF NOT EXISTS (SELECT 1 FROM pg_constraint c JOIN pg_class r ON r.oid = c.conrelid
                 JOIN pg_namespace n ON n.oid = r.relnamespace
                 WHERE n.nspname='trustforge' AND r.relname='admin_audit'
                   AND c.contype='c' AND pg_get_constraintdef(c.oid) LIKE '%#[0-9a-f]{8}%') THEN
    RAISE EXCEPTION 'VERIFY FAILED: admin_audit sk format check missing';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_indexes WHERE schemaname='trustforge'
                 AND tablename='admin_audit' AND indexname='idx_admin_audit_ts') THEN
    RAISE EXCEPTION 'VERIFY FAILED: idx_admin_audit_ts missing';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                 JOIN pg_roles r ON r.oid = p.proowner
                 WHERE n.nspname='trustforge' AND p.proname='reject_admin_audit_mutation'
                   AND r.rolname='trustforge_owner_role') THEN
    RAISE EXCEPTION 'VERIFY FAILED: trigger function owner must be trustforge_owner_role';
  END IF;
  IF (SELECT count(*) FROM pg_trigger t JOIN pg_class r ON r.oid = t.tgrelid
      JOIN pg_namespace n ON n.oid = r.relnamespace
      WHERE n.nspname='trustforge' AND r.relname='admin_audit' AND NOT t.tgisinternal
        AND t.tgname IN ('admin_audit_no_update','admin_audit_no_delete','admin_audit_no_truncate')) <> 3 THEN
    RAISE EXCEPTION 'VERIFY FAILED: append-only triggers missing on admin_audit';
  END IF;
  -- app：admin_config 需 SELECT/INSERT/UPDATE、不得 DELETE/TRUNCATE/REFERENCES/TRIGGER；
  -- admin_audit 需 SELECT/INSERT、不得 UPDATE/DELETE
  IF NOT (has_table_privilege('trustforge_app','trustforge.admin_config','SELECT')
      AND has_table_privilege('trustforge_app','trustforge.admin_config','INSERT')
      AND has_table_privilege('trustforge_app','trustforge.admin_config','UPDATE')) THEN
    RAISE EXCEPTION 'VERIFY FAILED: app requires SELECT, INSERT, UPDATE on admin_config';
  END IF;
  IF has_table_privilege('trustforge_app','trustforge.admin_config','DELETE')
      OR has_table_privilege('trustforge_app','trustforge.admin_config','TRUNCATE')
      OR has_table_privilege('trustforge_app','trustforge.admin_config','REFERENCES')
      OR has_table_privilege('trustforge_app','trustforge.admin_config','TRIGGER') THEN
    RAISE EXCEPTION 'VERIFY FAILED: app has forbidden privilege on admin_config';
  END IF;
  IF NOT (has_table_privilege('trustforge_app','trustforge.admin_audit','SELECT')
      AND has_table_privilege('trustforge_app','trustforge.admin_audit','INSERT')) THEN
    RAISE EXCEPTION 'VERIFY FAILED: app requires SELECT, INSERT on admin_audit';
  END IF;
  IF has_table_privilege('trustforge_app','trustforge.admin_audit','UPDATE')
      OR has_table_privilege('trustforge_app','trustforge.admin_audit','DELETE')
      OR has_table_privilege('trustforge_app','trustforge.admin_audit','TRUNCATE') THEN
    RAISE EXCEPTION 'VERIFY FAILED: app has forbidden write on admin_audit';
  END IF;
  IF has_schema_privilege('trustforge_app','trustforge','CREATE') THEN
    RAISE EXCEPTION 'VERIFY FAILED: app has CREATE on schema';
  END IF;
  -- readonly 兩表皆可讀、皆不可寫
  IF NOT has_table_privilege('trustforge_readonly','trustforge.admin_config','SELECT')
      OR has_table_privilege('trustforge_readonly','trustforge.admin_config','INSERT')
      OR has_table_privilege('trustforge_readonly','trustforge.admin_config','UPDATE')
      OR has_table_privilege('trustforge_readonly','trustforge.admin_config','DELETE') THEN
    RAISE EXCEPTION 'VERIFY FAILED: readonly privileges incorrect on admin_config';
  END IF;
  IF NOT has_table_privilege('trustforge_readonly','trustforge.admin_audit','SELECT')
      OR has_table_privilege('trustforge_readonly','trustforge.admin_audit','INSERT')
      OR has_table_privilege('trustforge_readonly','trustforge.admin_audit','UPDATE')
      OR has_table_privilege('trustforge_readonly','trustforge.admin_audit','DELETE') THEN
    RAISE EXCEPTION 'VERIFY FAILED: readonly privileges incorrect on admin_audit';
  END IF;
  RAISE NOTICE 'IMPORT-VERIFY OK: admin_config + admin_audit shape + append-only + three-tier privileges';
END $t$;
