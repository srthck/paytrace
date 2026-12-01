# Quality benchmark

> Most data pipelines **assert** their data quality. This one **measures** it.

Regenerate with `paytrace run-all`. Machine-readable output:
`output/quality_scorecard.json`; Markdown table: `output/quality_scorecard.md`;
dashboard → *Quality scorecard*.

---

## The problem this solves

A pipeline that reports "1,055 messages processed, 71 quarantined, 176 repairs
applied" has told you what it *noticed*. It has told you nothing about what it
**missed**, and a data-quality layer's failures are by definition the things it
did not report. The number that matters — how much of the real defect
population was caught — is normally unknowable, so it goes unstated and the
reader is invited to assume it is 100%.

PayTrace makes it knowable by constructing the one condition under which recall
can be computed: **a dataset whose defects are known in advance.**

## Method

```
generators.py ──inject──> data/generated/*.json|xml ──> [ PIPELINE ] ──> scores
     │                                                       ▲             ▲
     └──label──> _manifest.json ─────────────────────────────┘             │
                      │                  (never read by any stage)         │
                      └──────────────> evaluation.py ────────────────────-─┘
```

1. A seeded generator emits a batch and injects defects drawn from the 40-class
   taxonomy, together with redeliveries and planted sanctions parties.
2. It writes `_manifest.json`: for every file, the defect classes injected, the
   field each hit, the disposition the pipeline *ought* to reach, and whether a
   screening candidate *ought* to be raised.
3. The pipeline runs. It cannot read the manifest: `_manifest.json` is in
   `ingestion.RESERVED_NAMES`, and
   `test_manifest_is_never_ingested_as_a_payment` asserts it.
4. `evaluation.py` opens the manifest and scores three independent things.

The scoring is therefore **blind**, not a tautology. The architecture diagram in
[point 9](09_ARCHITECTURE.md#system-architecture) shows the single edge from the
manifest to the evaluator and the absence of any edge into the pipeline.

### Why the ground truth can be trusted

The obvious objection is that the manifest might be wrong — that it could label
defects which are not present, or miss defects which are. Both are tested
directly, over 1,200 messages:

| Test | Guarantees |
|---|---|
| `test_every_labelled_defect_is_actually_present` | The manifest never claims a defect the data does not exhibit |
| `test_no_defect_is_present_without_being_labelled` | The data never exhibits a defect the manifest omits |

Those two tests are what make a scorecard failure *attributable*: a false
negative is a real detector gap, not a labelling artefact.

Three generator rules exist to keep that true, and each was added after a
measurement exposed the problem:

- **Disjoint field groups.** When a record receives two defects they are drawn
  from two different field groups, so no injection can overwrite or mask
  another. Groups that rewrite the whole payload, pick a random required field,
  or make XSD validation reject the document before any field is examined are
  *exclusive* and never combined — because a second co-located defect would be
  unobservable, and ground truth must not assert a defect no correct detector
  could find.
- **Implied codes are recorded.** Injecting a `dd/mm/yyyy` timestamp also makes
  the value naive-local. The manifest records every code the value exhibits, not
  just the one the injector set out to create, otherwise a correct detector
  would be charged with a false positive for being right.
- **No-op mutations are never labelled.** If a mutation does not change the
  value — a name with no `a` to decompose, a homoglyph with no matching
  character — the generator falls back to a different defect rather than
  labelling one that is absent.

---

## Results

Batch: `--count 1000 --seed 20261101` — 1,055 messages, 315 injected defect
instances across 36 classes.

### 1. Deterministic defect detection

Rule-decidable classes. The target is **exact agreement**, which is stricter
than a precision threshold on purpose: these detectors are rules, not
estimators, so a single error is a bug in the rules and should break the build.

| | Value |
|---|---:|
| Classes evaluated | 35 |
| True positives | **306** |
| False positives | **0** |
| False negatives | **0** |
| Micro precision | **1.0000** |
| Micro recall | **1.0000** |
| Micro F1 | **1.0000** |

Held across three seeds (`test_deterministic_detection_is_exact`), and during
development across seven seeds and 10,500 messages: 2,130 true positives, zero
errors.

### 2. Disposition accuracy

Did every message end up in the right bucket? Rows are what the generator
expected; columns are what the pipeline assigned.

| expected ↓ / assigned → | accepted | quarantined | duplicate | conflicting |
|---|---:|---:|---:|---:|
| **accepted** | **929** | 0 | 0 | 0 |
| **quarantined** | 0 | **71** | 0 | 0 |
| **duplicate-delivery** | 0 | 0 | **40** | 0 |
| **conflicting-delivery** | 0 | 0 | 0 | **15** |

**Accuracy 1.00** on all 1,055 messages. A clean diagonal.

This matrix is the most useful single artefact in the project, because it fails
loudly and legibly. It is how the duplicate/original inversion was found: 40
expected-accepted messages appeared in the duplicate column and 40
expected-duplicates in the accepted column. The pipeline's first-seen logic was
correct — the *filenames* sorted replays before their originals, because `-`
precedes `.` in ASCII. In aggregate counts that bug is invisible: the totals were
exactly right.

### 3. Statistical detection

| Class | Injected | Recalled | Recall | Also flagged |
|---|---:|---:|---:|---:|
| `AMOUNT_OUTLIER_HIGH` | 7 | 6 | **0.857** | 3 |

**Precision is deliberately omitted.** Against this truth set it is not well
defined: a record the generator did not touch can legitimately be an extreme
value of a heavy-tailed distribution, so counting those 3 as false positives
would penalise the detector for being correct. The honest reporting is recall
against injected extremes plus the flag volume, with the limitation stated in
the output itself.

`test_evaluation_separates_deterministic_from_statistical` asserts that no
statistical row carries a `precision` key, so the distinction cannot be quietly
lost.

### 4. Screening recall by evasion variant

| Variant | Planted | Recalled | Recall |
|---|---:|---:|---:|
| `exact` | 3 | 3 | 1.00 |
| `alias` | 6 | 6 | 1.00 |
| `typo` (one character deleted) | 1 | 1 | 1.00 |
| `homoglyph` (Cyrillic substitution) | 3 | 3 | **1.00** |
| **total** | **13** | **13** | **1.00** |

Zero payments were flagged without a planted match on this batch.

Recall is broken out by variant because the variants are not equally hard. The
homoglyph row is the one that matters: byte comparison scores **0.00** on it,
and the three `confusable` matches in the method mix are exactly those records.

### 5. Repair safety

| | Value |
|---|---:|
| Records repaired | 121 |
| Repairs applied | 176 |
| Records repaired but still quarantined | reported explicitly |

A record can be repaired on one field and quarantined on another. That is
intended behaviour — partial repair never promotes an invalid record — so it is
reported rather than hidden.

---

## No blended score

The evaluator **refuses** to compute a single accuracy figure across the
deterministic and statistical groups. Averaging a correctness measure with an
estimation measure produces a number that cannot be acted on: it would move when
the outlier threshold changed, and a reader could not tell whether a dip meant a
broken rule or a shifted distribution.

The same discipline applies to the six dimension scores in
[point 2](02_DATA_PROFILING.md#quality-by-dimension), which are reported
separately and never averaged.

---

## What these numbers do **not** mean

This section matters more than the results. Quote the results with it, or do not
quote them.

| Limitation | Effect |
|---|---|
| **The defect set is the one we injected.** | Precision 1.0 and recall 1.0 are *against 40 known classes*. A real feed contains classes nobody enumerated, and those are invisible to this measurement by construction. The score says "no gap against the specified taxonomy", not "no gap". |
| **Injector and detector share an author.** | Two tests rule out *mislabelling*. Nothing rules out a **shared blind spot**: a defect neither models is absent from both. This is the single strongest criticism of the method and it is correct. |
| **Statistical recall rests on 7 instances.** | 0.857 is 6 of 7. One more miss would read 0.714. Treat it as directional. |
| **Screening rests on 13 planted matches.** | One miss would move recall to 0.92. Read as "no observed failures at this scale". |
| **Evasion coverage is partial.** | Exact, alias, one-character deletion and homoglyph are covered. Transliteration across scripts, word reordering, initialisation, deliberate spacing and phonetic variants are not. |
| **The reference list is 40 synthetic entries.** | Real lists are three orders of magnitude larger, and false-positive rates rise with list size. Zero false positives here is an upper bound, not a durable rate. |
| **One batch size, one generator.** | 1,055 messages from one distribution. Scores are verified across seeds, not across data-generating processes. |

The highest-value response to the shared-blind-spot limitation is to profile a
real feed, find the classes the taxonomy misses, add them, and re-measure —
expecting the scores to **drop**. That is ranked as item 5 in
[limitations and future work](LIMITATIONS_AND_FUTURE_WORK.md).

---

## What the measurement actually found

The strongest argument for building the harness is the list of defects it caught
that aggregate counts could not have.

| Defect | Why counts alone would have missed it | Found by |
|---|---|---|
| Replays sorting before their originals, inverting duplicate and original | Totals were exactly right; only the per-message attribution was wrong | the confusion matrix |
| Uniqueness dimension reading 100% conforming on a batch with 55 duplicates | A flattering number nobody questions | reading the generated profile |
| Screening recall hole when a legal suffix is itself corrupted (0.79, should match) | A missed sanctions match looks like no match at all | recall scored by variant |
| Uncaught `XMLSchemaValidateError` aborting a whole batch from one hostile message | Requires an adversarial input to trigger | the XXE test |
| Non-deterministic match method on a score tie | Output differed between runs of identical input | a determinism test |
| ISO redeliveries invisible to the uniqueness profile | Pipeline dispositions were correct, so nothing looked wrong | cross-checking profile against generator counts |

Four of those six are *reporting* bugs: the pipeline behaved correctly and the
quality layer described it wrongly. Those are precisely the bugs an unmeasured
quality layer is built to hide.

---

## Where this sits relative to industry practice

Declarative data-quality tooling — Great Expectations, Soda Core, dbt tests, AWS
Deequ — is the standard approach, and these frameworks are complementary rather
than competing: a common pattern is dbt tests during transformation, Great
Expectations for rigorous validation of raw data at ingestion, and Soda for
continuous monitoring.

All of them express **expectations**: this column is not null, this value is in
this set, this count is within this range. They answer "did the data meet our
stated expectations?" PayTrace adds the orthogonal question none of them answers
on its own: **"are our expectations catching what is actually wrong?"** A
fault-injection harness with labelled ground truth is the only way to compute
recall for a quality layer, and it is what turns a passing expectation suite from
reassurance into evidence.

The same pattern appears in the lakehouse world as Write-Audit-Publish: write to
an isolated branch, run audit checks, and fast-forward to the main branch only
on pass. PayTrace approximates WAP at record granularity rather than at snapshot
granularity — quarantine is the per-record equivalent of refusing to publish —
and adds the measurement WAP omits: how good the audit itself is.

### Sources

- [Great Expectations vs Deequ vs Soda compared](https://branchboston.com/great-expectations-vs-deequ-vs-soda-data-quality-testing-tools-compared/) and [Great Expectations vs dbt tests vs Soda Core](https://pipecode.ai/blogs/data-quality-frameworks-great-expectations-vs-dbt-tests-vs-soda-core) — positioning and the complementary-use pattern
- [Top open-source data quality tools](https://atlan.com/open-source-data-quality-tools/) — which tools require dbt and which do not
- [Streamlining data quality in Apache Iceberg with write-audit-publish](https://www.dremio.com/blog/streamlining-data-quality-in-apache-iceberg-with-write-audit-publish-branching/) and [What is Write-Audit-Publish?](https://www.telm.ai/blog/what-is-write-audit-publish-in-apache-iceberg-and-why-it-matters-for-data-quality/) — the WAP gate
- [Build a write-audit-publish pattern with Iceberg branching and AWS Glue Data Quality](https://aws.amazon.com/blogs/big-data/build-write-audit-publish-pattern-with-apache-iceberg-branching-and-aws-glue-data-quality/) — separating audit logic from writers

See also: [point 2, data profiling](02_DATA_PROFILING.md) ·
[point 3, data cleaning](03_DATA_CLEANING.md) ·
[screening methodology](SCREENING_METHODOLOGY.md) ·
[limitations](LIMITATIONS_AND_FUTURE_WORK.md)
