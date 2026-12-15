-- gcp-formal-run-authority pre-check (read-only)
-- Prerequisite: gcp-1475 created schema/roles.  Fresh apply only.
SELECT current_database(), current_user, now();

DO $t$
BEGIN
  IF current_database() <> 'trustforge_db' THEN
    RAISE EXCEPTION 'PRECHECK FAILED: db=% (expected trustforge_db)', current_database();
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'trustforge') THEN
    RAISE EXCEPTION 'PRECHECK FAILED: schema trustforge absent (run gcp-1475 first)';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'trustforge_owner_role')
     OR NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'trustforge_app_role')
     OR NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'trustforge_readonly_role') THEN
    RAISE EXCEPTION 'PRECHECK FAILED: trustforge three-tier roles are incomplete';
  END IF;
  IF to_regclass('trustforge.formal_run_idempotency') IS NOT NULL
     OR to_regclass('trustforge.formal_run_idempotency_tombstone') IS NOT NULL
     OR to_regclass('trustforge.formal_run_content_guard') IS NOT NULL
     OR to_regclass('trustforge.formal_budget_day') IS NOT NULL
     OR to_regclass('trustforge.formal_budget_reservation') IS NOT NULL
     OR to_regclass('trustforge.formal_rate_limit') IS NOT NULL THEN
    RAISE EXCEPTION 'PRECHECK FAILED: one or more formal authority tables already exist';
  END IF;
  IF EXISTS (
    SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'trustforge'
      AND c.relname IN (
        'formal_run_idempotency_id', 'formal_run_idempotency_pkey'
      )
  ) THEN
    RAISE EXCEPTION 'PRECHECK FAILED: unexpected pre-existing formal idempotency relation';
  END IF;
  RAISE NOTICE 'PRECHECK OK: fresh formal-run authority schema apply';
END
$t$;
