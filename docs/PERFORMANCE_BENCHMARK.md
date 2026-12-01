# Performance benchmark

```powershell
py scripts/benchmark.py --repeats 7 --sizes 1000 4000 12000
```

Results: `output/benchmark.json`. Implementation: `scripts/benchmark.py`.

## Method, and what it refuses to claim

Every figure is the **median of repeated in-process runs**, with min, max and
the max/min spread reported alongside. A single wall-clock sample on a laptop is
noise, and a benchmark that reports one number without its spread is hiding the
thing a reader needs to judge it.

An **untimed warm-up pass** precedes every measurement — see
[the measurement bug](#the-measurement-bug-that-almost-got-published) for why
that is not optional. Generation and filesystem writes are timed **separately**
from compute, because on Windows the filesystem dominates and a combined figure
would misattribute the cost.

These are single-machine batch measurements. They are **not** p95 latency, not
streaming throughput, not PostgreSQL-inclusive, and not a production capacity
claim. Results depend on hardware, interpreter, filesystem and workload.

Environment: Windows 11 (10.0.26200), Python 3.13.7, 16 logical CPUs.

## Headline

| Measurement | Result |
|---|---|
| End-to-end throughput | **1,500–2,200 messages/second**, flat across a 12× range in batch size |
| Per-message cost | **461–661 µs** |
| COST of parallelising | **unbounded** — no process-pool configuration beat one thread |
| Screening blocking | **8.9× faster**, 93.3% fewer pairs, identical output |

## Stage breakdown

1,055 messages, 929 accepted payments:

| Stage | Median | Spread |
|---|---:|---:|
| Ingest and detect (read, hash, parse, repair) | 0.367 s | 1.81× |
| Profile (aggregate, outliers, Benford) | 0.028 s | 3.34× |
| Ingest → profile → clean → validate → deduplicate | 0.459 s | 1.55× |
| Transform to star schema | 0.022 s | 2.11× |
| Screen (with blocking) | 0.102 s | 1.83× |
| **End to end** | **0.582 s** | — |
| **Throughput** | **1,813 msg/s** | — |

Stage timings are measured independently and therefore overlap — the combined
ingest-to-deduplicate figure already contains ingest and profile. The end-to-end
number sums the three non-overlapping phases.

**Ingestion dominates at 63%**, and almost all of that is filesystem: 1,055
individual `open()` and `read()` calls plus the `stat()` calls behind
`is_file()`. Profiling, transformation and screening together account for under
a third. That is the opposite of where one would guess the time goes, and it is
why the optimisation work went where it did.

## Scaling curve

| Messages | Generation | Pipeline median | Throughput | Per message | Spread |
|---:|---:|---:|---:|---:|---:|
| 1,055 | 0.61 s | 0.697 s | 1,514 msg/s | 661 µs | 1.72× |
| 4,220 | 2.60 s | 1.946 s | 2,169 msg/s | 461 µs | 1.35× |
| 12,660 | 13.78 s | 8.301 s | 1,525 msg/s | 656 µs | 1.15× |

Per-message cost is flat across a 12× range, so the pipeline is **linear in
message count**. There is no scaling wall. Extrapolation and its caveats are in
[point 10](10_DISTRIBUTED_PROCESSING.md#extrapolating-honestly).

Generation is reported but excluded from the pipeline figure. Writing 12,660
individual files costs 13.8 seconds — nearly twice the time to process them,
which says more about file-per-message as a transport than about the pipeline.

## The COST experiment

| Workers | Median | Throughput | Speed-up | Beats 1 thread? |
|---:|---:|---:|---:|---|
| **1** | **0.194 s** | **4,860 msg/s** | 1.00× | — |
| 2 | 0.474 s | 1,989 msg/s | 0.41× | no |
| 4 | 0.555 s | 1,699 msg/s | 0.35× | no |
| 8 | 0.745 s | 1,265 msg/s | 0.26× | no |

Full analysis, including why a cluster would be strictly worse:
[10. Distributed processing](10_DISTRIBUTED_PROCESSING.md).

## The blocking experiment

1,858 parties against 84 reference name variants:

| | Pairs scored | Median | Candidates |
|---|---:|---:|---:|
| With trigram blocking | 10,485 | 0.065 s | 13 |
| Without blocking | 156,072 | 0.583 s | 13 |
| **Effect** | **93.3% fewer** | **8.9× faster** | **identical** |

The identical candidate count is the important column. Blocking is an
exactness-preserving optimisation; if it changed the output it would be a recall
bug wearing a speedup's clothes.
`test_blocking_does_not_change_the_result` asserts it element by element.

## Optimisations, and what each was worth

Each was found by profiling and each is verified not to change results.

| Optimisation | Effect | Why it is exact |
|---|---|---|
| Trigram blocking in screening | 8.9× on screening | A single character edit destroys at most 3 trigrams, so requiring 2 shared trigrams cannot discard a matching pair |
| `real_quick_ratio` / `quick_ratio` bounds before full similarity | ~8× further on screening | Both are upper bounds on `ratio`; a bound below threshold proves no match |
| One cached `SequenceMatcher` per reference string | removed 252,818 redundant index builds at 12,660 messages; screening 0.139 s → 0.065 s | `difflib` caches its `b`-sequence index on `set_seq2`, and all three ratio functions are symmetric |
| Reuse the ingestion-time assessment during validation | removed a second parse, repair and XSD validation per message; pipeline 473 → 2,092 msg/s | Same function, same input, same output |

The cumulative effect on screening was roughly **70×**, from a naive
cross-product with per-pair matcher construction to a blocked, bounded, cached
comparator — with provably identical output at every step.

## The measurement bug that almost got published

Worth recording, because it is the kind of error that produces a confidently
wrong chart.

The first clean benchmark reported:

| Messages | Throughput | Spread |
|---:|---:|---:|
| 1,055 | 2,043 msg/s | 25.9× |
| 4,220 | 2,018 msg/s | 43.0× |
| 12,660 | **74.6 msg/s** | 39.0× |

A 27× super-linear collapse, and a plausible-looking story to go with it:
something must be quadratic. The spread figures were the clue — 25× to 43×
between the fastest and slowest run of identical work is not an algorithm.

Re-running the pipeline over the *same* batch minutes later took **7.9 seconds**,
not 170. The slow figure was first-touch filesystem cost on 12,660 freshly
written files, which on Windows includes on-access antivirus scanning. Real
cost, wrong attribution: it belongs to *creating* the batch, not to processing
it.

The fix is an untimed warm-up pass, and the effect on the reported spread is the
evidence that it was the right diagnosis:

| | Before warm-up | After warm-up |
|---|---:|---:|
| Spread at 1,055 | 25.9× | 1.72× |
| Spread at 4,220 | 43.0× | 1.35× |
| Spread at 12,660 | 39.0× | 1.15× |
| Throughput at 12,660 | 74.6 msg/s | 1,525 msg/s |

The same profiling run that settled this also found the genuine
`SequenceMatcher` inefficiency above. Two findings from one investigation: one
in the code, one in the measurement of it. Had the warm-up been there from the
start, the published scaling curve would have been right and the optimisation
would have been missed.

## Reproducing

```powershell
py scripts/benchmark.py --repeats 7 --sizes 1000 4000 12000
py scripts/benchmark.py --skip-scaling --skip-cost   # fast: stages + blocking only
```

`output/benchmark.json` records the environment, the methodology, the warm-up
policy and every measurement with its spread, so a figure quoted from it can be
checked against the conditions it was taken under.

See also: [10. Distributed processing](10_DISTRIBUTED_PROCESSING.md) ·
[testing and verification](TESTING_AND_VERIFICATION.md) ·
[screening methodology](SCREENING_METHODOLOGY.md)
