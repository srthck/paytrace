# PayTrace Global

**A payment data pipeline whose data-quality claims are measured against
injected ground truth instead of asserted.**

Most data pipelines report what they *noticed*: "1,055 messages processed, 71
quarantined, 176 repairs applied". None of them can tell you what they
**missed** — and a quality layer's failures are, by definition, the things it
did not report. PayTrace closes that gap by building the one condition under
which recall is computable: a dataset whose defects are known in advance.

A seeded fault injector corrupts synthetic UPI and ISO 20022 payment messages
and writes a ground-truth manifest. The pipeline never reads it. Scoring is
blind.

```
Deterministic defect detection   precision 1.0   recall 1.0   F1 1.0   (0 FP, 0 FN)
Disposition accuracy             1.00 across all 1,055 messages
Screening recall                 1.00 including Cyrillic homoglyph evasion
Statistical outlier recall       0.857 — reported without precision, by design
```

Those numbers mean something specific and narrower than they look.
[Read what they do not mean](docs/QUALITY_BENCHMARK.md#what-these-numbers-do-not-mean)
before quoting them.

---

## Run everything

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

paytrace run-all
start output\dashboard\index.html
```

One command. All ten mandatory data-engineering stages. **No database server, no
container, no credentials, no Power BI licence.** Finishes in about 20 seconds
and writes every artefact a reviewer needs.

```
  [ 1/10] Data ingestion             1055 messages, {'ISO20022': 113, 'UPI': 942}, 305,421 bytes
  [ 2/10] Data profiling             36 defect classes, 315 instances -> profile.json
  [ 3/10] Data cleaning              176 repairs on 121 records, 71 unrecoverable
  [ 4/10] Data transformation        10 transformations, 929 fact rows
  [ 5/10] Data storage               5,109 rows across 12 tables; replay idempotent=True
  [ 6/10] Database justification     exact-decimal + ACID upsert
  [ 7/10] Schema design              12 tables, 11 gold views
         scorecard                   detection exact=True (P=1.0, R=1.0), disposition=1.0, screening=1.0
  [ 8/10] BI dashboard               7 pages, self-contained, 82 KiB
  [ 9/10] Architecture + lineage     24 dataset edges, 12 column mappings
  [10/10] Distributed processing     justified as unnecessary (measured)
```

Start at **[the evidence map](docs/00_EVIDENCE_MAP.md)** — every requirement
mapped to its document, its code and the artefact that proves it ran.
For the coursework-style narrative report, start at
**[the project report](docs/PROJECT_REPORT.md)**.

---

## The ten mandatory requirements

| # | Requirement | Document | Evidence it ran |
|---|---|---|---|
| 1 | Data ingestion | [01](docs/01_DATA_INGESTION.md) | 1,055 messages, two rails, SHA-256 on arrival |
| 2 | Data profiling | [02](docs/02_DATA_PROFILING.md) | `profile.json` — missing values, duplicates, outliers, format families, Benford, timeliness |
| 3 | Data cleaning | [03](docs/03_DATA_CLEANING.md) | `cleaning_report.json` — before/after with per-cell provenance |
| 4 | Data transformation | [04](docs/04_DATA_TRANSFORMATION.md) | 10 named transformations, star schema |
| 5 | Data storage | [05](docs/05_DATA_STORAGE.md) | `paytrace.sqlite` — 12 tables, 11 views, constraints enforced |
| 6 | Database justification | [06](docs/06_DATABASE_JUSTIFICATION.md) | Requirements derived from the workload; 7 candidates; falsifying conditions |
| 7 | Schema design | [07](docs/07_SCHEMA_DESIGN.md) | Layered model + ERD with cardinalities + star schema |
| 8 | BI dashboard | [08](docs/08_BI_DASHBOARD.md) | `dashboard/index.html` — 7 pages, zero dependencies |
| 9 | Architecture diagram | [09](docs/09_ARCHITECTURE.md) | `lineage.json` — OpenLineage event + column-level map |
| 10 | Distributed processing | [10](docs/10_DISTRIBUTED_PROCESSING.md) | `benchmark.json` — measured COST experiment |

---

## What makes it worth a second look

### Quality is measured, not asserted

40 named defect classes in one registry shared by the injector, the profiler and
the cleaner. Ground truth is validated in both directions — the manifest never
claims an absent defect, and the data never hides a labelled one — so a
scorecard failure is attributable to the detector rather than the labels.
**[Quality benchmark →](docs/QUALITY_BENCHMARK.md)**

### Cleaning that refuses the dangerous repairs

176 repairs applied across 121 records, each carrying its rule id and before/after
values. The more interesting half is the repairs deliberately **not** implemented:
imputing a missing amount, defaulting a timestamp to ingest time, "fixing" a
malformed account handle. In payments a wrong value is more expensive than a
missing one. **[Data cleaning →](docs/03_DATA_CLEANING.md)**

### Homoglyph sanctions evasion, caught and measured

A Cyrillic `а` substituted into a party name is invisible to a reviewer and
scores **0.00** on byte equality. Measured recall: **1.00**. The confusable fold
lives only in the screening comparator — folding it in the stored record would
merge two genuinely distinct parties, which is its own failure mode.
**[Screening methodology →](docs/SCREENING_METHODOLOGY.md)**

### Exact money, in a database with no decimal type

SQLite has no `NUMERIC`. Every amount is stored twice — exact decimal as `TEXT`,
exact minor units as `INTEGER` — and every `SUM()` runs on the integer. The
minor-unit exponent comes from the currency, because JPY has none and KWD has
three. **[Database justification →](docs/06_DATABASE_JUSTIFICATION.md)**

### A dashboard that actually runs

Seven pages, inline SVG, no CDN, no framework, light and dark themes, works from
the filesystem. One page reports *how much the other six can be trusted*.
**[BI dashboard →](docs/08_BI_DASHBOARD.md)**

### "Do we need Spark?" answered with a number

The COST metric (McSherry et al., HotOS XV 2015) asks what configuration
outperforms a single thread. Measured answer on this workload: **none**. A
2-worker pool runs at 0.41× single-thread speed, 8 workers at 0.26×. A cluster
would be strictly worse, since the measurement already grants shared memory and
no serialisation. **[Distributed processing →](docs/10_DISTRIBUTED_PROCESSING.md)**

---

## Measured results

Batch `--count 1000 --seed 20261101`: 1,055 messages (942 UPI JSON, 113 ISO
20022 XML, including 55 redeliveries).

| | |
|---|---|
| Dispositions | 929 accepted · 71 quarantined · 40 exact redeliveries · 15 conflicts |
| Dimension conformance | completeness 98.2% · uniqueness 94.8% · validity 95.4% · consistency 88.3% · accuracy 99.2% · timeliness 99.7% |
| Records fully conforming | 76.7% |
| Benford first-digit MAD | 0.004873 — close conformity |
| Screening | 13 candidates from 1,858 parties; 93.3% pair reduction; 0 false positives |
| Warehouse | 5,109 rows, 12 tables, 11 views; replay changed nothing |
| Throughput | 1,500–2,200 msg/s, flat across a 12× range in batch size |
| Tests | **200 passed, 2 skipped** (PostgreSQL, safety-gated) |

Dimension scores are reported separately and **never averaged**: a batch that is
98% complete and 88% consistent is not "93% good", because the two imply
different remedies.

---

## Scope — read this before quoting anything

All data is synthetic. The ISO 20022 profile is a constrained demonstration
schema, **not** a CHAPS or CBPR+ conformance artefact. Screening is candidate
generation for human review, never an automated compliance decision. Party
tokens are keyed pseudonyms, not production cryptography. The cross-currency
measure uses pinned illustrative rates and is not a valuation. Performance
figures are single-machine batch medians, not p95 latency or a capacity claim.
There is no encryption, key management, authentication or bank connectivity.

The deepest limitation, stated plainly: the fault injector and the detectors were
written by the same author, so **a defect neither models is absent from both**.
Two tests rule out mislabelling; nothing rules out a shared blind spot. That is
why "profile a real feed and extend the taxonomy" is the top-ranked piece of
future work.

**[Full limitations →](docs/LIMITATIONS_AND_FUTURE_WORK.md)**

---

## Commands

```powershell
paytrace run-all                      # all ten stages, every artefact
paytrace generate --count 5000 --seed 7   # labelled batch with injected defects
paytrace profile --input data/generated   # raw profile, before cleaning
paytrace run --input data/samples         # pipeline only
paytrace defects                      # the 40-class taxonomy, generated from code

py -m pytest -q                       # 202 collected: 200 pass, 2 gated
py scripts/benchmark.py --repeats 7   # performance, COST, blocking
.\scripts\verify.ps1                  # everything, including PostgreSQL if configured
```

PostgreSQL is the production target and is implemented
([setup](docs/POSTGRESQL_SETUP.md)); it is not live-verified in this environment
because no test database was authorised, and a skip is reported as a skip.

## Layout

```
src/paytrace/
  defects.py      40-class taxonomy — the shared vocabulary
  generators.py   seeded fault injection + ground-truth manifest
  ingestion.py    read, hash on arrival, lenient parse
  cleaning.py     deterministic detection + 16 repair rules with provenance
  profiling.py    six DAMA dimensions, robust outliers, Benford
  validation.py   closed-world contract, secure XSD, canonicalisation
  pipeline.py     stage orchestration and disposition
  transform.py    T01-T10, star schema
  screening.py    trigram blocking + confusable folding
  warehouse.py    SQLite warehouse, idempotent writes
  storage.py      PostgreSQL repository
  evaluation.py   blind scoring against ground truth
  dashboard.py    self-contained HTML BI
  lineage.py      OpenLineage event + column-level lineage
  cli.py          paytrace run-all
sql/              PostgreSQL + SQLite DDL, gold views
tests/            202 tests
docs/             numbered 01-10 by mandatory requirement, plus methodology
```

## Requirements

Python 3.11+. Runtime: `lxml`, `pandas`, `pydantic`. Dev: `pytest`. Optional:
`psycopg` for PostgreSQL. Nothing else — the dashboard, the warehouse and the
benchmark all use the standard library.
