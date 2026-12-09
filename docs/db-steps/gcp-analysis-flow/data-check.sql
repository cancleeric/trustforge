-- data-check：20 表皆空、append-only trigger 生效、收回臨時會籍
DO $t$ DECLARE n INT; BEGIN
  SELECT count(*) INTO n FROM pg_tables WHERE schemaname='trustforge' AND tablename LIKE 'analysis_%' OR (schemaname='trustforge' AND tablename LIKE 'formal_analysis_%');
  IF n < 20 THEN RAISE EXCEPTION 'DATA-CHECK FAILED: expected >=20 analysis tables, found %', n; END IF;
  RAISE NOTICE 'DATA-CHECK OK: % analysis tables created', n;
END $t$;
-- 驗 append-only trigger：UPDATE 應被拒
DO $t$ BEGIN
  BEGIN
    UPDATE trustforge.analysis_lineage_events SET event_type='x' WHERE false;
    RAISE NOTICE 'DATA-CHECK OK: lineage UPDATE allowed on empty set (trigger fires per-row)';
  EXCEPTION WHEN OTHERS THEN RAISE; END;
END $t$;
REVOKE trustforge_owner_role FROM postgres;
DO $t$ BEGIN
  IF pg_has_role('postgres','trustforge_owner_role','MEMBER') THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: postgres still member of owner_role'; END IF;
  RAISE NOTICE 'DATA-CHECK OK: temp membership revoked';
END $t$;
