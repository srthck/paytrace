# Implementation gap audit

Audit basis: repository contents and verification runs on 29 November 2026. This
workspace is not a Git repository, so commit history could not be inspected;
every status below is derived from the code, the test run and the generated
artefacts in `output/`.

## The ten mandatory requirements

| # | Requirement | Status | Evidence | Remaining work |
|---|---|---|---|---|
| 1 | Data ingestion from a scripted or defined source | **COMPLETE** | `src/paytrace/ingestion.py`, `generators.py`; 1,055 messages across two rails; [doc](01_DATA_INGESTION.md) | None |
| 2 | Data profiling: missing values, duplicates, outliers, inconsistent formats | **COMPLETE** | `src/paytrace/profiling.py`; `output/profile.json`; all four explicitly answered plus Benford and timeliness; [doc](02_DATA_PROFILING.md) | Extend the taxonomy from a real feed |
| 3 | Data cleaning with before/after evidence | **COMPLETE** | `src/paytrace/cleaning.py`; `output/cleaning_report.json`; 16 repair rules with per-cell provenance; [doc](03_DATA_CLEANING.md) | None |
| 4 | Data transformation | **COMPLETE** | `src/paytrace/transform.py`; 10 named transformations, star schema; [doc](04_DATA_TRANSFORMATION.md) | None |
| 5 | Store processed data in a database | **COMPLETE (SQLite) / PARTIAL (PostgreSQL)** | `sql/sqlite/010_warehouse.sql` runs with zero install, 5,109 rows, 12 tables, 11 views; PostgreSQL implemented but not live-verified here; [doc](05_DATA_STORAGE.md) | Provide `PAYTRACE_POSTGRES_TEST_URL` and run the integration suite |
| 6 | Database justification | **COMPLETE** | [doc](06_DATABASE_JUSTIFICATION.md) — requirements derived from the workload, seven candidates assessed, falsifying conditions stated | None |
| 7 | ER diagram or schema diagram | **COMPLETE** | [doc](07_SCHEMA_DESIGN.md) — layered model, ERD with cardinalities, star schema, constraint table | None |
| 8 | BI dashboard | **COMPLETE (HTML) / NOT IMPLEMENTED (.pbix)** | `output/dashboard/index.html`, 7 pages, self-contained, 7 tests; Power BI measures documented but no `.pbix` — Desktop unavailable; [doc](08_BI_DASHBOARD.md) | Build the `.pbix` in Power BI Desktop if the submission requires that specific artefact |
| 9 | Architecture or data-flow diagram | **COMPLETE** | [doc](09_ARCHITECTURE.md) — architecture, data flow by grain, column lineage, security posture; `output/lineage.json` | None |
| 10 | Explain why distributed processing is unnecessary | **COMPLETE** | [doc](10_DISTRIBUTED_PROCESSING.md) — answered with a measured COST experiment, not an assertion | Repeat on the submission machine if hardware differs materially |

**All ten mandatory requirements are covered by the implemented, reproducible
SQLite + HTML solution.** PostgreSQL integration testing and a Power BI `.pbix`
are optional implementation variants, not gaps in the stated coursework
requirements; their unverified/unavailable status is disclosed above. The
remaining submission checks that cannot be settled from this workspace are
instructor acceptance of generated synthetic data, team/topic registration,
presentation evidence, and GitHub contribution history.

## Engineering requirements beyond the ten points

| Requirement | Status | Evidence | Remaining work |
|---|---|---|---|
| Multi-format ingestion (JSON + XML) | COMPLETE | `pipeline.py`, both rails, both sample and generated batches | Add formats only if required |
| Structural and business validation | COMPLETE | `validation.py`; XSD errors mapped onto the defect taxonomy | Expand the profile only when a real one is pinned |
| Raw preservation and quarantine | COMPLETE | Bronze retains all 1,055 messages; 71 quarantined with field-scoped reasons | None |
| Canonical payment/event model | COMPLETE | `models.py`, `validation.py`; deterministic keys | None |
| Exact duplicate versus conflict separation | COMPLETE | 40 deduplicated, 15 isolated; both directions tested | None |
| Idempotent replay | COMPLETE | `verify_idempotency()` runs on every `run-all` and reports `idempotent: true` | None |
| Reconciliation, two independent derivations | COMPLETE | Python star schema versus SQL gold view, required to agree exactly | Third derivation available once PostgreSQL runs |
| Screening with measured recall | COMPLETE | Recall 1.00 across four evasion variants; 93.3% blocking reduction with identical output | Broader evasion coverage; real reference list |
| Ground-truth quality measurement | COMPLETE | `evaluation.py`; `output/quality_scorecard.json`; precision 1.0, recall 1.0, disposition accuracy 1.0 | Extend taxonomy from real data |
| Column-level lineage | COMPLETE | `lineage.py`; 12 column mappings, 24 dataset edges, OpenLineage-shaped event | Post to a collector if one exists |
| Automated tests | COMPLETE | 200 passed, 2 safety-gated skips (202 collected) | Configure the PostgreSQL URL |
| Performance measurement | COMPLETE | `scripts/benchmark.py`; stage breakdown, scaling curve, COST experiment, blocking experiment | Repeat on the submission machine |
| Security posture for untrusted input | COMPLETE | XXE, billion-laughs, oversized payload, closed-world contract, HTML escaping — all tested | Threat-model the operational surface if deployed |
| Kafka / Flink / Iceberg / dbt / ML | **NOT APPLICABLE** | Deferred with stated trigger conditions | Reconsider when a trigger condition is met |

## Current verification evidence

```text
200 passed, 2 skipped
```

The two skips require a URL ending in `_test` or `test`; the guard prevents
destructive schema cleanup against an unapproved database. No live PostgreSQL
result is claimed until that suite executes. See
[testing and verification](TESTING_AND_VERIFICATION.md).

## Remaining submission checks and optional extensions

1. **Confirm dataset acceptance with the instructor.** The source is realistic,
   project-generated synthetic data rather than a public dataset. If the
   instructor requires a published source, this is a project-scope change, not
   something to misrepresent in the report.
2. **Prepare the actual presentation and demo evidence.** The repository has a
   presentation/viva guide; capture screenshots or run the live demo, and
   register the team/topic as required by the course.
3. **Publish through the required GitHub workflow.** This workspace has no Git
   metadata, so commit history, remote publication, and team contributions
   cannot be verified here. Do not invent historical commits.
4. **Run PostgreSQL integration tests** only if a dedicated disposable test
   database is available. The SQLite implementation already satisfies the
   relational storage requirement.
5. **Create a `.pbix`** only if the instructor requires Power BI specifically.
   The functioning HTML dashboard satisfies the stated “or similar” option.

Real-feed defect taxonomy expansion and broader screening evasion coverage are
valuable research limitations, not prerequisites for the documented coursework
scope; see [limitations and future work](LIMITATIONS_AND_FUTURE_WORK.md).
