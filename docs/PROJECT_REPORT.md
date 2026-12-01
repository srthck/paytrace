# PayTrace Global — project report

## Project summary

PayTrace is an end-to-end data-engineering demonstration for a fictional
payments analytics team. It ingests generated UPI-shaped JSON and ISO 20022
`pacs.008`-shaped XML messages, profiles and cleans them, transforms accepted
payments into analytical tables, stores the results in a relational warehouse,
and presents findings in an offline dashboard. Its distinguishing feature is a
blind quality scorecard: seeded defects have a separate ground-truth manifest
that the pipeline does not ingest.

## Problem statement

Payment operations teams receive messages with missing fields, inconsistent formats, duplicate deliveries, and invalid values.
Without a repeatable pipeline, analysts cannot reliably distinguish repairable records from records that need quarantine or review.
This project models that problem with realistic, seeded UPI-shaped JSON and ISO 20022-shaped XML payment messages.
It asks whether a batch pipeline can ingest, profile, clean, validate, transform, and persist the messages reproducibly.
The resulting reports help an operations analyst inspect data quality, payment volumes, duplicate/conflict rates, and screening candidates.
The demonstration supports decisions about data repair, quarantine, reconciliation follow-up, and whether the workload justifies distributed processing.

## Objectives and business questions

- Automate ingestion of two message formats and preserve the original payloads.
- Measure completeness, uniqueness, validity, consistency, accuracy, and timeliness before cleaning.
- Repair only defects with deterministic, safe rules; quarantine records that cannot be trusted.
- Produce an idempotent relational store and an analytical star schema.
- Present batch quality, payment activity, and human-review screening candidates in a dashboard.
- Measure detector behaviour against known injected defects, and report the limits of that measurement.

The dashboard answers: What arrived and what was accepted? Which defects were
found and repaired? How many duplicates, conflicts, and quarantine records were
there? What payment activity and screening candidates should an analyst review?
Should this measured batch workload use distributed processing?

## Dataset and provenance

The dataset is **project-generated synthetic data**, not a downloaded public
dataset and not real customer or payment data. `src/paytrace/generators.py`
creates deterministic UPI-shaped JSON and constrained ISO 20022
`pacs.008`-shaped XML from a seed, injects known defects, and writes a separate
ground-truth manifest. The default demonstration uses 1,000 primary messages
plus 55 replay/conflict deliveries (1,055 received files total). Small fixtures
in `data/samples/` support tests. The manifest is reserved from ingestion and is
used only by evaluation.

The generated records model realistic engineering conditions, but they do not
establish real-world defect prevalence, ISO 20022 scheme conformance, payment
settlement, or screening effectiveness. If the instructor requires an externally
published dataset rather than a realistic generated one, obtain approval and
replace or supplement this source before submission. Never represent the
synthetic records as public, observed, or production data.

## Architecture and implementation

The architecture is a local batch pipeline: scripted source → raw ingestion and
profiling → cleaning and validation → canonical records and transformations →
relational warehouse → gold views → HTML dashboard. The independent evaluator
compares pipeline outputs with the ground-truth manifest. The full data-flow and
column-lineage diagrams are in [09_ARCHITECTURE.md](09_ARCHITECTURE.md).

| Stage | Implementation and evidence |
|---|---|
| Ingestion | JSON/XML file readers, arrival-byte hashes, source inventory; [01_DATA_INGESTION.md](01_DATA_INGESTION.md) |
| Quality assessment | Six quality dimensions, missing values, duplicates, outliers, and format/defect profiles; `output/profile.json` |
| Cleaning and validation | Deterministic repairs with provenance, contract/XSD/business checks, and quarantine; `output/cleaning_report.json` |
| Transformation | Named T01–T10 transformations and a star schema; [04_DATA_TRANSFORMATION.md](04_DATA_TRANSFORMATION.md) |
| Storage | Constraint-enforced SQLite warehouse for reproducible local runs; PostgreSQL writer and setup documented separately; [05_DATA_STORAGE.md](05_DATA_STORAGE.md) |
| BI | Seven-page, self-contained HTML dashboard built from warehouse views; [08_BI_DASHBOARD.md](08_BI_DASHBOARD.md) |
| Scale decision | Single-machine benchmark and COST experiment; distributed processing is not justified for the measured workload; [10_DISTRIBUTED_PROCESSING.md](10_DISTRIBUTED_PROCESSING.md) |

### Technology choices

- **Python** orchestrates file ingestion, quality rules, transformations, and
  reproducible CLI execution.
- **Pandas** supports tabular profiling and transformation work; **Pydantic**
  defines and validates canonical data contracts; **lxml** parses and validates
  the constrained XML demonstration format.
- **SQLite** is the zero-install relational warehouse used for the reproducible
  run. **PostgreSQL** is an implemented production-oriented alternative, but
  its integration suite requires an explicitly configured disposable test DB.
- **Inline HTML/SVG** provides the tested offline dashboard without a BI-server
  dependency. A `.pbix` is not included.
- **Pytest** checks transformations, contracts, data-quality scoring, storage,
  dashboard output, and lineage.

The relational design is justified by transactional writes, constraints,
idempotent upserts, and SQL-based reporting. The schema and alternatives are
discussed in [06_DATABASE_JUSTIFICATION.md](06_DATABASE_JUSTIFICATION.md) and
[07_SCHEMA_DESIGN.md](07_SCHEMA_DESIGN.md).

## Results

The recorded default batch contains 1,055 deliveries: 929 accepted, 71
quarantined, 40 exact duplicate deliveries, and 15 conflicting deliveries.
Cleaning applied 176 repairs across 121 records. The SQLite warehouse contains
the transformed data and is tested for idempotent replay. On the specified
synthetic taxonomy, the recorded deterministic detection score is precision
1.00 and recall 1.00; this is not a claim of 100% real-world data quality. The
statistical outlier recall is recorded separately as 0.857. The dashboard
surfaces these results and explicitly labels the data as synthetic.

See [DATA_QUALITY_REPORT.md](DATA_QUALITY_REPORT.md) for the full metrics,
denominators, and caveats. Re-run the pipeline before presenting so the
artefacts correspond to the code and environment being submitted.

## Challenges and how they were addressed

- **Mixed-format and malformed inputs:** separate JSON/XML parsing, bounded
  payload sizes, defensive XML parser configuration, and tests for hostile
  documents.
- **Safe versus unsafe cleaning:** deterministic repairs carry provenance;
  ambiguous or financially unsafe values are quarantined rather than guessed.
- **Duplicate versus conflict handling:** stable identity and payload hashes
  distinguish exact redeliveries from same-identity, changed-payload records.
- **Exact monetary aggregation:** SQLite stores exact decimal text and integer
  minor units, with currency-specific exponents; aggregation uses minor units.
- **Quality claims that cannot measure missed defects:** seeded defect
  injection and a separately evaluated manifest make recall measurable for the
  enumerated taxonomy, while the shared-blind-spot limitation is disclosed.
- **Choosing distributed processing:** measured local scaling and worker
  overhead showed no benefit for this workload; the choice is conditional and
  has explicit trigger conditions.

## Limitations

All records and reference lists are synthetic. The ISO profile is a constrained
demonstration schema, not a certified scheme profile. Screening creates
candidates for human review and makes no compliance decision. The quality
scorecard cannot measure defect classes absent from its authored taxonomy.
PostgreSQL integration tests are not verified unless run against a dedicated
test database; a Power BI `.pbix` is not provided. The system is a coursework
batch demonstration, not a production payment service. See
[LIMITATIONS_AND_FUTURE_WORK.md](LIMITATIONS_AND_FUTURE_WORK.md).

## Reproduction

From the project root in PowerShell:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
py -m pytest -q
paytrace run-all --count 1000 --seed 20261101
start output\dashboard\index.html
```

The run writes the profile, cleaning report, pipeline report, scorecard, lineage,
SQLite warehouse, and dashboard under `output/`. See
[TESTING_AND_VERIFICATION.md](TESTING_AND_VERIFICATION.md) for verification
details and the optional PostgreSQL integration test.

## References and AI-use disclosure

- The dataset provenance is the project's own seeded generator:
  `src/paytrace/generators.py`; no third-party dataset or external code is
  embedded as input data.
- The distributed-processing discussion cites McSherry, Isard, and Murray,
  ["Scalability! But at what COST?"](https://usenix.org/conference/hotos15/workshop-program/presentation/mcsherry),
  HotOS XV (2015); see [10_DISTRIBUTED_PROCESSING.md](10_DISTRIBUTED_PROCESSING.md).
- The ingestion document lists references for its ISO 20022/UPI context figures.
  Those figures provide context only and are not measurements of this project.
- AI assistance was used for requirement review, documentation drafting, and
  implementation support. The project author remains responsible for reviewing
  the work, understanding the code, and following the institution's disclosure
  policy. Adapt this statement to match the actual work and required policy
  before submission.
