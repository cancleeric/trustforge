-- formal-run authority (PostgreSQL) — GCP production migration material
-- Issue #74.  Prerequisite: gcp-1475 (trustforge schema + three roles).
-- Apply as the approved CDO/privileged migration login, single transaction.
-- No runtime DDL is allowed; the app role receives DML only.
BEGIN;
GRANT trustforge_owner_role TO postgres;  -- temporary membership for owner assignment

-- A NOLOGIN group for the retention/GC job.  The CDO creates the separate
-- purge login and grants membership; the API app login must not be a member.
DO $role$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'trustforge_purge_role') THEN
    CREATE ROLE trustforge_purge_role NOLOGIN;
  END IF;
END
$role$;
GRANT USAGE ON SCHEMA trustforge TO trustforge_purge_role;

-- 1. Idempotency authority
CREATE TABLE trustforge.formal_run_idempotency (
  namespace TEXT NOT NULL,
  scope_locator TEXT NOT NULL,
  caller_key_id TEXT NOT NULL,
  caller_scope_hmac TEXT NOT NULL,
  key_key_id TEXT NOT NULL,
  key_hmac TEXT NOT NULL,
  key_epoch TEXT NOT NULL,
  fingerprint_key_id TEXT NOT NULL,
  request_fingerprint_hmac TEXT NOT NULL,
  fingerprint_version TEXT NOT NULL,
  state TEXT NOT NULL,
  owner_fencing_token BIGINT NOT NULL,
  -- Leases are DB-clock TIMESTAMPTZ; the store compares them with
  -- clock_timestamp(), not an application wall clock.  Other metadata keeps
  -- the v1 temporal representation used by the existing authority contract.
  lease_expires_at TIMESTAMPTZ,
  receipt_body TEXT,
  receipt_id TEXT,
  question_id TEXT,
  job_id TEXT,
  result_id TEXT,
  disposition TEXT,
  locale TEXT,
  operation_id TEXT,
  outbox_state TEXT,
  dispatch_state TEXT,
  provider_operation_id TEXT,
  cost_policy_version TEXT,
  cost_policy_digest TEXT,
  reservation_id TEXT,
  max_reserved_cost TEXT,
  settlement_state TEXT,
  reconciliation_state TEXT,
  terminal_error_code TEXT,
  terminal_http_status BIGINT,
  terminal_response_schema_version TEXT,
  terminal_safe_response_body TEXT,
  terminal_replay_headers TEXT,
  terminal_response_digest TEXT,
  created_at DOUBLE PRECISION NOT NULL,
  updated_at DOUBLE PRECISION NOT NULL,
  terminal_at DOUBLE PRECISION,
  expires_at DOUBLE PRECISION,
  PRIMARY KEY (namespace, caller_key_id, caller_scope_hmac, key_key_id, key_hmac)
);

CREATE TABLE trustforge.formal_run_idempotency_tombstone (
  namespace TEXT NOT NULL,
  scope_locator TEXT NOT NULL,
  caller_key_id TEXT NOT NULL,
  caller_scope_hmac TEXT NOT NULL,
  key_key_id TEXT NOT NULL,
  key_hmac TEXT NOT NULL,
  key_epoch TEXT NOT NULL,
  retain_until DOUBLE PRECISION,
  PRIMARY KEY (namespace, caller_key_id, caller_scope_hmac, key_key_id, key_hmac)
);

CREATE TABLE trustforge.formal_run_content_guard (
  namespace TEXT NOT NULL,
  scope_locator TEXT NOT NULL,
  content_key_id TEXT NOT NULL,
  content_digest TEXT NOT NULL,
  job_id TEXT NOT NULL,
  result_id TEXT NOT NULL,
  locale TEXT NOT NULL,
  expires_at DOUBLE PRECISION NOT NULL,
  PRIMARY KEY (namespace, scope_locator, content_key_id, content_digest)
);

CREATE UNIQUE INDEX uq_formal_operation_scope
  ON trustforge.formal_run_idempotency(namespace, scope_locator, operation_id)
  WHERE operation_id IS NOT NULL AND disposition IN ('created','fresh-created');
CREATE UNIQUE INDEX uq_formal_job_scope
  ON trustforge.formal_run_idempotency(namespace, scope_locator, job_id)
  WHERE job_id IS NOT NULL AND disposition IN ('created','fresh-created');
CREATE UNIQUE INDEX uq_formal_reservation_scope
  ON trustforge.formal_run_idempotency(namespace, scope_locator, reservation_id)
  WHERE reservation_id IS NOT NULL AND disposition IN ('created','fresh-created');
CREATE UNIQUE INDEX uq_formal_provider_operation_scope
  ON trustforge.formal_run_idempotency(namespace, scope_locator, provider_operation_id)
  WHERE provider_operation_id IS NOT NULL AND disposition IN ('created','fresh-created');

-- Support bounded retention/purge jobs without full-table scans.
CREATE INDEX idx_formal_run_state_expiry
  ON trustforge.formal_run_idempotency(state, expires_at);
CREATE INDEX idx_formal_run_tombstone_retain
  ON trustforge.formal_run_idempotency_tombstone(retain_until);
CREATE INDEX idx_formal_run_content_guard_expiry
  ON trustforge.formal_run_content_guard(expires_at);

-- 2. Formal budget authority
CREATE TABLE trustforge.formal_budget_day (
  day TEXT PRIMARY KEY,
  reserved_total TEXT NOT NULL,
  spent_total TEXT NOT NULL DEFAULT '0'
);

CREATE TABLE trustforge.formal_budget_reservation (
  reservation_id TEXT PRIMARY KEY,
  day TEXT NOT NULL,
  amount TEXT NOT NULL,
  state TEXT NOT NULL,
  actual_cost TEXT
);

-- 2b. Shared admission counter for the anonymous formal endpoint (Cloud SQL,
-- not process memory).  Key material is a hashed client source, never a raw IP.
CREATE TABLE trustforge.formal_rate_limit (
  bucket TEXT NOT NULL,
  key_hash TEXT NOT NULL,
  window_start BIGINT NOT NULL,
  request_count INTEGER NOT NULL,
  PRIMARY KEY (bucket, key_hash, window_start)
);
CREATE INDEX idx_formal_rate_limit_window
  ON trustforge.formal_rate_limit(window_start);

-- 3. Ownership and least-privilege grants
ALTER TABLE trustforge.formal_run_idempotency OWNER TO trustforge_owner_role;
ALTER TABLE trustforge.formal_run_idempotency_tombstone OWNER TO trustforge_owner_role;
ALTER TABLE trustforge.formal_run_content_guard OWNER TO trustforge_owner_role;
ALTER TABLE trustforge.formal_budget_day OWNER TO trustforge_owner_role;
ALTER TABLE trustforge.formal_budget_reservation OWNER TO trustforge_owner_role;
ALTER TABLE trustforge.formal_rate_limit OWNER TO trustforge_owner_role;

-- Idempotency retention cleanup needs DELETE; tombstone cleanup is part of the
-- same retention path.  Budget and content-guard tables are update-only DML.
GRANT SELECT, INSERT, UPDATE, DELETE ON trustforge.formal_run_idempotency TO trustforge_app_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON trustforge.formal_run_idempotency_tombstone TO trustforge_app_role;
GRANT SELECT, INSERT, UPDATE ON trustforge.formal_run_content_guard TO trustforge_app_role;
GRANT SELECT, INSERT, UPDATE ON trustforge.formal_budget_day TO trustforge_app_role;
GRANT SELECT, INSERT, UPDATE ON trustforge.formal_budget_reservation TO trustforge_app_role;
GRANT SELECT, INSERT, UPDATE ON trustforge.formal_rate_limit TO trustforge_app_role;

-- Retention/GC role: cannot read budget rows, cannot INSERT/UPDATE the
-- idempotency authority, and has no DDL or owner membership.
GRANT SELECT, DELETE ON trustforge.formal_run_idempotency TO trustforge_purge_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON trustforge.formal_run_idempotency_tombstone TO trustforge_purge_role;
GRANT SELECT, DELETE ON trustforge.formal_run_content_guard TO trustforge_purge_role;
GRANT SELECT, DELETE ON trustforge.formal_rate_limit TO trustforge_purge_role;

GRANT SELECT ON trustforge.formal_run_idempotency TO trustforge_readonly_role;
GRANT SELECT ON trustforge.formal_run_idempotency_tombstone TO trustforge_readonly_role;
GRANT SELECT ON trustforge.formal_run_content_guard TO trustforge_readonly_role;
GRANT SELECT ON trustforge.formal_budget_day TO trustforge_readonly_role;
GRANT SELECT ON trustforge.formal_budget_reservation TO trustforge_readonly_role;
GRANT SELECT ON trustforge.formal_rate_limit TO trustforge_readonly_role;

REVOKE trustforge_owner_role FROM postgres;  -- end temporary migration membership
COMMIT;
