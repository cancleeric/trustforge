-- #1565 import-verify（唯讀，斷言式）：表形狀、owner、三層權限與無 DDL／無密文外洩
DO $t$ BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM information_schema.tables
    WHERE table_schema = 'trustforge' AND table_name = 'connector_secrets'
  ) THEN
    RAISE EXCEPTION 'VERIFY FAILED: trustforge.connector_secrets missing';
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_tables
    WHERE schemaname = 'trustforge' AND tablename = 'connector_secrets'
      AND tableowner = 'trustforge_owner_role'
  ) THEN
    RAISE EXCEPTION 'VERIFY FAILED: connector_secrets owner is not trustforge_owner_role';
  END IF;
  -- app：僅 SELECT / INSERT / UPDATE
  IF NOT (has_table_privilege('trustforge_app', 'trustforge.connector_secrets', 'SELECT')
      AND has_table_privilege('trustforge_app', 'trustforge.connector_secrets', 'INSERT')
      AND has_table_privilege('trustforge_app', 'trustforge.connector_secrets', 'UPDATE')) THEN
    RAISE EXCEPTION 'VERIFY FAILED: app lacks required DML on connector_secrets';
  END IF;
  IF has_table_privilege('trustforge_app', 'trustforge.connector_secrets', 'DELETE')
     OR has_table_privilege('trustforge_app', 'trustforge.connector_secrets', 'TRUNCATE')
     OR has_table_privilege('trustforge_app', 'trustforge.connector_secrets', 'REFERENCES')
     OR has_table_privilege('trustforge_app', 'trustforge.connector_secrets', 'TRIGGER') THEN
    RAISE EXCEPTION 'VERIFY FAILED: app has forbidden privileges on connector_secrets';
  END IF;
  -- app 不得有 DDL／擁有權（表擁有者已於上方斷言為 trustforge_owner_role）
  IF has_schema_privilege('trustforge_app', 'trustforge', 'CREATE')
     OR pg_has_role('trustforge_app', 'trustforge_owner_role', 'MEMBER') THEN
    RAISE EXCEPTION 'VERIFY FAILED: app has DDL/owner privilege';
  END IF;
  -- readonly：不得讀取整表或密文/nonce 欄位，亦不得寫入
  IF has_table_privilege('trustforge_readonly', 'trustforge.connector_secrets', 'SELECT')
     OR has_any_column_privilege('trustforge_readonly', 'trustforge.connector_secrets', 'SELECT')
     OR has_table_privilege('trustforge_readonly', 'trustforge.connector_secrets', 'INSERT')
     OR has_table_privilege('trustforge_readonly', 'trustforge.connector_secrets', 'UPDATE')
     OR has_table_privilege('trustforge_readonly', 'trustforge.connector_secrets', 'DELETE') THEN
    RAISE EXCEPTION 'VERIFY FAILED: readonly has privileges on connector_secrets';
  END IF;
  RAISE NOTICE 'IMPORT-VERIFY OK: connector_secrets shape + three-tier least privilege';
END $t$;
