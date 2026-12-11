-- data-check（唯讀＋收尾）：fresh apply 零列、trigger 函式就緒、收回執行身分臨時會籍（#1115）
DO $t$ BEGIN
  IF (SELECT count(*) FROM trustforge.learning_events) <> 0 THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: learning_events not empty after fresh apply';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                 WHERE n.nspname='trustforge' AND p.proname='reject_learning_event_mutation') THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: reject_learning_event_mutation missing';
  END IF;
  RAISE NOTICE 'DATA-CHECK OK: learning_events empty and append-only guard installed (fresh)';
END $t$;

-- 收回執行身分（postgres）在 migration 期間的臨時 owner_role 會籍
REVOKE trustforge_owner_role FROM postgres;
DO $t$ BEGIN
  IF pg_has_role('postgres', 'trustforge_owner_role', 'MEMBER') THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: postgres still member of trustforge_owner_role';
  END IF;
  RAISE NOTICE 'DATA-CHECK OK: executor temp membership revoked';
END $t$;
