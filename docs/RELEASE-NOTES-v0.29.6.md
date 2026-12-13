# TrustForge v0.29.6

Release date: 2026-12-13

## Highlights

- Historical replay preserves valid snapshot identifiers, rejects malformed or reserved explicit identities and exports its exact run scope. Stored snapshots are not rewritten.
- The existing onboarding and upgrade dialogs receive initial keyboard focus, contain Tab navigation, close with Escape and restore focus to their opener or current navigation.
- The handoff concurrency test reports worker exceptions directly and releases its workers in all paths.

## Verification

- Author-side targeted replay, dialog/integration, handoff and version checks are recorded in the recovery evidence.
- Independent source review, the full local pre-push gate and local deployment acceptance remain pending. This preparation does not authorize or perform a release-branch merge or production deployment.
