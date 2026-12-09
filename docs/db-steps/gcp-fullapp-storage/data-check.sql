-- data-check（唯讀，斷言式）：新表零列、負向探針
DO $t$ BEGIN
  IF (SELECT count(*) FROM trustforge.connector_cache) <> 0 THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: connector_cache not empty after fresh apply'; END IF;
  IF (SELECT count(*) FROM trustforge.cost_ledger) <> 0 THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: cost_ledger not empty after fresh apply'; END IF;
  RAISE NOTICE 'DATA-CHECK OK: new tables empty (fresh)';
END $t$;
