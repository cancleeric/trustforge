-- rollback（⚠️ 破壞性；僅限 fresh apply 驗收失敗且尚未寫入任何生產事件時，經 Eric＋CDO 核准執行）
-- 若已有任何 learning_events / delayed_outcome 資料，禁止 DROP；應保留 audit 現場並以前向修復處理。
BEGIN;
DO $t$ BEGIN
  IF EXISTS (SELECT 1 FROM trustforge.learning_events LIMIT 1) THEN
    RAISE EXCEPTION 'ROLLBACK REFUSED: trustforge.learning_events contains rows; use forward-fix';
  END IF;
END $t$;
DROP TRIGGER IF EXISTS learning_events_no_truncate ON trustforge.learning_events;
DROP TRIGGER IF EXISTS learning_events_no_delete ON trustforge.learning_events;
DROP TRIGGER IF EXISTS learning_events_no_update ON trustforge.learning_events;
DROP TABLE IF EXISTS trustforge.learning_events;
DROP FUNCTION IF EXISTS trustforge.reject_learning_event_mutation();
COMMIT;
