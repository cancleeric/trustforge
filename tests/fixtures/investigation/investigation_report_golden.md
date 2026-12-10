# Investigation Report — rep-i5-golden

- **Schema:** `trustforge.investigation.report/v1`
- **Investigation:** `inv-i5-golden`
- **As of:** `2026-10-02T13:00:00Z`
- **Generated at:** `2026-10-02T13:00:00Z`
- **Subject:** Aurora Protocol status \| Q4
- **Question:** Which Aurora claims are verified as of 2026-10-02?
- **Scope tags:** `aurora`, `i5-golden`

## Summary

| Metric | Value |
| --- | --- |
| Total claims | 9 |
| Verified | 4 |
| Corroborated | 1 |
| Refuted | 0 |
| Unresolved | 2 |
| Unverified | 2 |
| Affirmative conclusions | 5 |
| Claims with unknowns | 4 |
| Total unknown items | 6 |
| Evidence items | 11 |
| Captured snapshots (article_count) | 10 |
| Independent origin groups (independent_group_count) | 1 |
| Origin groups | 9 |
| Same-origin copies | 1 |
| Contradicting groups | 0 |
| Unknown groups | 8 |

## Claims

### c-archive — verified

> Aurora v2.0 maintenance completed at block 8,100,000.

- **Conclusion:** Verified — Confirmed by linked E3/E4 evidence (primary/authoritative snapshot or independently reproduced artifact) with no contradictory source groups.
- **Settled:** yes | **Affirmative:** yes
- **Highest linked evidence level:** `E3`
- **Linked captured-source evidence (E1+):** yes
- **Source groups:** article_count=1 independent_group_count=1 origin_groups=1 same_origin_copies=0 contradicting=0 unknown=0

#### Supporting evidence (corroborating)

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `ev-c-archive-archive-fx-arch` | `E3` | yes | `unknown` | no | `grp-44f967a3e98b2ab5d88f7a2f` | `corroborating` | `snap-arch` | authoritative archive_snapshot copy of https://aurora.fixture.invalid/announcements/2026-07-01-maintenance; not live original |

#### Contradicting evidence

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| — | — | — | — | — | — | — | — | _None_ |

#### Unknown / unclassified evidence

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| — | — | — | — | — | — | — | — | _None_ |

#### Origin groups & source relations

- `grp-44f967a3e98b2ab5d88f7a2f` (**corroborating**, anchor `snap-arch`): snapshots `snap-arch`; kinds —; evidence `ev-c-archive-archive-fx-arch`; URLs: https://aurora.fixture.invalid/announcements/2026-07-01-maintenance, https://web.archive.fixture.invalid/maintenance

#### Recovery ladder

- **Settled rung:** `archive`
- **Recovery evidence level:** `E3`
- **Original source recovered:** no
- **Target URLs:** `https://aurora.fixture.invalid/announcements/2026-07-01-maintenance`

| Rung | Outcome | Availability | Method | Evidence | Snapshot | HTTP | Original | Detail |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `live` | `failed` | `deleted` | `live_http` | — | — | 404 | no | original source unavailable (deleted): http_404_not_found |
| `official_mirror` | `failed` | `not_found` | `official_mirror` | — | — | — | no | — |
| `index_cache` | `failed` | `not_found` | `rss_feed` | — | — | — | no | — |
| `archive` | `selected` | `available` | `web_archive` | `ev-c-archive-archive-fx-arch` | `snap-arch` | 200 | no | authoritative archive_snapshot recovered (not original source) |
| `secondary_quote` | `skipped` | `not_attempted` | `secondary_quote` | — | — | — | no | settled_by:archive |
| `inference` | `skipped` | `not_attempted` | `inference` | — | — | — | no | captured_source_recovered |
| `unresolved` | `skipped` | `not_attempted` | `unresolved` | — | — | — | no | evidence_recovered:E3 |

Failures:

- `live`: `http_404_not_found` (`deleted`, HTTP 404) — original source unavailable (deleted): http_404_not_found
- `official_mirror`: `no_candidate` (`not_found`)
- `index_cache`: `no_candidate` (`not_found`)

#### Unknowns

- _None._

### c-contra — unresolved

> Aurora draft activates on 2026-10-15.

- **Conclusion:** Unresolved — No settled conclusion: cited source groups contradict each other or the source could not be recovered.
- **Settled:** no | **Affirmative:** no
- **Highest linked evidence level:** `E1`
- **Linked captured-source evidence (E1+):** yes
- **Source groups:** article_count=3 independent_group_count=1 origin_groups=3 same_origin_copies=0 contradicting=1 unknown=1

#### Supporting evidence (corroborating)

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `ev-c-contra-secondary_quote-fx-oct` | `E1` | yes | `unknown` | no | `grp-daae792611fce4a1bbba2597` | `corroborating` | `snap-oct` | single secondary quotation; not independently checked |

#### Contradicting evidence

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `ev-c-contra-secondary_quote-fx-nov` | `E1` | yes | `unknown` | no | `grp-61b251ac2c5c82f9ce55a4e2` | `contradicting` | `snap-nov` | single secondary quotation; not independently checked |

#### Unknown / unclassified evidence

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `ev-c-contra-index_cache-fx-idx` | `E1` | yes | `unknown` | no | `grp-a3124ce3d135ad31128f3eb8` | `unknown` | `snap-idx` | index metadata only (search_index); not original content |

#### Origin groups & source relations

- `grp-61b251ac2c5c82f9ce55a4e2` (**contradicting**, anchor `snap-nov`): snapshots `snap-nov`; kinds —; evidence `ev-c-contra-secondary_quote-fx-nov`; URLs: https://critique.fixture.invalid/draft
- `grp-a3124ce3d135ad31128f3eb8` (**unknown**, anchor `snap-idx`): snapshots `snap-idx`; kinds —; evidence `ev-c-contra-index_cache-fx-idx`; URLs: https://aurora.fixture.invalid/announcements/2026-09-10-draft, https://search.fixture.invalid/?q=draft
- `grp-daae792611fce4a1bbba2597` (**corroborating**, anchor `snap-oct`): snapshots `snap-oct`; kinds —; evidence `ev-c-contra-secondary_quote-fx-oct`; URLs: https://press-oct.fixture.invalid/draft

Effective I1 relations:

- `rel-nov-oct`: `snap-nov` —`contradicts` (`independent`)→ `snap-oct` — Conflicting activation dates

#### Recovery ladder

- **Settled rung:** `unresolved`
- **Recovery evidence level:** `E1`
- **Original source recovered:** no
- **Target URLs:** `https://aurora.fixture.invalid/announcements/2026-09-10-draft`, `https://critique.fixture.invalid/draft`, `https://press-oct.fixture.invalid/draft`

| Rung | Outcome | Availability | Method | Evidence | Snapshot | HTTP | Original | Detail |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `live` | `failed` | `deleted` | `live_http` | — | — | 404 | no | original source unavailable (deleted): http_404_not_found |
| `official_mirror` | `failed` | `not_found` | `official_mirror` | — | — | — | no | — |
| `index_cache` | `partial` | `metadata_only` | `search_index` | `ev-c-contra-index_cache-fx-idx` | `snap-idx` | 200 | no | metadata/snippet only; continuing ladder for full source |
| `archive` | `failed` | `not_found` | `web_archive` | — | — | — | no | — |
| `secondary_quote` | `partial` | `available` | `secondary_quote` | `ev-c-contra-secondary_quote-fx-oct` | `snap-oct` | 200 | no | single secondary quotation (E1); not original source |
| `secondary_quote` | `partial` | `available` | `secondary_quote` | `ev-c-contra-secondary_quote-fx-nov` | `snap-nov` | 200 | no | contradicts recovered source group(s): snap-oct |
| `inference` | `skipped` | `not_attempted` | `inference` | — | — | — | no | captured_source_recovered |
| `unresolved` | `skipped` | `not_attempted` | `unresolved` | — | — | — | no | evidence_recovered:E1 |

Failures:

- `live`: `http_404_not_found` (`deleted`, HTTP 404) — original source unavailable (deleted): http_404_not_found
- `official_mirror`: `no_candidate` (`not_found`)
- `archive`: `no_candidate` (`not_found`)

#### Unknowns

- **`unresolved_contradiction`:** Cited sources contradict each other (contradicting groups: grp-61b251ac2c5c82f9ce55a4e2; contradicts relations: rel-nov-oct). Recovery failures: live:http_404_not_found (deleted HTTP 404); official_mirror:no_candidate (not_found); archive:no_candidate (not_found). (evidence: `ev-c-contra-index_cache-fx-idx`, `ev-c-contra-secondary_quote-fx-nov`, `ev-c-contra-secondary_quote-fx-oct`)
- **`unknown_relation`:** Origin groups grp-a3124ce3d135ad31128f3eb8 have unknown independence/lineage relative to the anchor and are excluded from independent_group_count. (evidence: `ev-c-contra-index_cache-fx-idx`)

### c-corrob — corroborated

> Aurora v2.5 readiness is 94% for 2026-11-15.

- **Conclusion:** Corroborated — Supported by linked E2 evidence across 2 independent, non-contradicting source groups.
- **Settled:** yes | **Affirmative:** yes
- **Highest linked evidence level:** `E2`
- **Linked captured-source evidence (E1+):** yes
- **Source groups:** article_count=2 independent_group_count=2 origin_groups=2 same_origin_copies=0 contradicting=0 unknown=0

#### Supporting evidence (corroborating)

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `ev-c-corrob-e2-snap-quote-b-snap-quote-c` | `E2` | yes | `independent` | no | `grp-3eddaa7469caf13c3b7d00a4`, `grp-e602f1e34f51ef7d724c455d` | `corroborating` | `snap-quote-b`, `snap-quote-c` | 2 independent secondary source groups corroborate the claim |

#### Contradicting evidence

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| — | — | — | — | — | — | — | — | _None_ |

#### Unknown / unclassified evidence

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| — | — | — | — | — | — | — | — | _None_ |

#### Origin groups & source relations

- `grp-3eddaa7469caf13c3b7d00a4` (**corroborating**, anchor `snap-quote-c`): snapshots `snap-quote-c`; kinds —; evidence `ev-c-corrob-e2-snap-quote-b-snap-quote-c`; URLs: https://press-c.fixture.invalid/aurora
- `grp-e602f1e34f51ef7d724c455d` (**corroborating**, anchor `snap-quote-b`): snapshots `snap-quote-b`; kinds —; evidence `ev-c-corrob-e2-snap-quote-b-snap-quote-c`; URLs: https://press-b.fixture.invalid/aurora

Effective I1 relations:

- `rel-qb-qc`: `snap-quote-b` —`corroborates` (`independent`)→ `snap-quote-c` — Independent outlets

#### Recovery ladder

- **Settled rung:** `secondary_quote`
- **Recovery evidence level:** `E2`
- **Original source recovered:** no
- **Target URLs:** `https://agg.fixture.invalid/aurora`, `https://press-b.fixture.invalid/aurora`, `https://press-c.fixture.invalid/aurora`

| Rung | Outcome | Availability | Method | Evidence | Snapshot | HTTP | Original | Detail |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `live` | `failed` | `not_found` | `live_http` | — | — | — | no | — |
| `official_mirror` | `failed` | `not_found` | `official_mirror` | — | — | — | no | — |
| `index_cache` | `failed` | `not_found` | `rss_feed` | — | — | — | no | — |
| `archive` | `failed` | `not_found` | `web_archive` | — | — | — | no | — |
| `secondary_quote` | `selected` | `available` | `secondary_quote` | `ev-c-corrob-e2-snap-quote-b-snap-quote-c` | `snap-quote-b` | 200 | no | independent secondary corroboration (not original) |
| `secondary_quote` | `selected` | `available` | `secondary_quote` | `ev-c-corrob-e2-snap-quote-b-snap-quote-c` | `snap-quote-c` | 200 | no | independent secondary corroboration (not original) |
| `secondary_quote` | `skipped` | `available` | `secondary_quote` | — | `snap-repost` | 200 | no | deduplicated_same_origin:snap-quote-b |
| `inference` | `skipped` | `not_attempted` | `inference` | — | — | — | no | captured_source_recovered |
| `unresolved` | `skipped` | `not_attempted` | `unresolved` | — | — | — | no | evidence_recovered:E2 |

Failures:

- `live`: `no_candidate` (`not_found`)
- `official_mirror`: `no_candidate` (`not_found`)
- `index_cache`: `no_candidate` (`not_found`)
- `archive`: `no_candidate` (`not_found`)

#### Unknowns

- _None._

### c-empty — unresolved

> Aurora secret unannounced feature exists.

- **Conclusion:** Unknown (no evidence) — No evidence has been collected for this claim; no conclusion is drawn.
- **Settled:** no | **Affirmative:** no
- **Highest linked evidence level:** — (none)
- **Linked captured-source evidence (E1+):** no
- **Source groups:** article_count=0 independent_group_count=0 origin_groups=0 same_origin_copies=0 contradicting=0 unknown=0

#### Supporting evidence (corroborating)

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| — | — | — | — | — | — | — | — | _None_ |

#### Contradicting evidence

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| — | — | — | — | — | — | — | — | _None_ |

#### Unknown / unclassified evidence

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| — | — | — | — | — | — | — | — | _None_ |

#### Origin groups & source relations

- _No captured origin groups._

#### Recovery ladder

- **Settled rung:** `unresolved`
- **Recovery evidence level:** —
- **Original source recovered:** no
- **Target URLs:** `https://aurora.fixture.invalid/announcements/2099-unannounced`

| Rung | Outcome | Availability | Method | Evidence | Snapshot | HTTP | Original | Detail |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `live` | `failed` | `not_found` | `live_http` | — | — | — | no | — |
| `official_mirror` | `failed` | `not_found` | `official_mirror` | — | — | — | no | — |
| `index_cache` | `failed` | `not_found` | `rss_feed` | — | — | — | no | — |
| `archive` | `failed` | `not_found` | `web_archive` | — | — | — | no | — |
| `secondary_quote` | `failed` | `not_found` | `secondary_quote` | — | — | — | no | — |
| `inference` | `failed` | `not_found` | `inference` | — | — | — | no | — |
| `unresolved` | `failed` | `not_found` | `unresolved` | — | — | — | no | — |

Failures:

- `live`: `no_candidate` (`not_found`)
- `official_mirror`: `no_candidate` (`not_found`)
- `index_cache`: `no_candidate` (`not_found`)
- `archive`: `no_candidate` (`not_found`)
- `secondary_quote`: `no_candidate` (`not_found`)
- `inference`: `no_inference_available` (`not_found`)
- `unresolved`: `no_source_found` (`not_found`)

#### Unknowns

- **`no_evidence`:** No evidence items are attached to this claim.
- **`unresolved_source`:** Source could not be recovered to a verifiable captured original. Recovery failures: live:no_candidate (not_found); official_mirror:no_candidate (not_found); index_cache:no_candidate (not_found); archive:no_candidate (not_found); secondary_quote:no_candidate (not_found); inference:no_inference_available (not_found); unresolved:no_source_found (not_found).

### c-infer — unverified

> Aurora v3 is planned for 2027.

- **Conclusion:** Unknown (no captured source) — Only E0 inference/unresolved markers or unlinked items exist; no captured source backs an affirmative conclusion.
- **Settled:** no | **Affirmative:** no
- **Highest linked evidence level:** `E0`
- **Linked captured-source evidence (E1+):** no
- **Source groups:** article_count=0 independent_group_count=0 origin_groups=0 same_origin_copies=0 contradicting=0 unknown=0

#### Supporting evidence (corroborating)

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| — | — | — | — | — | — | — | — | _None_ |

#### Contradicting evidence

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| — | — | — | — | — | — | — | — | _None_ |

#### Unknown / unclassified evidence

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `ev-c-infer-inference` | `E0` | yes | `unknown` | no | — | — | — | inference (inference): No public announcement yet; inferred from 2026 roadmap cadence. |

#### Origin groups & source relations

- _No captured origin groups._

#### Recovery ladder

- **Settled rung:** `inference`
- **Recovery evidence level:** `E0`
- **Original source recovered:** no
- **Target URLs:** `https://aurora.fixture.invalid/announcements/2027-v3-teaser`

| Rung | Outcome | Availability | Method | Evidence | Snapshot | HTTP | Original | Detail |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `live` | `failed` | `deleted` | `live_http` | — | — | 404 | no | original source unavailable (deleted): http_404_not_found |
| `official_mirror` | `failed` | `not_found` | `official_mirror` | — | — | — | no | — |
| `index_cache` | `failed` | `not_found` | `rss_feed` | — | — | — | no | — |
| `archive` | `failed` | `not_found` | `web_archive` | — | — | — | no | — |
| `secondary_quote` | `failed` | `not_found` | `secondary_quote` | — | — | — | no | — |
| `inference` | `selected` | `not_found` | `inference` | `ev-c-infer-inference` | — | — | no | No public announcement yet; inferred from 2026 roadmap cadence. |
| `unresolved` | `skipped` | `not_attempted` | `unresolved` | — | — | — | no | evidence_recovered:E0 |

Failures:

- `live`: `http_404_not_found` (`deleted`, HTTP 404) — original source unavailable (deleted): http_404_not_found
- `official_mirror`: `no_candidate` (`not_found`)
- `index_cache`: `no_candidate` (`not_found`)
- `archive`: `no_candidate` (`not_found`)
- `secondary_quote`: `no_candidate` (`not_found`)

#### Unknowns

- **`no_captured_source`:** No linked captured-source evidence (E1+); only E0 inference/markers or unlinked items. Recovery failures: live:http_404_not_found (deleted HTTP 404); official_mirror:no_candidate (not_found); index_cache:no_candidate (not_found); archive:no_candidate (not_found); secondary_quote:no_candidate (not_found). (evidence: `ev-c-infer-inference`)

### c-live — verified

> Aurora v2.5 activates on 2026-11-15T00:00:00Z.

- **Conclusion:** Verified — Confirmed by linked E3/E4 evidence (primary/authoritative snapshot or independently reproduced artifact) with no contradictory source groups.
- **Settled:** yes | **Affirmative:** yes
- **Highest linked evidence level:** `E3`
- **Linked captured-source evidence (E1+):** yes
- **Source groups:** article_count=1 independent_group_count=1 origin_groups=1 same_origin_copies=0 contradicting=0 unknown=0

#### Supporting evidence (corroborating)

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `ev-c-live-live-fx-live` | `E3` | yes | `unknown` | yes | `grp-3858d4169394d753917ab3e6` | `corroborating` | `snap-live` | live original captured at 2026-10-02T09:00:00Z |

#### Contradicting evidence

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| — | — | — | — | — | — | — | — | _None_ |

#### Unknown / unclassified evidence

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| — | — | — | — | — | — | — | — | _None_ |

#### Origin groups & source relations

- `grp-3858d4169394d753917ab3e6` (**corroborating**, anchor `snap-live`): snapshots `snap-live`; kinds —; evidence `ev-c-live-live-fx-live`; URLs: https://aurora.fixture.invalid/announcements/2026-10-01-upgrade

#### Recovery ladder

- **Settled rung:** `live`
- **Recovery evidence level:** `E3`
- **Original source recovered:** yes
- **Target URLs:** `https://aurora.fixture.invalid/announcements/2026-10-01-upgrade`

| Rung | Outcome | Availability | Method | Evidence | Snapshot | HTTP | Original | Detail |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `live` | `selected` | `available` | `live_http` | `ev-c-live-live-fx-live` | `snap-live` | 200 | yes | live original source recovered |
| `official_mirror` | `skipped` | `not_attempted` | `official_mirror` | — | — | — | no | settled_by:live |
| `index_cache` | `skipped` | `not_attempted` | `rss_feed` | — | — | — | no | settled_by:live |
| `archive` | `skipped` | `not_attempted` | `web_archive` | — | — | — | no | settled_by:live |
| `secondary_quote` | `skipped` | `not_attempted` | `secondary_quote` | — | — | — | no | settled_by:live |
| `inference` | `skipped` | `not_attempted` | `inference` | — | — | — | no | captured_source_recovered |
| `unresolved` | `skipped` | `not_attempted` | `unresolved` | — | — | — | no | evidence_recovered:E3 |

#### Unknowns

- _None._

### c-mirror — verified

> Legacy v1.9 maintenance starts 2026-08-15T02:00:00Z.

- **Conclusion:** Verified — Confirmed by linked E3/E4 evidence (primary/authoritative snapshot or independently reproduced artifact) with no contradictory source groups.
- **Settled:** yes | **Affirmative:** yes
- **Highest linked evidence level:** `E3`
- **Linked captured-source evidence (E1+):** yes
- **Source groups:** article_count=1 independent_group_count=1 origin_groups=1 same_origin_copies=0 contradicting=0 unknown=0

#### Supporting evidence (corroborating)

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `ev-c-mirror-official_mirror-fx-mirror` | `E3` | yes | `unknown` | no | `grp-8586fad48510648945610d5d` | `corroborating` | `snap-mirror` | authoritative official_mirror copy of https://aurora.fixture.invalid/announcements/2026-08-01-legacy; not live original |

#### Contradicting evidence

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| — | — | — | — | — | — | — | — | _None_ |

#### Unknown / unclassified evidence

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| — | — | — | — | — | — | — | — | _None_ |

#### Origin groups & source relations

- `grp-8586fad48510648945610d5d` (**corroborating**, anchor `snap-mirror`): snapshots `snap-mirror`; kinds —; evidence `ev-c-mirror-official_mirror-fx-mirror`; URLs: https://aurora.fixture.invalid/announcements/2026-08-01-legacy, https://mirror.aurora.fixture.invalid/legacy

#### Recovery ladder

- **Settled rung:** `official_mirror`
- **Recovery evidence level:** `E3`
- **Original source recovered:** no
- **Target URLs:** `https://aurora.fixture.invalid/announcements/2026-08-01-legacy`

| Rung | Outcome | Availability | Method | Evidence | Snapshot | HTTP | Original | Detail |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `live` | `failed` | `deleted` | `live_http` | — | — | 410 | no | original source unavailable (deleted): http_410_gone |
| `official_mirror` | `selected` | `available` | `official_mirror` | `ev-c-mirror-official_mirror-fx-mirror` | `snap-mirror` | 200 | no | authoritative official_mirror recovered (not original source) |
| `index_cache` | `skipped` | `not_attempted` | `rss_feed` | — | — | — | no | settled_by:official_mirror |
| `archive` | `skipped` | `not_attempted` | `web_archive` | — | — | — | no | settled_by:official_mirror |
| `secondary_quote` | `skipped` | `not_attempted` | `secondary_quote` | — | — | — | no | settled_by:official_mirror |
| `inference` | `skipped` | `not_attempted` | `inference` | — | — | — | no | captured_source_recovered |
| `unresolved` | `skipped` | `not_attempted` | `unresolved` | — | — | — | no | evidence_recovered:E3 |

Failures:

- `live`: `http_410_gone` (`deleted`, HTTP 410) — original source unavailable (deleted): http_410_gone

#### Unknowns

- _None._

### c-repro — verified

> Aurora v2.5 readiness recomputes to 94%.

- **Conclusion:** Verified — Confirmed by linked E3/E4 evidence (primary/authoritative snapshot or independently reproduced artifact) with no contradictory source groups.
- **Settled:** yes | **Affirmative:** yes
- **Highest linked evidence level:** `E4`
- **Linked captured-source evidence (E1+):** yes
- **Source groups:** article_count=1 independent_group_count=1 origin_groups=1 same_origin_copies=0 contradicting=0 unknown=0

#### Supporting evidence (corroborating)

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `ev-c-repro-live-fx-live` | `E3` | yes | `unknown` | yes | `grp-3858d4169394d753917ab3e6` | `corroborating` | `snap-live` | live original captured at 2026-10-02T09:00:00Z |
| `ev-c-repro-reproduction-sha256-437748479b0872dab2b422d2385a7e9c8423ec941a3aaf8a9f8bbb94636030db-9a55405213750956` | `E4` | yes | `unknown` | no | `grp-3858d4169394d753917ab3e6` | `corroborating` | `snap-live` | Recomputed readiness ratio from raw validator telemetry. |

#### Contradicting evidence

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| — | — | — | — | — | — | — | — | _None_ |

#### Unknown / unclassified evidence

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| — | — | — | — | — | — | — | — | _None_ |

#### Origin groups & source relations

- `grp-3858d4169394d753917ab3e6` (**corroborating**, anchor `snap-live`): snapshots `snap-live`; kinds —; evidence `ev-c-repro-live-fx-live`, `ev-c-repro-reproduction-sha256-437748479b0872dab2b422d2385a7e9c8423ec941a3aaf8a9f8bbb94636030db-9a55405213750956`; URLs: https://aurora.fixture.invalid/announcements/2026-10-01-upgrade

#### Recovery ladder

- **Settled rung:** `live`
- **Recovery evidence level:** `E4`
- **Original source recovered:** yes
- **Target URLs:** `https://aurora.fixture.invalid/announcements/2026-10-01-upgrade`

| Rung | Outcome | Availability | Method | Evidence | Snapshot | HTTP | Original | Detail |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `live` | `selected` | `available` | `live_http` | `ev-c-repro-live-fx-live` | `snap-live` | 200 | yes | live original source recovered |
| `official_mirror` | `skipped` | `not_attempted` | `official_mirror` | — | — | — | no | settled_by:live |
| `index_cache` | `skipped` | `not_attempted` | `rss_feed` | — | — | — | no | settled_by:live |
| `archive` | `skipped` | `not_attempted` | `web_archive` | — | — | — | no | settled_by:live |
| `secondary_quote` | `skipped` | `not_attempted` | `secondary_quote` | — | — | — | no | settled_by:live |
| `inference` | `skipped` | `not_attempted` | `inference` | — | — | — | no | captured_source_recovered |
| `unresolved` | `skipped` | `not_attempted` | `unresolved` | — | — | — | no | evidence_recovered:E4 |

#### Unknowns

- _None._

### c-thin — unverified

> Aurora roadmap ships in Q4.

- **Conclusion:** Insufficient evidence — Highest linked evidence is E1; independent multi-source corroboration (E2) or primary/reproduced verification (E3/E4) has not been established.
- **Settled:** no | **Affirmative:** no
- **Highest linked evidence level:** `E1`
- **Linked captured-source evidence (E1+):** yes
- **Source groups:** article_count=1 independent_group_count=1 origin_groups=1 same_origin_copies=0 contradicting=0 unknown=0

#### Supporting evidence (corroborating)

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `ev-c-thin-secondary_quote-fx-thin` | `E1` | yes | `unknown` | no | `grp-c953703f789c28e9b44f9447` | `corroborating` | `snap-thin` | single secondary quotation; not independently checked |

#### Contradicting evidence

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| — | — | — | — | — | — | — | — | _None_ |

#### Unknown / unclassified evidence

| Evidence | Level | Linked | Independence | Original | Groups | Group roles | Snapshots | Note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| — | — | — | — | — | — | — | — | _None_ |

#### Origin groups & source relations

- `grp-c953703f789c28e9b44f9447` (**corroborating**, anchor `snap-thin`): snapshots `snap-thin`; kinds —; evidence `ev-c-thin-secondary_quote-fx-thin`; URLs: https://aurora.fixture.invalid/announcements/2026-09-20-roadmap

#### Recovery ladder

- **Settled rung:** `secondary_quote`
- **Recovery evidence level:** `E1`
- **Original source recovered:** no
- **Target URLs:** `https://aurora.fixture.invalid/announcements/2026-09-20-roadmap`

| Rung | Outcome | Availability | Method | Evidence | Snapshot | HTTP | Original | Detail |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `live` | `failed` | `not_found` | `live_http` | — | — | — | no | — |
| `official_mirror` | `failed` | `not_found` | `official_mirror` | — | — | — | no | — |
| `index_cache` | `failed` | `not_found` | `rss_feed` | — | — | — | no | — |
| `archive` | `failed` | `not_found` | `web_archive` | — | — | — | no | — |
| `secondary_quote` | `partial` | `available` | `secondary_quote` | `ev-c-thin-secondary_quote-fx-thin` | `snap-thin` | 200 | no | single secondary quotation (E1); not original source |
| `inference` | `skipped` | `not_attempted` | `inference` | — | — | — | no | captured_source_recovered |
| `unresolved` | `skipped` | `not_attempted` | `unresolved` | — | — | — | no | evidence_recovered:E1 |

Failures:

- `live`: `no_candidate` (`not_found`)
- `official_mirror`: `no_candidate` (`not_found`)
- `index_cache`: `no_candidate` (`not_found`)
- `archive`: `no_candidate` (`not_found`)

#### Unknowns

- **`insufficient_evidence`:** Only E1 linked sourced evidence is available; E2 requires >=2 independent non-contradicting origin groups and E3/E4 requires a primary source or reproduced artifact. Recovery failures: live:no_candidate (not_found); official_mirror:no_candidate (not_found); index_cache:no_candidate (not_found); archive:no_candidate (not_found). (evidence: `ev-c-thin-secondary_quote-fx-thin`)

## Source Timeline

Ordered by `captured_at`, then `archived_at`, then `retrieved_at`, then `snapshot_id` (all UTC).

| Captured at | Archived at | Retrieved at | Snapshot | Source | Kind | Category | Availability | HTTP | Original | Group | Claims | Link |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `2026-10-02T09:00:00Z` | — | `2026-10-02T09:00:00Z` | `snap-live` | `src-aurora` | `primary` | `live_original` | `available` | 200 | yes | `grp-3858d4169394d753917ab3e6` | `c-live`, `c-repro` | https://aurora.fixture.invalid/announcements/2026-10-01-upgrade |
| `2026-10-02T09:05:00Z` | — | `2026-10-02T09:05:00Z` | `snap-mirror` | `src-aurora-mirror` | `primary` | `official_mirror` | `available` | 200 | no | `grp-8586fad48510648945610d5d` | `c-mirror` | https://mirror.aurora.fixture.invalid/legacy |
| `2026-10-02T09:10:00Z` | `2026-07-01T10:00:00Z` | `2026-10-02T09:10:00Z` | `snap-arch` | `src-archive` | `primary` | `archive_snapshot` | `available` | 200 | no | `grp-44f967a3e98b2ab5d88f7a2f` | `c-archive` | https://web.archive.fixture.invalid/maintenance |
| `2026-10-02T10:00:00Z` | — | `2026-10-02T10:00:00Z` | `snap-quote-b` | `src-press-b` | `secondary` | `secondary_quotation` | `available` | 200 | no | `grp-e602f1e34f51ef7d724c455d` | `c-corrob` | https://press-b.fixture.invalid/aurora |
| `2026-10-02T10:05:00Z` | — | `2026-10-02T10:05:00Z` | `snap-quote-c` | `src-press-c` | `secondary` | `secondary_quotation` | `available` | 200 | no | `grp-3eddaa7469caf13c3b7d00a4` | `c-corrob` | https://press-c.fixture.invalid/aurora |
| `2026-10-02T10:10:00Z` | — | `2026-10-02T10:10:00Z` | `snap-repost` | `src-aggregator` | `secondary` | `secondary_quotation` | `available` | 200 | no | `grp-e602f1e34f51ef7d724c455d` | — | https://agg.fixture.invalid/aurora |
| `2026-10-02T10:55:00Z` | — | `2026-10-02T10:55:00Z` | `snap-idx` | `src-search` | `tertiary` | `index_metadata` | `metadata_only` | 200 | no | `grp-a3124ce3d135ad31128f3eb8` | `c-contra` | https://search.fixture.invalid/?q=draft |
| `2026-10-02T11:00:00Z` | — | `2026-10-02T11:00:00Z` | `snap-oct` | `src-press-oct` | `secondary` | `secondary_quotation` | `available` | 200 | no | `grp-daae792611fce4a1bbba2597` | `c-contra` | https://press-oct.fixture.invalid/draft |
| `2026-10-02T11:05:00Z` | — | `2026-10-02T11:05:00Z` | `snap-nov` | `src-critique-nov` | `secondary` | `secondary_quotation` | `available` | 200 | no | `grp-61b251ac2c5c82f9ce55a4e2` | `c-contra` | https://critique.fixture.invalid/draft |
| `2026-10-02T12:00:00Z` | — | `2026-10-02T12:00:00Z` | `snap-thin` | `src-blog` | `secondary` | `secondary_quotation` | `available` | 200 | no | `grp-c953703f789c28e9b44f9447` | `c-thin` | https://aurora.fixture.invalid/announcements/2026-09-20-roadmap |

## Report-level Source Relations

### Explicit I1 relations

- `auto-origin-ef57c34af97a86461badd1f54e09150f935a37996d351cb99ffd91d2da1ecd92`: `snap-repost` —`same_source_group` (`same_entity`)→ `snap-quote-b` — auto-derived same-origin star (canonical_url or content_sha256)
- `rel-nov-oct`: `snap-nov` —`contradicts` (`independent`)→ `snap-oct` — Conflicting activation dates
- `rel-qb-qc`: `snap-quote-b` —`corroborates` (`independent`)→ `snap-quote-c` — Independent outlets

### Effective I1 relations (including I4 same-origin stars)

- `auto-origin-ef57c34af97a86461badd1f54e09150f935a37996d351cb99ffd91d2da1ecd92`: `snap-repost` —`same_source_group` (`same_entity`)→ `snap-quote-b` — auto-derived same-origin star (canonical_url or content_sha256)
- `rel-nov-oct`: `snap-nov` —`contradicts` (`independent`)→ `snap-oct` — Conflicting activation dates
- `rel-qb-qc`: `snap-quote-b` —`corroborates` (`independent`)→ `snap-quote-c` — Independent outlets

### I4 pairwise classifications

- `snap-repost` → `snap-quote-b`: `syndicated_copy` / `same_entity` → `same_source_group` (content_sha256_match)

## Unknowns Register

- `c-contra` — **`unresolved_contradiction`:** Cited sources contradict each other (contradicting groups: grp-61b251ac2c5c82f9ce55a4e2; contradicts relations: rel-nov-oct). Recovery failures: live:http_404_not_found (deleted HTTP 404); official_mirror:no_candidate (not_found); archive:no_candidate (not_found). (evidence: `ev-c-contra-index_cache-fx-idx`, `ev-c-contra-secondary_quote-fx-nov`, `ev-c-contra-secondary_quote-fx-oct`)
- `c-contra` — **`unknown_relation`:** Origin groups grp-a3124ce3d135ad31128f3eb8 have unknown independence/lineage relative to the anchor and are excluded from independent_group_count. (evidence: `ev-c-contra-index_cache-fx-idx`)
- `c-empty` — **`no_evidence`:** No evidence items are attached to this claim.
- `c-empty` — **`unresolved_source`:** Source could not be recovered to a verifiable captured original. Recovery failures: live:no_candidate (not_found); official_mirror:no_candidate (not_found); index_cache:no_candidate (not_found); archive:no_candidate (not_found); secondary_quote:no_candidate (not_found); inference:no_inference_available (not_found); unresolved:no_source_found (not_found).
- `c-infer` — **`no_captured_source`:** No linked captured-source evidence (E1+); only E0 inference/markers or unlinked items. Recovery failures: live:http_404_not_found (deleted HTTP 404); official_mirror:no_candidate (not_found); index_cache:no_candidate (not_found); archive:no_candidate (not_found); secondary_quote:no_candidate (not_found). (evidence: `ev-c-infer-inference`)
- `c-thin` — **`insufficient_evidence`:** Only E1 linked sourced evidence is available; E2 requires >=2 independent non-contradicting origin groups and E3/E4 requires a primary source or reproduced artifact. Recovery failures: live:no_candidate (not_found); official_mirror:no_candidate (not_found); index_cache:no_candidate (not_found); archive:no_candidate (not_found). (evidence: `ev-c-thin-secondary_quote-fx-thin`)

## Artifact Digests

- `sha256:437748479b0872dab2b422d2385a7e9c8423ec941a3aaf8a9f8bbb94636030db`
