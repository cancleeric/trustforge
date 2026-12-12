# TrustForge v0.29.4

Release date: 2026-12-12

## Highlights

- Isolated local runtimes can explicitly select a private JSON admin config store.
- Saving settings uses cross-process CAS and commits its masked audit record in
  the same durable file. Existing cloud backend defaults remain unchanged.

## Verification

- Focused synthetic HTTP, persistence, concurrent CAS, failure and file-safety
  coverage is in `tests/test_admin_config_json.py`.
- Pre-push, independent reviews, launcher wiring, runtime acceptance, release,
  deployment, and rollback evidence remain separate gates.
