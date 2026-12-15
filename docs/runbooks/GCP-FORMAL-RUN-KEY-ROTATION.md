# GCP formal-run HMAC key rotation / rollback

> Production execution requires the exact authorization defined by the current
> Wiki authorization policy and a controlled deployment window. This runbook is
> technical material; it does not grant production access. Never put secret
> values in tickets, chat, logs, receipts, or this document. Use key ids only.

## Covered runtime keys

The formal authority uses independent HMAC keys. A deployment with rotation
support injects the plural JSON keyring and selects its active entry with the
existing key-id env. The singular env remains a legacy one-key fallback for
local/support; production always requires the plural keyrings and explicit active IDs.

| Purpose | Keyring env | Active-id env | Legacy fallback |
|---|---|---|---|
| caller scope | `TRUSTFORGE_FORMAL_CALLER_SECRETS` | `TRUSTFORGE_FORMAL_CALLER_KEY_ID` | `TRUSTFORGE_FORMAL_CALLER_SECRET` |
| idempotency | `TRUSTFORGE_FORMAL_IDEMPOTENCY_SECRETS` | `TRUSTFORGE_FORMAL_IDEMPOTENCY_KEY_ID` | `TRUSTFORGE_FORMAL_IDEMPOTENCY_SECRET` |
| retention locator | `TRUSTFORGE_FORMAL_RETENTION_SECRETS` | `TRUSTFORGE_FORMAL_RETENTION_KEY_ID` | `TRUSTFORGE_FORMAL_RETENTION_SECRET` |
| request fingerprint | `TRUSTFORGE_FORMAL_FINGERPRINT_SECRETS` | `TRUSTFORGE_FORMAL_FINGERPRINT_KEY_ID` | `TRUSTFORGE_FORMAL_FINGERPRINT_SECRET` |
| content guard | `TRUSTFORGE_FORMAL_CONTENT_SECRETS` | `TRUSTFORGE_FORMAL_CONTENT_KEY_ID` | `TRUSTFORGE_FORMAL_CONTENT_SECRET` |

The browser-scope cookie has its own existing keyring:
`TRUSTFORGE_FORMAL_SCOPE_SECRETS` / `TRUSTFORGE_FORMAL_SCOPE_ACTIVE_KEY_ID`.
Do not mix the browser-scope key with the five receipt keys.

Each keyring value is a JSON object of `key_id -> secret_string`; every secret
must encode to at least 32 bytes. The active id must be present. The runtime
rejects duplicate ids, duplicate secret values, short values, missing active ids,
and malformed JSON before serving a formal request. It will not fall back to AWS
SSM when the formal backend is PostgreSQL or the environment is production.

## What candidate lookup covers

- **caller / idempotency / retention**: the coordinator builds all active and
  previous key combinations as identity candidates. The active identity is used
  for new authority; retained rows may be found under a previous caller,
  idempotency, or retention scope.
- **fingerprint**: previous fingerprint ids are explicit lookup candidates.
- **content**: previous content ids are searched as content-guard candidates;
  previous retention scopes are searched as well, so a new idempotency key can
  reuse a guard created before a retention rotation.
- If more than one valid guard/row is found, the authority fails closed instead
  of guessing. An ambiguous result must be investigated before retrying.
- Content candidates require the PostgreSQL/SQLite authority. The legacy
  DynamoDB adapter rejects content-candidate rotation and must not be used for
  the GCP release.

## Why Secret Manager alone is not enough

`idempotency` rows and terminal replays retain the key ids/HMACs and content
guards they were created with. A new Secret Manager version changes the active
value, but without the old value in the same runtime keyring the old row cannot
be found; a same-key retry can become a conflict or a new chargeable run.
Therefore the keyring must contain both versions during the overlap, and every
API replica must have the both-version keyring before the active-id switch.

## Two-phase overlap procedure

Use one key type at a time when practical, so evidence and rollback are
unambiguous. All values below are examples of ids; never record actual secrets.

1. **Preconditions / evidence**: confirm the service is running PostgreSQL
   formal authority (`TRUSTFORGE_FORMAL_RUN_BACKEND=postgres`,
   `ANALYSIS_BACKEND=postgres`), capture the current active ids (not values),
   database backup/restore evidence, and Cloud Run revision/traffic state.
   Confirm no old revision can receive traffic while lacking the future keyring.
2. **Introduce explicit keyrings if not already present**: create a Singular
   Manager version per plural env containing only the current active key. Deploy
   it to every API replica and verify the active id still resolves. This is a
   configuration migration, not a cryptographic rotation.
3. **Prepare overlap**: add the new key to each intended keyring while keeping
   the old key and keeping the active-id env on the old key. Publish new Secret
   Manager versions (add version, do not overwrite/disable the old one), deploy
   the API revision(s), and wait until every serving replica has the both-key
   ring. The worker job does not need the HMAC keyrings; it uses the identity
   fields already stored in its queue.
4. **Switch active id**: change only the active-id env to the new key id while
   the ring still contains the old key. Roll out and verify. During the rollout,
   replicas may write under the old or new active id; because all serving
   replicas hold both keys, each can find the other's retained authority.
5. **Overlap**: keep old keys until removal conditions below are proven. Every
   old-key and new-key id may continue to be looked up. Do not disable old Secret
   Manager versions merely because a new version exists.
6. **Remove old keys**: only after the reference/purge checks below are empty
   (or the documented full-retention purge has completed), remove the old key
   from the keyring, publish a new version, deploy, and verify again.

### Required removal checks

For caller/idempotency/fingerprint/content, check both live authority rows and
retained tombstones/guards before removing the old key id. These are **id**
checks, not value checks:

```sql
SELECT count(*) FROM trustforge.formal_run_idempotency
 WHERE caller_key_id = :old_caller_id;       -- and caller_key_id in tombstones
SELECT count(*) FROM trustforge.formal_run_idempotency
 WHERE key_key_id = :old_idempotency_id;     -- and key_key_id in tombstones
SELECT count(*) FROM trustforge.formal_run_idempotency
 WHERE fingerprint_key_id = :old_fingerprint_id;
SELECT count(*) FROM trustforge.formal_run_content_guard
 WHERE content_key_id = :old_content_id;
```

The tombstone table has the same caller/idempotency id columns and must be
included. Do not remove a key while any matching row, including a tombstone,
remains.

The retention key id is intentionally not stored in the receipt rows (the
retained value is the scope-locator HMAC). Therefore an operator must **not**
remove an old retention key merely because the row-id queries above are empty.
Keep it until the formal authority tables have been fully drained/purged by the
controlled retention policy, or until a separately reviewed migration can prove
that no retained scope could have originated from the old retention key. This is
the conservative safety rule until retention/GC is implemented and evidenced.

### Rollback

To roll back an active-id change, select the old key id again while keeping both
keys in every keyring and redeploy. Because the previous key was never removed,
old and new receipts remain findable. A rollback must never be implemented by
deleting the new key or by reverting to a singular-only env while any new-key
rows exist. If a key is believed compromised, stop and handle it as a security
incident; ordinary overlap rollback cannot make a compromised key safe.

### Browser scope cookie

The scope cookie keyring must also contain both the old and new scope keys. The
cookie's active id is a non-secret selector; old cookies validate while their key
remains in `TRUSTFORGE_FORMAL_SCOPE_SECRETS`. Rotate it with the same two-phase
rule. Its signed cookie lifetime is long (one year in current code), so removal
requires the agreed cookie policy—not merely this receipt-key procedure.

## Verification and evidence

- Run/retain evidence for `tests/test_formal_run_rotation.py` and
  `tests/test_formal_run_postgres.py` (rotation candidate and real local
  PostgreSQL tests), plus the formal HTTP/runtime suites.
- After each production phase, verify: formal API 503 rate does not rise; no
  new `idempotency_conflict`/ambiguous-content spikes; replay behaviour is intact;
  Cloud Run revisions serving traffic all carry the intended active id and
  both-key ring; no secret value appears in logs/receipts.
- Record only key ids, Secret Manager version numbers, revision/config evidence,
  timestamps, operator, and approval reference. Store the execution receipt in
  the controlled production operations record.
- Do not perform a production rotation without the controlled migration/release
  authorization; this document is not that authorization.
