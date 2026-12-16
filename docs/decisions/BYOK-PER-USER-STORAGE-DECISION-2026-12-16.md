# BYOK per-user / multi-tenant credential storage — decision disposition (2026-12-16)

Base: main `4a92c6579cb8235915af69f5e6e00431e7761afb` (0.30.1). Status: **BLOCKED / NO-GO for implementation in the current local scope**.

## Decision

Do **not** implement persistent per-user or multi-tenant BYOK key storage now. Keep WP03 / Gitea #102 as an open blocked design decision. The local delivery is limited to:

- the existing single-installer encrypted key (development-only), and
- the just-delivered per-request browser own-key mode, where the user types a key for that page/session only (WP01/WP02, issues #100/#101).

The per-request mode is **not** a per-user credential store and must not be presented as one. No user key, tenant identity, KEK, schema, migration, secret or production configuration is created by this decision.

## Context

- This is a local-single-installation product step. The current BYOK API accepts a per-request key header or falls back to one installer key; there is no authenticated user/tenant identity on the BYOK data path and no persistent user credential record.
- `docs/reports/BYOK-OWN-KEY-ANALYSIS-2026-12-16.md` evaluated four options. Option B (installer + explicit per-request own-key mode) was delivered as WP01/WP02. Option D (per-user/multi-tenant persistence) requires a separate product/security decision.
- Issue #16 originally scoped per-request BYOK with no DB persistence. A persistent per-user store is a different product/security commitment.

## Requirements if a future go/no-go opens WP03

Any implementation must first have an approved design covering all of the following; none of these is authorized by this decision:

1. **Identity and tenant boundary**: authenticated user/tenant identity, ownership, admin vs user authority, no caller-supplied actor; explicit behavior for anonymous/local users.
2. **Encryption and key lifecycle**: authenticated encryption at rest (AES-256-GCM or equivalent), separate KEK/secret management, versioning and rotation, fail-closed behavior on missing/tampered key material, no plaintext in DB/logs/metrics/crash dumps.
3. **Isolation and access control**: user/tenant-scoped reads/writes, cross-tenant denial, per-request and per-user isolation, no shared fallback key, no provider/key substitution.
4. **Audit and lifecycle**: write/rotate/delete/export events, actor/reason/timestamp, retention, deletion propagation, backup/restore and restoration proof, incident response.
5. **Operational limits**: per-user quota/cost visibility, provider rate-limit handling, no automatic paid retries, bounded timeouts/body sizes, abuse controls.
6. **Migration and rollback**: approved DB schema/migration procedure, backup, forward repair, rollback/restore and compatibility with the existing installer/per-request paths.
7. **Security/product approvals**: CISO/security review, CPO/product review, exact production release authorization, Cloud SQL/Secret Manager/IAM design if production is proposed.

## Explicit non-claims

- No persistent per-user key is implemented.
- No multi-tenant isolation, authentication integration, secret manager wiring, schema change or migration is present.
- No production deployment or secret rotation is authorized or performed.
- Local branch `main` at `4a92c657` contains WP01/WP02 source and local deployment evidence only; it does not claim WP03 completion.

## Next step

If Eric wants to pursue per-user persistence, open a new, separately authorized design and implementation sequence after choosing the identity/security model; do not start by adding a DB column or copying a key into a server file. Until then #102 remains open and blocked, while local users can continue to use the installer key or per-request browser keys in WP01/WP02.
