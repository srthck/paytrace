# Completion report

Date: 29 November 2026. Basis: repository contents, the test and pipeline runs
completed on this date, plus the benchmark run recorded in `output/`.

## Verdict

**All ten mandatory data-engineering requirements are implemented and
demonstrable from a single command.** Two carry an externally blocked gap, both
disclosed rather than worked around:

- a dedicated PostgreSQL test database (`PAYTRACE_POSTGRES_TEST_URL` unset), and
- Power BI Desktop, for a `.pbix` artefact.

Neither blocks the corresponding requirement. Storage is demonstrated by a real,
constraint-enforced SQLite warehouse; the dashboard is demonstrated by a working
seven-page HTML report. In both cases the PostgreSQL and Power BI paths are
implemented and documented, and their status is stated as what it is.

## What makes this project different from a working pipeline

A working pipeline asserts its data quality. This one measures it.

A seeded fault injector writes a ground-truth manifest recording every defect it
injected, which disposition each message should reach, and which parties should
raise a screening candidate. The profiler, cleaner, pipeline and screener never
read that manifest — it is excluded from ingestion by name and a test asserts
it. Scoring is therefore blind:

| Measurement | Result | Scope |
|---|---|---|
| Deterministic defect detection | **precision 1.0, recall 1.0, F1 1.0** — 0 FP, 0 FN | 35 classes present in the batch, across 3 seeds |
| Disposition accuracy | **1.00** | all 1,055 messages |
| Screening recall | **1.00** | exact, alias, typo and homoglyph variants |
| Statistical outlier recall | **0.857** (6 of 7) | reported separately, with precision deliberately omitted |

Read 1.0 narrowly: these are *rule-decidable* classes, so exact agreement is the
correct target and anything less is a bug rather than an acceptable error rate.
The limit that matters is different and is stated in
[limitations](LIMITATIONS_AND_FUTURE_WORK.md): the injector and the detector were
written by the same author, so a defect neither models is absent from both. Two
tests rule out mislabelling; nothing rules out a shared blind spot.

## Verification evidence

| Check | Result |
|---|---|
| `py -m pytest -q` | **PASS** — 200 passed, 2 skipped |
| `py -m compileall -q src tests` | **PASS** |
| `paytrace run-all` — all ten stages | **PASS** — every artefact written |
| Measured quality scorecard | **PASS** — detection exact, disposition accuracy 1.00 |
| Idempotent replay | **PASS** — second identical write changed no row |
| SQL versus Python reconciliation | **PASS** — equal to the last digit |
| XML security (XXE, billion-laughs) | **PASS** |
| Dashboard offline, 7 pages, escaped | **PASS** — 7 tests |
| Benchmark suite | **PASS** — stage breakdown, scaling curve, COST and blocking experiments |
| PostgreSQL integration | **SKIP** — test URL unset; no credentials guessed |
| Power BI `.pbix` | **NOT IMPLEMENTED** — Desktop unavailable; not claimed |

A skip is reported as a skip. Nothing here is marked verified on the strength of
one.

## Things the measurement found that would otherwise have shipped

This is the strongest argument for building the harness, so it is recorded
rather than quietly fixed.

| Defect | How it would have presented | Found by |
|---|---|---|
| Uncaught `XMLSchemaValidateError` on a document with unresolved entity references | One hostile message aborting an entire batch — an availability bug reachable from untrusted input | the XXE test |
| Replays sorting *before* their originals, so the original was classified as the duplicate | Correct first-seen logic, inverted result; counts looked plausible | the disposition confusion matrix |
| Uniqueness dimension reading 100% conforming on a batch containing 55 duplicates | A flattering, wrong quality score | reading the generated profile |
| Screening recall hole when a legal suffix is itself corrupted (scored 0.79, should match) | A missed sanctions match | screening recall scored by variant |
| Non-deterministic match method on a score tie (set iteration order) | Irreproducible output | a determinism test |
| `SequenceMatcher` rebuilt per comparison — 252,818 index builds | Screening dominating runtime at scale | profiling the scaling curve |
| Benchmark attributing antivirus scanning of freshly written files to the pipeline | Throughput understated 27×, apparently super-linear | the scaling curve not being linear |

The last two are worth noting as a pair: measuring honestly exposed both a real
inefficiency in the code *and* a bug in the measurement itself.

## Scope and limits, stated plainly

All data is synthetic. The ISO 20022 profile is a constrained demonstration
schema, not a CHAPS or CBPR+ conformance artefact. Screening is candidate
generation for human review, never an automated compliance decision. Party
tokens are keyed pseudonyms, not production cryptography. Payload hashes support
integrity comparison, not non-repudiation. The cross-currency measure uses pinned
illustrative rates and is not a valuation. Performance figures are single-machine
batch medians, not p95 latency or a capacity claim. There is no encryption, key
management, authentication, bank connectivity or operational hardening.

Full list, including the limits on the quality scores themselves:
[limitations and future work](LIMITATIONS_AND_FUTURE_WORK.md).

## Submission checklist

1. Run `paytrace run-all` on the submission machine and keep `output/`.
2. Open `output/dashboard/index.html` and capture screenshots, starting with the
   **Quality scorecard** page.
3. If a PostgreSQL database is available, set `PAYTRACE_POSTGRES_TEST_URL` to a
   dedicated `*_test` database and run `.\scripts\verify.ps1` to convert the two
   skips into passes.
4. If the submission requires a `.pbix` specifically, build it in Power BI
   Desktop from the measures in [8. BI dashboard](08_BI_DASHBOARD.md).
5. Re-run `py scripts/benchmark.py` if the hardware differs materially from the
   figures in [performance benchmark](PERFORMANCE_BENCHMARK.md).
6. Add your institution's required AI-use disclosure — a template is in
   [limitations](LIMITATIONS_AND_FUTURE_WORK.md#ai-use-disclosure).

No secrets were requested, printed or committed, and no database authentication
settings were changed.

See also: [evidence map](00_EVIDENCE_MAP.md) ·
[project report](PROJECT_REPORT.md) ·
[implementation gap audit](IMPLEMENTATION_GAP_AUDIT.md) ·
[testing and verification](TESTING_AND_VERIFICATION.md)
