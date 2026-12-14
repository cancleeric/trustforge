# Isolated local admin configuration

Product issue: hurricanesoft/trustforge#11.

An AWS-isolated local runtime can explicitly select a durable JSON configuration
store. The default remains DynamoDB; PostgreSQL selection and both cloud stores
retain their existing behavior. There is no automatic fallback to JSON.

The local runtime launcher must provision a private, current-user-owned directory
with mode `0700`, then inject:

```text
TRUSTFORGE_ADMIN_CONFIG_BACKEND=json
TRUSTFORGE_ADMIN_CONFIG_JSON_PATH=<absolute normalized path>/admin-config.json
```

Use the physical directory path, without symlink ancestors or `..` components.
The store does not create directories or change permissions on existing files.
It creates the data file lazily on the first successful change and an adjacent
`admin-config.json.lock` file for interprocess locking. Both must be owned by the
runtime user, mode `0600`, regular files with exactly one hard link. Symlinks,
FIFOs, unsafe permissions, missing directories and corrupt documents fail closed.
The same local user remains the trust boundary; this is a local single-host
store, not a network filesystem or multi-host service.

The existing authenticated HTTP routes and token handling are unchanged. JSON
holds configuration values, the existing live-token SHA-256 hash/last-four
representation, and masked audit records. The admin authentication token is not
part of this document. Do not place credentials in the file path or audit actor.

A successful changed PUT increments the version once and durably records its
audit entry in the same JSON replacement. A stable `flock` file serializes CAS
across processes. The replacement is written to a unique same-directory `0600`
file, flushed and fsynced, atomically renamed, then the parent directory is
fsynced before acknowledgement. Stale versions return the existing HTTP `409`,
including same-value stale requests. Retrying the current value/version is a
no-op. A failed write never reports success; after an uncertain filesystem
failure, read the current version before retrying.

New store instances read the same file after restart. Existing hot-path caches
retain the 15-second per-process TTL contract. No data is automatically expired,
truncated or repaired. The combined file has a 64 MiB safety limit; exceeding it
fails rather than dropping audit history. Preserve the complete private
directory as a compressed backup while the local service is stopped before any
operator-approved recovery. Never remove the stable lock file while a process
can use the store. Corrupt files must be preserved for review and restored from
a verified backup through the normal controlled process.

This product change does not wire a launcher, restart a runtime, alter a secret,
touch an application DB, add a migration, or enable hAuth.

Synthetic verification is in `tests/test_admin_config_json.py`: real ephemeral
loopback HTTP PUT/GET/audit/409, recreated store persistence, two spawned processes
racing the same version, atomic failure, masking, corrupt data and unsafe paths.
