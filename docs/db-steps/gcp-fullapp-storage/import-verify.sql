-- import-verify（唯讀，斷言式）：兩表形狀 + 三層權限
DO $t$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='trustforge' AND table_name='connector_cache') THEN
    RAISE EXCEPTION 'VERIFY FAILED: connector_cache missing'; END IF;
  IF NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='trustforge' AND table_name='cost_ledger') THEN
    RAISE EXCEPTION 'VERIFY FAILED: cost_ledger missing'; END IF;
  -- app 權限：cache SELECT/INSERT/UPDATE；ledger SELECT/INSERT
  IF NOT (has_table_privilege('trustforge_app','trustforge.connector_cache','SELECT')
      AND has_table_privilege('trustforge_app','trustforge.connector_cache','INSERT')
      AND has_table_privilege('trustforge_app','trustforge.connector_cache','UPDATE')) THEN
    RAISE EXCEPTION 'VERIFY FAILED: app cache privileges'; END IF;
  IF NOT (has_table_privilege('trustforge_app','trustforge.cost_ledger','SELECT')
      AND has_table_privilege('trustforge_app','trustforge.cost_ledger','INSERT')) THEN
    RAISE EXCEPTION 'VERIFY FAILED: app ledger privileges'; END IF;
  -- app 不得有 DDL（schema CREATE）
  IF has_schema_privilege('trustforge_app','trustforge','CREATE') THEN
    RAISE EXCEPTION 'VERIFY FAILED: app has CREATE on schema'; END IF;
  -- readonly 可讀不可寫
  IF has_table_privilege('trustforge_readonly','trustforge.connector_cache','INSERT')
      OR has_table_privilege('trustforge_readonly','trustforge.cost_ledger','INSERT') THEN
    RAISE EXCEPTION 'VERIFY FAILED: readonly has write'; END IF;
  RAISE NOTICE 'IMPORT-VERIFY OK: tables + three-tier privileges';
END $t$;
