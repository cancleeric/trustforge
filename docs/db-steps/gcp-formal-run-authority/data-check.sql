-- gcp-formal-run-authority data-check
-- Verifies schema shape, index names, ownership, DML-only grants and that the
-- temporary migration membership is revoked.  This is not a substitute for
-- API/worker E2E or the CISO/CPO production re-review.
DO $t$
DECLARE
  missing text;
BEGIN
  SELECT string_agg(name, ', ') INTO missing
  FROM unnest(ARRAY[
    'formal_run_idempotency',
    'formal_run_idempotency_tombstone',
    'formal_run_content_guard',
    'formal_budget_day',
    'formal_budget_reservation',
    'formal_rate_limit'
  ]) AS name
  WHERE to_regclass('trustforge.' || name) IS NULL;
  IF missing IS NOT NULL THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: missing formal authority tables: %', missing;
  END IF;

  IF (
    SELECT data_type FROM information_schema.columns
    WHERE table_schema = 'trustforge'
      AND table_name = 'formal_run_idempotency'
      AND column_name = 'lease_expires_at'
  ) IS DISTINCT FROM 'timestamp with time zone' THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: lease_expires_at must be timestamptz';
  END IF;

  SELECT string_agg(indexname, ', ') INTO missing
  FROM unnest(ARRAY[
    'uq_formal_operation_scope',
    'uq_formal_job_scope',
    'uq_formal_reservation_scope',
    'uq_formal_provider_operation_scope',
    'idx_formal_run_state_expiry',
    'idx_formal_run_tombstone_retain',
    'idx_formal_run_content_guard_expiry',
    'idx_formal_rate_limit_window'
  ]) AS indexname
  WHERE NOT EXISTS (
    SELECT 1 FROM pg_indexes
    WHERE schemaname = 'trustforge' AND pg_indexes.indexname = indexname
  );
  IF missing IS NOT NULL THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: missing formal authority indexes: %', missing;
  END IF;

  IF EXISTS (
    SELECT 1 FROM pg_tables
    WHERE schemaname = 'trustforge'
      AND tablename IN (
        'formal_run_idempotency',
        'formal_run_idempotency_tombstone',
        'formal_run_content_guard',
        'formal_budget_day',
        'formal_budget_reservation',
        'formal_rate_limit'
      )
      AND tableowner <> 'trustforge_owner_role'
  ) THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: formal authority tables are not owned by trustforge_owner_role';
  END IF;

  IF NOT has_table_privilege('trustforge_app_role', 'trustforge.formal_run_idempotency', 'SELECT')
     OR NOT has_table_privilege('trustforge_app_role', 'trustforge.formal_run_idempotency', 'INSERT')
     OR NOT has_table_privilege('trustforge_app_role', 'trustforge.formal_run_idempotency', 'UPDATE')
     OR NOT has_table_privilege('trustforge_app_role', 'trustforge.formal_run_idempotency', 'DELETE')
     OR NOT has_table_privilege('trustforge_app_role', 'trustforge.formal_run_idempotency_tombstone', 'DELETE')
     OR has_table_privilege('trustforge_app_role', 'trustforge.formal_run_content_guard', 'DELETE')
     OR has_table_privilege('trustforge_app_role', 'trustforge.formal_budget_day', 'DELETE')
     OR has_table_privilege('trustforge_app_role', 'trustforge.formal_budget_reservation', 'DELETE')
     OR NOT has_table_privilege('trustforge_app_role', 'trustforge.formal_rate_limit', 'SELECT')
     OR NOT has_table_privilege('trustforge_app_role', 'trustforge.formal_rate_limit', 'INSERT')
     OR NOT has_table_privilege('trustforge_app_role', 'trustforge.formal_rate_limit', 'UPDATE')
     OR has_table_privilege('trustforge_app_role', 'trustforge.formal_rate_limit', 'DELETE')
     OR NOT has_table_privilege('trustforge_readonly_role', 'trustforge.formal_rate_limit', 'SELECT')
     OR NOT has_table_privilege('trustforge_readonly_role', 'trustforge.formal_run_idempotency', 'SELECT') THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: formal authority least-privilege grant matrix is wrong';
  END IF;

  IF pg_has_role('postgres', 'trustforge_owner_role', 'MEMBER') THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: postgres still member of trustforge_owner_role';
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM pg_roles WHERE rolname = 'trustforge_purge_role'
  ) THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: trustforge_purge_role is missing';
  END IF;

  IF EXISTS (
    SELECT 1 FROM pg_roles
    WHERE rolname = 'trustforge_purge_role' AND rolcanlogin
  ) THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: trustforge_purge_role must be NOLOGIN';
  END IF;

  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'trustforge_app') THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: expected app login trustforge_app is missing';
  END IF;

  IF pg_has_role('trustforge_app', 'trustforge_purge_role', 'MEMBER')
     OR pg_has_role('trustforge_app', 'trustforge_owner_role', 'MEMBER')
     OR pg_has_role('trustforge_app_role', 'trustforge_owner_role', 'MEMBER')
     OR pg_has_role('trustforge_readonly_role', 'trustforge_owner_role', 'MEMBER')
     OR has_schema_privilege('trustforge_app_role', 'trustforge', 'CREATE')
     OR has_schema_privilege('trustforge_readonly_role', 'trustforge', 'CREATE')
     OR has_schema_privilege('trustforge_app', 'trustforge', 'CREATE')
     OR has_schema_privilege('trustforge_purge_role', 'trustforge', 'CREATE') THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: app/readonly/purge role has owner/DDL/purge privilege';
  END IF;

  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'trustforge_purge')
     AND (NOT pg_has_role('trustforge_purge', 'trustforge_purge_role', 'MEMBER')
          OR has_schema_privilege('trustforge_purge', 'trustforge', 'CREATE')) THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: separate purge login is missing role membership or has DDL';
  END IF;

  IF NOT has_table_privilege('trustforge_purge_role', 'trustforge.formal_run_idempotency', 'SELECT')
     OR NOT has_table_privilege('trustforge_purge_role', 'trustforge.formal_run_idempotency', 'DELETE')
     OR NOT has_table_privilege('trustforge_purge_role', 'trustforge.formal_run_idempotency_tombstone', 'SELECT')
     OR NOT has_table_privilege('trustforge_purge_role', 'trustforge.formal_run_idempotency_tombstone', 'INSERT')
     OR NOT has_table_privilege('trustforge_purge_role', 'trustforge.formal_run_idempotency_tombstone', 'UPDATE')
     OR NOT has_table_privilege('trustforge_purge_role', 'trustforge.formal_run_idempotency_tombstone', 'DELETE')
     OR NOT has_table_privilege('trustforge_purge_role', 'trustforge.formal_run_content_guard', 'DELETE')
     OR NOT has_table_privilege('trustforge_purge_role', 'trustforge.formal_rate_limit', 'DELETE')
     OR has_table_privilege('trustforge_purge_role', 'trustforge.formal_budget_day', 'DELETE')
     OR has_table_privilege('trustforge_purge_role', 'trustforge.formal_budget_reservation', 'DELETE')
     OR pg_has_role('trustforge_purge_role', 'trustforge_owner_role', 'MEMBER')
     OR pg_has_role('trustforge_app_role', 'trustforge_purge_role', 'MEMBER') THEN
    RAISE EXCEPTION 'DATA-CHECK FAILED: formal authority purge-role least-privilege matrix is wrong';
  END IF;

  RAISE NOTICE 'DATA-CHECK OK: formal authority schema shape, indexes, ownership, grants, app login boundary, NOLOGIN purge role and revoked temporary membership';
END
$t$;
