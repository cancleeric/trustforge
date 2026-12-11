-- #1565 data-check（唯讀＋收尾）：新表零列、CHECK 約束就緒、收回執行身分臨時會籍
DO $t$ BEGIN
  IF (SELECT count(*) FROM trustforge.connector_secrets) <> 0 THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: connector_secrets not empty after fresh apply';
  END IF;
  IF (SELECT count(*) FROM pg_constraint c
      JOIN pg_class r ON r.oid = c.conrelid
      JOIN pg_namespace n ON n.oid = r.relnamespace
      WHERE n.nspname = 'trustforge' AND r.relname = 'connector_secrets'
        AND c.contype = 'c') <> 6 THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: expected 6 CHECK constraints on connector_secrets';
  END IF;
  RAISE NOTICE 'DATA-CHECK OK: connector_secrets empty with 6 CHECK constraints';
END $t$;

-- 收回執行身分（postgres）在 migration 期間的臨時 owner_role 會籍
REVOKE trustforge_owner_role FROM postgres;
DO $t$ BEGIN
  IF pg_has_role('postgres', 'trustforge_owner_role', 'MEMBER') THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: postgres still member of trustforge_owner_role';
  END IF;
  RAISE NOTICE 'DATA-CHECK OK: executor temp membership revoked';
END $t$;
