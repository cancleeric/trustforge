# AIMS Tabletop Record AIMS-TT-0001

| Field | Value |
| --- | --- |
| Document ID | AIMS-LIFE-TT-0001 |
| Version / status | 1.0 / executed record (readiness exercise) |
| Owner / approver | Engineering owner (role) / record review at next management review |
| Execution date | 2026-12-09 |
| Classification | internal |
| Repository path | `docs/aims/06-lifecycle/tabletop-aims-tt-0001.md` |

This is an executed tabletop record for scenario AIMS-TT-0001 from
`lifecycle-control-matrix.md`. It is a readiness exercise: it demonstrates the
lifecycle controls against a replayable run, and it does not claim control
effectiveness in production or independent audit coverage.

## Scenario

> Formal BTC analysis has a rich snapshot but the final report shows only
> narrow price-source claims.

Failure mode under test: source-kind collapse — a rich multi-source snapshot
silently degrades into a price-only report, hiding news/on-chain/regulatory/
social evidence from the reader.

## Method

Executed against develop HEAD (`3462f422`, post-#1426 lineage stamping) with
the repository's own offline analysis pipeline — no production system, no
Bedrock spend, no live provider calls. Reproduction is committed at
`scripts/aims_tabletop_tt0001.py`:

```
PYTHONPATH=src python scripts/aims_tabletop_tt0001.py
```

The script injects 6 byte-stable documents across 5 source kinds
(price/news/whale_onchain/regulatory/social) from 6 distinct sources via a
stubbed `collect()`; one BTC risk job runs through the full five-stage
pipeline (source_ingestion -> claim_extraction -> trust_reasoning ->
evidence_assembly -> report_delivery).

## Expected vs Actual

| Check | Expected (control) | Actual (2026-12-09 run) | Deviation |
| --- | --- | --- | --- |
| Snapshot identity preserved end-to-end (AIMS-LIFE-DAT-001 / OPS-001) | report carries the snapshot it consumed | `report.snapshot_id = snap-btc-cd34eb5df49fe6e0` equals the created snapshot; `result_published` lineage event carries the same snapshot | none |
| Run identity preserved (AIMS-LIFE-OPS-001) | report carries run id and scoring version | `report.run_id` equals the job id of the run (uuid-derived, single-execution value); `scoring_version = fixed-heuristic-v1+isotonic-v1` | none |
| Source-kind diversity survives to the report (scenario core) | all five injected kinds visible; nothing silently dropped | `source_kind_distribution = {"price":1,"news":2,"whale_onchain":1,"regulatory":1,"social":1}`; `excluded_source_kind_counts = {}`; 6/6 evidence rows retained from 6 distinct sources | none |
| Evidence traceability (AIMS-LIFE-DAT-001) | every conclusion traceable to evidence ids | `evidence_ids` carries 6 identifiers (claim_id or content_reference) | none |
| Honest decision state (AIMS-LIFE-VAL-001 semantics) | no overconfident state on synthetic-thin data | `decision_state = normal` — acceptable for this fixture; abstain/low-confidence behavior is covered separately by sparse-data regression tests, not by this scenario | scope note, not a deviation |

## Evidence

- Reproduction script: `scripts/aims_tabletop_tt0001.py` (committed). Determinism boundary, stated precisely: the fixture documents are byte-stable and `snapshot_id` is derived from the snapshot content hash, so an identical checkout re-derives the identical `snapshot_id` (`snap-btc-cd34eb5df49fe6e0`, verified across two consecutive runs on 2026-12-09); `job_id`/`run_id` are uuid4-derived and the workspace directory is a fresh `mkdtemp` — those are single-execution values and are printed per run, not reproduced.
- Run workspace (temporary, single-execution): `tt.sqlite3` inside the printed mkdtemp directory — analysis_snapshots/analysis_jobs/analysis_results rows plus lineage events.
- Controls exercised in code: `analysis_flow._stage_report_delivery` lineage stamping (#1426, `src/trustforge/report_lineage.py`), source-kind distribution computation (`src/trustforge/schema.py`), publication profile (`require_report_lineage`).
- Related regression tests: `tests/test_report_lineage_contract.py` (flow-level lineage retention), `tests/test_snapshot_isolation_hardening.py` (snapshot immutability under concurrent data arrival, #1427).

## Findings and Disposition

| Finding | Severity | Disposition |
| --- | --- | --- |
| No source-kind collapse observed; the TT-0001 failure mode is currently guarded by distribution fields plus lineage stamping | — | keep AIMS-RISK-0001 open until #1340 delivers the rich/sparse regression disclosure it tracks; this record is one replayable sample, not a substitute |
| Tabletop exercised only the offline pipeline; Bedrock-live narrative path not covered by this scenario | P3 | next tabletop should cover the live-gate path (`_bedrock_live_attempt`) with cost reservation evidence |

## Reviewer

Executed and recorded by the engineering deputy (kimi session, 2026-12-09).
Record review: to be sampled in the next internal-audit readiness exercise
(`docs/aims/09-audit/`); independence note — the recorder implemented #1426,
so this record must not be counted as independent verification of that control.
