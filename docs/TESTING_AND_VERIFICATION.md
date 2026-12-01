# Testing and verification

## Run everything

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

py -m pytest -q          # 202 tests collected
.\scripts\verify.ps1     # tests + compile + sample pipeline + full run-all
```

Latest local run: **200 passed, 2 skipped** out of 202 collected. The two skips are the PostgreSQL
integration tests, which are safety-gated — see
[below](#the-two-skips-and-why-they-are-skips).

## What is tested, and why those things

The suite is organised around the claims the project makes, not around the
modules it contains. Each file exists to make a specific claim falsifiable.

| File | Tests | The claim it would break |
|---|---:|---|
| `test_evaluation.py` | 14 | **The central claim.** Defect detection is exact, every message reaches its expected disposition, and screening recalls every planted party — scored blind against ground truth, across three seeds. |
| `test_generators.py` | 14 | The measurement instrument is sound: deterministic, and its ground truth neither claims absent defects nor misses present ones. |
| `test_cleaning.py` | 55 | Every repair rule fires, produces the right value and records provenance; every non-repairable class quarantines instead of guessing. |
| `test_profiling.py` | 34 | The statistics are correct, not merely present — including that the Benford check can *fail*. |
| `test_transform_and_warehouse.py` | 24 | Money is exact, features cannot see the future, replay is idempotent, constraints fire. |
| `test_screening.py` | 19 | Blocking is exactness-preserving, homoglyph evasion is caught, ordinary names are not. |
| `test_validation.py` | 12 | Cleaning precedes validation; the XML parser resists XXE and billion-laughs; XSD errors map onto the taxonomy. |
| `test_dashboard_and_lineage.py` | 19 | The dashboard genuinely has no external dependencies; lineage names only real tables. |
| `test_pipeline.py` | 8 | Dispositions partition the batch and the arithmetic closes. |
| `test_storage.py` | 1 | A failed write rolls back and re-raises. |
| `test_postgres_integration.py` | 2 | *(gated)* SQL reconciliation matches Python against a real server. |

## The tests worth singling out

Most of the suite is ordinary. These five exist because they catch classes of
error that are easy to introduce and invisible in output.

**`test_deterministic_detection_is_exact`** requires precision and recall of
exactly 1.0 with zero false positives and zero false negatives, across three
seeds. This is stricter than a threshold on purpose: these detectors are rules,
not estimators, so a single error is a bug in the rules and should break the
build rather than degrade a score.

**`test_velocity_window_is_strictly_past_exclusive`** asserts the per-payer
counts over six events are `[0, 1, 2, 3, 4, 5]`. A naive implementation produces
`[1, 2, 3, 4, 5, 6]` — each event counting itself — which looks entirely
reasonable in a dashboard and silently leaks the present into a feature meant to
describe the past.

**`test_benford_rejects_a_uniform_sample`** feeds uniformly distributed amounts
and requires the conformity verdict to be *non-conformity*. Without it, a
Benford check that returned "conforms" for every input would pass every other
test in the file. A detector that cannot fail is not a detector.

**`test_blocking_does_not_change_the_result`** runs screening with and without
the trigram index and requires element-by-element identical candidates. Blocking
is an optimisation; if it changed the output it would be a recall bug wearing a
speedup's clothes.

**`test_every_labelled_defect_is_actually_present`** and its converse
`test_no_defect_is_present_without_being_labelled` validate the *ground truth
itself* against the detector over 1,200 messages. They are what make a scorecard
failure attributable: a false negative is a real detector gap, not a labelling
artefact.

## Three bugs the tests found

Worth recording because they are the kind that ship silently.

**An uncaught exception reachable from untrusted input.** The XXE test failed
with `lxml.etree.XMLSchemaValidateError` rather than a clean rejection. With
entity resolution disabled, a document carrying unresolved entity references
makes libxml2 *raise* instead of returning `False`. Uncaught, one hostile
message aborted the entire batch — an availability bug. Now caught and
classified as `MALFORMED_PAYLOAD`.

**Duplicate and original inverted.** The disposition confusion matrix showed 40
expected-accepted messages classified as duplicates and 40 expected-duplicates
classified as accepted. The pipeline's first-seen logic was correct; the
*filenames* sorted replays before their originals, because `-` precedes `.` in
ASCII. Fixed in the generator, guarded by
`test_redeliveries_sort_after_their_originals`.

**Uniqueness reported as 100% conforming on a batch full of duplicates.** The
profiler computed dimension scores before the pipeline had assigned duplicate
codes, which are only decidable after canonicalisation. The flattering number
was wrong. `test_uniqueness_dimension_reflects_the_planted_duplicates` now
requires it to be below 1.0.

## Performance claims are measured separately

```powershell
py scripts\benchmark.py --repeats 7 --sizes 1000 4000 12000
```

Measuring honestly exposed a **measurement** bug as well as a code one. The
first clean run reported 74.6 messages/second at 12,660 messages against ~2,000
at 1,055 — an apparent 27× super-linear collapse. Re-running the same batch took
7.9 seconds. The slow figure was first-touch filesystem cost on 12,660 freshly
written files, which on Windows includes on-access antivirus scanning. That is a
real cost, but it is a cost of *creating* the batch, not of processing it. The
benchmark now takes an untimed warm-up pass and says so in its own output.

The same profiling run found a genuine inefficiency: a `SequenceMatcher` was
being constructed per comparison, rebuilding `difflib`'s b-sequence index
252,818 times. Caching one matcher per reference string cut screening time
substantially with provably identical output.

Details and current figures: [performance benchmark](PERFORMANCE_BENCHMARK.md).

## The two skips, and why they are skips

```
2 skipped — Set PAYTRACE_POSTGRES_TEST_URL to a dedicated database ending in _test or test.
```

`tests/test_postgres_integration.py` applies the schema and migration, persists
the sample batch **twice**, compares SQL reconciliation against the Python
derivation, and queries persisted screening rows. Its teardown drops the three
project schemas, so it refuses to run unless the target database name ends in
`_test` or `test`.

That guard is a safety feature. No credentials were guessed and no server
authentication was changed in this environment. **A skip is reported as a skip,
never as a pass.** To run it:

```powershell
$env:PAYTRACE_POSTGRES_TEST_URL = "postgresql://user:password@localhost:5432/paytrace_test"
.\scripts\verify.ps1
```

## Verification classifications

| Classification | Items |
|---|---|
| **PASS** | 200 unit/integration tests; `compileall`; the full ten-stage `run-all`; the measured quality scorecard; the previously recorded benchmark suite |
| **SKIP** | PostgreSQL integration (2 tests) — dedicated test URL unset |
| **NOT IMPLEMENTED** | A Power BI `.pbix` artefact and screenshots. Power BI Desktop is unavailable here. The generated HTML dashboard covers the same design and is tested; the `.pbix` is not claimed. |

Nothing in this repository is reported as verified on the strength of a skip.

## Reproducing the published numbers

```powershell
paytrace run-all --count 1000 --seed 20261101
```

Writes `output/quality_scorecard.json`, `output/profile.json`,
`output/cleaning_report.json`, `output/pipeline_report.json`,
`output/lineage.json`, `output/paytrace.sqlite` and
`output/dashboard/index.html`. The same seed produces byte-identical input on
any machine, so the scores are re-derivable rather than merely reported. The
manifest SHA-256 and the batch content fingerprint are printed on the dashboard
and recorded in the lineage event, so a mismatch is detectable.

See also: [quality benchmark](QUALITY_BENCHMARK.md) ·
[limitations](LIMITATIONS_AND_FUTURE_WORK.md) ·
[PostgreSQL setup](POSTGRESQL_SETUP.md)
