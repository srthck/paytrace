# Evidence map

Written for: anyone who needs to verify that each mandatory requirement is met,
without reading the whole repository.

Every row names the document, the code that implements it, the generated
artefact that proves it ran, and the command that regenerates that artefact.
One command produces all of them:

```powershell
paytrace run-all
```

## The ten mandatory requirements

| # | Requirement | Document | Implementation | Generated evidence |
|---|---|---|---|---|
| 1 | **Data ingestion** from a scripted or defined source | [01_DATA_INGESTION.md](01_DATA_INGESTION.md) | `src/paytrace/ingestion.py`, `src/paytrace/generators.py` | `pipeline_report.json` → `source_inventory`; `data/generated/` |
| 2 | **Data profiling** — missing values, duplicates, outliers, inconsistent formats | [02_DATA_PROFILING.md](02_DATA_PROFILING.md) | `src/paytrace/profiling.py`, `src/paytrace/defects.py` | `profile.json`; dashboard → *Raw profiling* |
| 3 | **Data cleaning** — what was wrong, what improved | [03_DATA_CLEANING.md](03_DATA_CLEANING.md) | `src/paytrace/cleaning.py` | `cleaning_report.json`; dashboard → *Data quality* |
| 4 | **Data transformation** | [04_DATA_TRANSFORMATION.md](04_DATA_TRANSFORMATION.md) | `src/paytrace/transform.py` | `pipeline_report.json` → `star_schema` |
| 5 | **Data storage** in a database | [05_DATA_STORAGE.md](05_DATA_STORAGE.md) | `src/paytrace/warehouse.py`, `sql/sqlite/010_warehouse.sql`, `src/paytrace/storage.py`, `sql/001_*.sql` | `paytrace.sqlite` — 12 tables, 11 views, 5,109 rows |
| 6 | **Database justification** | [06_DATABASE_JUSTIFICATION.md](06_DATABASE_JUSTIFICATION.md) | — (reasoned, with tests cited) | Decision matrix over 7 candidates + falsifying conditions |
| 7 | **ER / schema diagram** | [07_SCHEMA_DESIGN.md](07_SCHEMA_DESIGN.md) | `sql/sqlite/010_warehouse.sql` | 3 diagrams; `pipeline_report.json` → `warehouse.row_counts` |
| 8 | **BI dashboard** | [08_BI_DASHBOARD.md](08_BI_DASHBOARD.md) | `src/paytrace/dashboard.py` | `dashboard/index.html` — 7 pages, self-contained |
| 9 | **Architecture / data-flow diagram** | [09_ARCHITECTURE.md](09_ARCHITECTURE.md) | `src/paytrace/lineage.py` | `lineage.json` — 24 dataset edges, 12 column mappings |
| 10 | **Why distributed processing is unnecessary** | [10_DISTRIBUTED_PROCESSING.md](10_DISTRIBUTED_PROCESSING.md) | `scripts/benchmark.py` | `benchmark.json` → `cost_experiment` |

## The claim that goes beyond the requirements

| Claim | Document | Implementation | Generated evidence |
|---|---|---|---|
| Data quality is **measured against ground truth**, not asserted | [QUALITY_BENCHMARK.md](QUALITY_BENCHMARK.md) | `src/paytrace/evaluation.py`, `src/paytrace/generators.py` | `quality_scorecard.json` / `.md`; dashboard → *Quality scorecard* |

## Headline measured results

Batch: `--count 1000 --seed 20261101` — 1,055 messages, 942 UPI JSON and 113
ISO 20022 XML, including 55 redeliveries.

| Measurement | Result |
|---|---|
| Deterministic defect detection | precision **1.0**, recall **1.0**, F1 **1.0** — 0 false positives, 0 false negatives |
| Disposition accuracy | **1.00** — all 1,055 messages |
| Screening recall | **1.00** — across exact, alias, typo and homoglyph variants |
| Statistical outlier recall | **0.857** (6 of 7) — reported without precision, by design |
| Replay idempotency | **no row changed** on a second identical write |
| Records repaired / repairs applied | **121** / **176** |
| Quarantined with a field-scoped reason | **71** (6.7%) |
| Benford first-digit MAD | **0.004873** — close conformity |
| Screening blocking | **93.3%** fewer pairs, **9.6× faster**, identical output |
| COST of parallelising | **unbounded** — no process-pool configuration beat one thread |
| Test suite | **200 passed, 2 skipped** (PostgreSQL integration, safety-gated) |

## Where to look first

If you have five minutes:

1. `output/dashboard/index.html` → **Quality scorecard** page. It reports how
   much the rest of the dashboard can be trusted.
2. [QUALITY_BENCHMARK.md](QUALITY_BENCHMARK.md) — why those numbers mean
   something, and what they do not cover.
3. [06_DATABASE_JUSTIFICATION.md](06_DATABASE_JUSTIFICATION.md) — the
   requirement most often answered with a platitude, answered from the workload.
4. [10_DISTRIBUTED_PROCESSING.md](10_DISTRIBUTED_PROCESSING.md) — the other one,
   answered with a measurement.

## Supporting documents

| Document | Covers |
|---|---|
| [PROJECT_REPORT.md](PROJECT_REPORT.md) | Coursework report: problem statement, objectives, dataset provenance, design, results, challenges, limits and references |
| [QUALITY_BENCHMARK.md](QUALITY_BENCHMARK.md) | The ground-truth method, the scorecard, and its limits |
| [DATA_QUALITY_REPORT.md](DATA_QUALITY_REPORT.md) | Generated per-run quality figures by dimension |
| [RECONCILIATION_METHODOLOGY.md](RECONCILIATION_METHODOLOGY.md) | Grain, status semantics, the two independent derivations |
| [SCREENING_METHODOLOGY.md](SCREENING_METHODOLOGY.md) | Blocking, confusable folding, measured recall by variant |
| [data_dictionary.md](data_dictionary.md) | Every field, its grain, and its limits |
| [PERFORMANCE_BENCHMARK.md](PERFORMANCE_BENCHMARK.md) | Method, stage breakdown, scaling curve, two measurement pitfalls |
| [TESTING_AND_VERIFICATION.md](TESTING_AND_VERIFICATION.md) | What is tested and why; the bugs the tests found |
| [LIMITATIONS_AND_FUTURE_WORK.md](LIMITATIONS_AND_FUTURE_WORK.md) | **Read before the claims.** Scope limits and ranked future work |
| [IMPLEMENTATION_GAP_AUDIT.md](IMPLEMENTATION_GAP_AUDIT.md) | Requirement-by-requirement status |
| [FINAL_COMPLETION_REPORT.md](FINAL_COMPLETION_REPORT.md) | Verification evidence and submission checklist |
| [presentation.md](presentation.md) | Viva structure, defensible claims, likely questions |
| [POSTGRESQL_SETUP.md](POSTGRESQL_SETUP.md) | Running against the production engine |
| [powerbi.md](powerbi.md) | Power BI quick reference |

## Generated artefacts

Everything below is produced by `paytrace run-all` and none of it is
hand-maintained:

```
output/
  profile.json                      raw-data profile, taken before cleaning
  cleaning_report.json              before / repaired / after, with worked examples
  pipeline_report.json              dispositions, reconciliation, star schema, warehouse
  quality_scorecard.json            blind scores against ground truth
  quality_scorecard.md              the same, as a Markdown table
  screening_threshold_sweep.json    precision/recall/F1/F2 across thresholds
  gold_snapshot.json                every gold view, as read
  lineage.json                      OpenLineage RunEvent + column-level lineage
  benchmark.json                    stage breakdown, scaling, COST, blocking
  run_all_summary.json              the ten stages with their evidence lines
  paytrace.sqlite                   the warehouse itself
  dashboard/index.html              the dashboard
data/generated/
  _manifest.json                    ground truth — never read by the pipeline
```

## Reproducing everything

```powershell
pip install -e ".[dev]"
py -m pytest -q                  # 200 passed, 2 skipped
paytrace run-all                 # all ten stages, every artefact
py scripts/benchmark.py          # performance and COST
start output\dashboard\index.html
```

The same seed produces byte-identical input on any machine, so the scores are
re-derivable rather than merely reported. The manifest SHA-256 and the batch
content fingerprint appear on the dashboard and in `lineage.json`, so a mismatch
is detectable.
