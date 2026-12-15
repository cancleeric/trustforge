# DDL / GRANT audit alert for the formal-run authority

> Production gate material; **not enabled or executed**. Enabling pgAudit or
> changing Cloud SQL flags is a CDO/authorized production change and requires
> Eric's exact release authorization. The migration itself is DDL, so the audit
> path must be enabled **before** the migration and its evidence retained with
> the migration receipt.

## Preconditions

1. CDO enables Cloud SQL PostgreSQL pgAudit on `squid-postgres-prod` (the
   official setup uses `cloudsql.enable_pgaudit=on` and a `pgaudit.log` scope
   that includes `ddl` and `role`; see the Cloud SQL pgAudit documentation).
   The gateway/instance may require a restart depending on the existing flags.
2. CDO confirms that pgAudit entries are visible in Cloud Audit Logs with
   `protoPayload.methodName="cloudsql.instances.query"` and
   `auditClass` values `DDL` / `ROLE`.
3. The reviewer records the exact before/after instance flags, restart/impact
   window, and log filter as part of the production authorization.
4. A Cloud Logging log-based metric counts DDL/ROLE audit entries whose
   statement references the `trustforge` schema; an alert policy notifies the
   on-call/security channel for any count > 0 during the migration window and
   the first observation period. The exact filter must be validated against
   the live `PgAuditEntry` JSON after enabling; do not assume field names
   without observing a real entry.

Example filter shape (validate fields against the first real audit entry):

```text
resource.type="cloudsql_database"
protoPayload.methodName="cloudsql.instances.query"
protoPayload.request.@type="type.googleapis.com/google.cloud.sql.audit.v1.PgAuditEntry"
(protoPayload.request.auditClass="DDL" OR protoPayload.request.auditClass="ROLE")
protoPayload.request.statement:"trustforge"
```

The alert is specifically for DDL/GRANT/REVOKE traffic, not normal app DML.
The read-only migration data-check separately verifies role membership,
ownership, schema CREATE and table privilege matrices; both are required. A
failed data-check or an unexpected pgAudit hit stops the release and preserves
the DB/Logging evidence.

Status: **not executed**. This is the concrete material required by the CISO
condition; production evidence is still a release gate.
