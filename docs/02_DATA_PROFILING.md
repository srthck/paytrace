# 2. Data profiling

> **Mandatory workflow point 2.** Examine the raw dataset for missing values,
> duplicate records, outliers and inconsistent formats.

All four are answered below with counts, plus two the requirement does not ask
for and a payment dataset needs: **distributional plausibility** and
**timeliness**.

Profiling runs on the **raw bytes, before validation and before cleaning**. That
ordering matters: a profile taken after cleaning measures the cleaner, not the
source, and the before/after evidence in [point 3](03_DATA_CLEANING.md) would be
meaningless.

Implementation: `src/paytrace/profiling.py`, `src/paytrace/cleaning.py`,
`src/paytrace/defects.py`. Output: `output/profile.json`, dashboard →
*Raw profiling*.

---

## The defect taxonomy

Every finding is expressed as a named class from one registry of **40 defect
classes** (`paytrace defects`). The fault injector, the profiler and the cleaner
all speak this vocabulary, which is what lets detection be *scored* rather than
asserted — see [the quality benchmark](QUALITY_BENCHMARK.md).

Classes are grouped by the six DAMA data-quality dimensions, the set most
consistently attested across DAMA-UK (2013), ISO 8000-8 and ISO/IEC 25012. Each
class maps to exactly one dimension, which keeps the scores additive and
auditable.

Two attributes do real work:

| Attribute | Values | Why it matters |
|---|---|---|
| `detector` | `deterministic` / `statistical` | A deterministic defect is decidable from the record by a rule, so detection should be *exact*. A statistical one is a property of the record relative to the batch, so detection is inherently approximate and is reported with its error rates. Blending the two into one accuracy figure would hide exactly what a reader needs. |
| `repairable` | yes / no | "Not repairable" is a design position, not a limitation. See [point 3](03_DATA_CLEANING.md#the-principle). |

The documentation table is generated from the registry (`py -m paytrace.defects`),
so the docs cannot drift from the code.

---

## Measured results

Batch: `--count 1000 --seed 20261101` — 1,055 messages (942 UPI JSON, 113 ISO
20022 XML). 36 of the 40 classes were observed, across 315 instances.

### 1. Missing values

Completeness is reported per field, separating three genuinely different states:

| Field | Required | Populated | Null | Blank | Absent | Distinct | Completeness |
|---|---|---:|---:|---:|---:|---:|---:|
| `txn_id` | yes | 939 | 0 | 0 | 0 | 891 | 100.00% |
| `timestamp` | yes | 935 | 2 | 1 | 1 | 885 | 99.57% |
| `payer_vpa` | yes | 935 | 1 | 0 | 3 | 645 | 99.57% |
| `payee_vpa` | yes | 938 | 1 | 0 | 0 | 112 | 99.89% |
| `amount` | yes | 937 | 0 | 2 | 0 | 892 | 99.79% |
| `currency` | yes | 935 | 1 | 1 | 2 | 8 | 99.57% |
| `status` | yes | 939 | 0 | 0 | 0 | 13 | 100.00% |
| `payer_name` | no | 939 | 0 | 0 | 0 | 168 | 100.00% |
| `payee_name` | no | 939 | 0 | 0 | 0 | 41 | 100.00% |

Field-level figures are over the 939 parseable JSON records; three messages
failed to parse at all and are counted as structural defects instead.

The `distinct` column is doing quiet work. `currency` showing **8** distinct
values where only `INR` is legitimate immediately localises the currency
defects, and `payee_vpa` showing 112 against `payer_vpa`'s 645 confirms the
merchant-versus-payer cardinality the generator intends. Cardinality that
contradicts the expected shape of a field is a defect signal in its own right.

**Absent, null and blank are three different problems.** An absent field is a
sender that never populated it; an explicit `null` is a sender *asserting*
absence; a blank string is usually a serialisation bug. Collapsing them into one
"missing" count loses the information that tells you which upstream system to
fix. Totals: `MISSING_REQUIRED_FIELD` 10, `NULL_VALUE` 5, `EMPTY_STRING` 4.

None of these is imputed. There is no defensible default for an amount, a party
or a timestamp.

### 2. Duplicate records

Two distinct phenomena, deliberately never merged:

| Measure | Value |
|---|---:|
| Messages | 1,055 |
| Distinct payload hashes | 1,015 |
| Distinct logical identities | 982 |
| Repeated logical identities | **55** |
| Exact duplicate groups (identical bytes) | **40** |
| Conflicting logical identities (same identity, different bytes) | **15** |

An identity repeated with **one** payload hash is an idempotent redelivery and
is safe to deduplicate — normal on payment rails. An identity repeated with
**differing** hashes is a source disagreement, and deduplicating it would
silently discard one party's version of a payment. The profile reports them
separately and the pipeline gives them different dispositions.

Logical identity is extracted for **both** rails — `txn_id` for UPI,
`MsgId|EndToEndId` for ISO 20022. An earlier version keyed only on the JSON
field, so ISO redeliveries were invisible to the profile even though the
pipeline classified them correctly. That under-reported repeated identities as
48 rather than 55.

### 3. Outliers

Payment amounts are heavy-tailed, so the estimator choice is not cosmetic:

| Statistic | Value |
|---|---:|
| Minimum | 10.88 |
| p25 | 133.73 |
| **Median** | **325.02** |
| p75 | 735.25 |
| p95 | 3,011.88 |
| p99 | 22,420.50 |
| Maximum | 35,985,910.59 |
| **Mean** | **76,777.94** |

The mean is **236× the median**. That gap is the whole argument: a
mean/standard-deviation z-score is doubly wrong here, because the mean is
dragged by the very tail it is meant to detect, and the distribution is not
symmetric.

The profiler uses the **modified z-score** of Iglewicz and Hoaglin — median and
median absolute deviation, threshold 3.5 — computed on `log10(amount)`:

```
z_i = 0.6745 × (x_i − median) / MAD
```

Two deliberate choices. The median/MAD estimator has a 50% breakdown point, so
it is not contaminated by outliers. The log transform makes the distribution
approximately symmetric, which is the condition under which the test is valid at
all. The `0.6745` factor is the 0.75 quantile of the standard normal, making MAD
a consistent estimator of σ for normal data.

| Result | Value |
|---|---:|
| Flagged high (modified z > 3.5) | **9** |
| Flagged low (modified z < −3.5) | 0 |
| Tukey 1.5×IQR cross-check | 19 |

The IQR fence is reported as an independent cross-check and is more permissive,
which is expected: it is a quartile rule, not a scaled deviation test.

Outliers are **flagged, never corrected**. A large payment is usually genuine.

`modified_z_scores()` also falls back to the mean absolute deviation when MAD is
zero — which happens when more than half the values are identical. Dividing by
zero there would declare every distinct value an infinite outlier.
`test_modified_z_score_survives_zero_mad` covers it, and
`test_modified_z_score_is_not_dragged_by_the_tail` demonstrates the failure the
classic z-score produces on the same data.

### 4. Inconsistent formats

This is where most profiling stops at an adjective. The profiler enumerates the
**format families actually present**, with counts, because "73% valid" tells you
nothing actionable while "20 values arrive as `dd/mm/yyyy`" tells you which
upstream system to go and fix.

**`timestamp`** — 9 distinct families:

| Family | Count |
|---|---:|
| `iso8601_with_offset` | 892 |
| `dd/mm/yyyy` | 20 |
| `iso8601_naive` | 10 |
| `dd_mon_yyyy` | 5 |
| `unrecognised` | 3 |
| `epoch_seconds` | 3 |
| `null` | 2 |
| `dd-mm-yyyy` | 2 |
| `blank` | 1 |

**`amount`** — 8 families: `plain_decimal` 906, `currency_decorated` 7,
`comma_grouped` 7, `unrecognised` 6, `european_decimal` 5,
`plain_decimal_negative` 4, `blank` 2, `scientific_notation` 2.

**`currency`** — `iso4217_upper` 915, `iso4217_mixed_case` 13,
`non_iso_token` 7, `null` 1, `blank` 1.

**`status`** — `upper_word` 925, `lower_word` 9, `mixed_case` 4,
`other_token` 1.

**`payer_vpa`** — `canonical_lower` 927, `mixed_case` 5,
`malformed_at_count` 3, `null` 1.

Each family maps to a specific repair or a specific rejection, so the histogram
is a work list rather than a description.

### 5. Distributional plausibility (Benford)

Because genuine payment amounts span several orders of magnitude, their leading
digits should follow Benford's law. A material departure suggests fabrication,
truncation, a stuck default or a capped field.

| Measure | Value | Interpretation |
|---|---|---|
| Sample size | 912 usable amounts | |
| **First-digit MAD** | **0.004873** | **close conformity** (Nigrini: < 0.006) |
| Chi-square | 5.084 on 8 df | critical value 15.507 at p = .05 |

MAD is the headline measure and chi-square is reported beside it **with its
caveat**: the chi-square test is size-dependent and at realistic sample sizes
rejects conformity for almost any real dataset, so a significant chi-square
alone is not evidence of a problem. Nigrini's first-digit bands are used
(< 0.006 close, 0.006–0.012 acceptable, 0.012–0.015 marginal, > 0.015
non-conformity); the first-two-digit thresholds are much tighter and do not
apply here.

`test_benford_rejects_a_uniform_sample` feeds uniformly distributed amounts and
requires a verdict of *non-conformity*. Without that test, a check that returned
"conforms" for every input would pass everything else.

### 6. Timeliness

| Measure | Value |
|---|---|
| Batch anchor (pinned) | 2026-11-01T00:00:00Z |
| Earliest event | 2026-07-03T09:28:04Z |
| Latest event | 2026-10-31T23:23:10Z |
| Event span | 120.58 days |
| Median ingest lag | 171.6 hours |
| p95 ingest lag | 321.3 hours |
| Maximum ingest lag | 2,894.5 hours |

Lag is measured against the **pinned** batch anchor rather than the host clock,
so the figure is reproducible. It is a batch-arrival lag, not a rail settlement
latency.

The 120-day span against a 14-day generation window is itself a finding: it
comes from the injected `TIMESTAMP_STALE` and ambiguous-date records, which is
exactly the kind of long tail a timeliness check exists to surface.
`TIMESTAMP_FUTURE` 1, `TIMESTAMP_STALE` 2.

---

## Quality by dimension

Reported **per dimension and never averaged**:

```
conformance(d) = 1 − |records with ≥1 detected defect of dimension d| / |records|
```

| Dimension | Records affected | Conformance |
|---|---:|---:|
| Completeness | 19 | 98.20% |
| Uniqueness | 55 | 94.79% |
| Validity | 49 | 95.36% |
| Consistency | 124 | 88.25% |
| Accuracy | 9 | 99.15% |
| Timeliness | 3 | 99.72% |
| **Records with no detected defect** | **809** | **76.68%** |

A batch that is 98% complete and 88% consistent is not "93% good". The two
numbers imply different remedies — one needs the sender fixed, the other is
almost entirely repairable — so a single composite score would destroy the only
actionable information here.

Consistency being worst is the expected shape: formatting variance is the most
common real-world defect and also the most recoverable.

**One subtlety, and a bug it caused.** Uniqueness is a batch-level property that
can only be decided after canonicalisation, so the pipeline writes the duplicate
codes back into the per-record view and the dimension scores are then recomputed.
Without that step the uniqueness dimension read **100% conforming on a batch
containing 55 duplicates** — a flattering, wrong number.
`test_uniqueness_dimension_reflects_the_planted_duplicates` now requires it to
be below 1.0.

---

## How good is the profiling itself?

Every number above was produced by detectors scored blind against ground truth:

| | Result |
|---|---|
| Deterministic detection (35 classes present) | precision **1.0**, recall **1.0**, F1 **1.0** — 0 false positives, 0 false negatives |
| Statistical detection (`AMOUNT_OUTLIER_HIGH`) | recall **0.857** (6 of 7 injected), 3 additional records flagged |

Precision is deliberately **not** reported for the statistical class: a record
the generator did not touch can legitimately be an extreme value of a
heavy-tailed distribution, so counting it as a false positive would penalise the
detector for being right.

Method, interpretation and limits: [quality benchmark](QUALITY_BENCHMARK.md).

## Sources

- [A Comparison of Data Quality Frameworks: A Review](https://www.mdpi.com/2504-2289/9/4/93) — DAMA, ISO 8000-8 and ISO/IEC 25012 dimension sets and how they map
- [Data Quality Dimensions: The DAMA Framework Explained](https://dataworkers.io/resources/data-quality-dimensions/) — the six-dimension core
- [A Benford's law based method for fraud detection](https://pmc.ncbi.nlm.nih.gov/articles/PMC8720889/) — combined chi-square / Z / MAD approach and the size-dependence caveat
- [Benford's Law first-digit analysis](https://metricgate.com/docs/benford-law-analysis/) — Nigrini's first-digit MAD bands
- [Benford's Law first-two-digit test on 189k corporate payments](https://github.com/kiremit/benford-audit-check) — worked example of chi-square over-rejecting at large n

> Note: the dimension sets above come from secondary sources, which partly
> disagree on the ISO mappings. The six DAMA dimensions are consistent across
> all of them; for authoritative wording consult DAMA-DMBOK 2nd edition,
> ISO 8000-8:2015 and ISO/IEC 25012:2008 directly.

See also: [point 3, data cleaning](03_DATA_CLEANING.md) ·
[quality benchmark](QUALITY_BENCHMARK.md) ·
[data quality report](DATA_QUALITY_REPORT.md)
