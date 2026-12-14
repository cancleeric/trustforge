# TrustForge v0.29.3

Release date: 2026-12-12

## Highlights

- Promote the already merged admin-console HTTP/PostgreSQL journey tests (#1583).
- Carry the PG15-compatible admin-config constraint verification material (#1580).
- Automatically synchronize the canonical backend and frontend package/lock versions using scripts/release_version.py.

## Verification

- Exact-candidate quality gate, Eye output, independent reviews and merge evidence are tracked in #1586 and its promotion PR.
- PostgreSQL E2E remains opt-in; a skipped test is not production acceptance.
- This release does not execute migrations or enable unfinished LLM work (#1585).
- Local runtime and production deployment require separate observed receipts. Production promotion remains gated on precise authorization and verified backup.
