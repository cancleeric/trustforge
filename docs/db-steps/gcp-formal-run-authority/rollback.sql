-- gcp-formal-run-authority rollback — ONLY for a fresh apply that failed before
-- any durable formal receipt exists.  If any formal authority row exists, the
-- safe rollback is to revert application code/env and PRESERVE these tables.
BEGIN;
GRANT trustforge_owner_role TO postgres;

DO $t$
DECLARE
  n bigint;
BEGIN
  SELECT (
    SELECT count(*) FROM trustforge.formal_run_idempotency
  ) + (
    SELECT count(*) FROM trustforge.formal_run_idempotency_tombstone
  ) + (
    SELECT count(*) FROM trustforge.formal_run_content_guard
  ) + (
    SELECT count(*) FROM trustforge.formal_budget_day
  ) + (
    SELECT count(*) FROM trustforge.formal_budget_reservation
  ) + (
    SELECT count(*) FROM trustforge.formal_rate_limit
  ) INTO n;
  IF n <> 0 THEN
    RAISE EXCEPTION 'ROLLBACK REFUSED: formal authority tables contain %, receipts may be live; preserve tables and use app rollback', n;
  END IF;
END
$t$;

DROP TABLE IF EXISTS trustforge.formal_rate_limit;
DROP TABLE IF EXISTS trustforge.formal_budget_reservation;
DROP TABLE IF EXISTS trustforge.formal_budget_day;
DROP TABLE IF EXISTS trustforge.formal_run_content_guard;
DROP TABLE IF EXISTS trustforge.formal_run_idempotency_tombstone;
DROP TABLE IF EXISTS trustforge.formal_run_idempotency;

REVOKE trustforge_owner_role FROM postgres;
COMMIT;
