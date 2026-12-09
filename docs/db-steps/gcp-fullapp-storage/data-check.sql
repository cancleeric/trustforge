-- data-check（唯讀＋收尾）：新表零列、負向探針、收回執行身分臨時會籍
DO $t$ BEGIN
  IF (SELECT count(*) FROM trustforge.connector_cache) <> 0 THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: connector_cache not empty after fresh apply'; END IF;
  IF (SELECT count(*) FROM trustforge.cost_ledger) <> 0 THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: cost_ledger not empty after fresh apply'; END IF;
  RAISE NOTICE 'DATA-CHECK OK: new tables empty (fresh)';
END $t$;

-- 收回執行身分（postgres）在 migration 期間的臨時 owner_role 會籍
REVOKE trustforge_owner_role FROM postgres;
DO $t$ BEGIN
  IF pg_has_role('postgres', 'trustforge_owner_role', 'MEMBER') THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: postgres still member of trustforge_owner_role'; END IF;
  RAISE NOTICE 'DATA-CHECK OK: executor temp membership revoked';
END $t$;
