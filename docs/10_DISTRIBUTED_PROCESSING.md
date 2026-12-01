# 10. Distributed processing

> **Mandatory workflow point 10.** If distributed processing is unnecessary for
> your project, explain why.

## The answer

Distributed processing is unnecessary here, and the justification is a
**measurement** rather than an assertion: on this workload, **no process-pool
configuration beat a single thread.**

```powershell
py scripts/benchmark.py --repeats 7
```

Results in `output/benchmark.json` → `cost_experiment`.

---

## The COST metric

McSherry, Isard and Murray introduced **COST** — the *Configuration that
Outperforms a Single Thread* — at HotOS XV in 2015. Surveying data-parallel
systems from SOSP and OSDI, they found that many either required hundreds of
cores before beating a competent single-threaded implementation, or never beat
one at any reported configuration. For PageRank and connected components the
single-threaded version outperformed all of the distributed systems in almost
all cases, sometimes by an order of magnitude, despite those systems using 16 to
128 cores. One system was judged to have *unbounded* COST: it never caught up.

Their argument is not that distribution never helps. It is that **scaling curves
hide poor baselines**: a system that scales beautifully from 16 to 128 cores may
still be slower than one thread, and nobody notices because the baseline was
never measured.

So this project measures the baseline.

---

## The experiment

The per-message stage — read, decode, parse, detect, repair — is embarrassingly
parallel: each message is independent. If any part of this pipeline benefits
from parallelism, it is this one. The experiment splits the 942 JSON messages
across a `multiprocessing.Pool`, with workers reading their own files from disk
and returning only a count, so what is measured is parallel *compute* rather
than the cost of pickling a large result set back.

Hardware: 16 logical CPUs, Windows 11, Python 3.13.7. Median of repeated runs
after an untimed warm-up pass.

| Workers | Median time | Throughput | Speed-up vs 1 thread | Beats 1 thread? |
|---:|---:|---:|---:|---|
| **1** | **0.194 s** | **4,860 msg/s** | 1.00× | — |
| 2 | 0.474 s | 1,989 msg/s | **0.41×** | no |
| 4 | 0.555 s | 1,699 msg/s | **0.35×** | no |
| 8 | 0.745 s | 1,265 msg/s | **0.26×** | no |

**The COST of parallelising this stage is unbounded on this workload.** Every
configuration tested was *slower* than one thread, and monotonically worse with
more workers.

### Why

Per-message work is about **0.2 ms**. On Windows, `multiprocessing` uses the
spawn start method: each worker is a fresh interpreter that re-imports the
module graph, including `lxml` and `pydantic`. That fixed cost is measured in
hundreds of milliseconds — three orders of magnitude more than the work one
message needs. Adding workers adds startup and dispatch cost against a total
compute budget of under a quarter of a second.

### Why a cluster would be strictly worse

The measurement above is the **most favourable possible case** for
parallelisation:

- shared memory, no network;
- no serialisation of inputs — workers read their own files;
- a trivially partitionable workload with no shuffle;
- no scheduler, no coordination, no fault tolerance.

A distributed engine adds all of those costs on top. Its crossover point is
therefore **strictly worse** than the one measured here, which is already
unbounded. No further experiment is needed to rule it out at this scale.

---

## The scaling curve

Single-node throughput is flat in message count, so there is no saturation to
escape:

| Messages | Pipeline median | Throughput | Per message | Spread (max/min) |
|---:|---:|---:|---:|---:|
| 1,055 | 0.697 s | 1,514 msg/s | 661 µs | 1.72× |
| 4,220 | 1.946 s | 2,169 msg/s | 461 µs | 1.35× |
| 12,660 | 8.301 s | 1,525 msg/s | 656 µs | 1.15× |

Throughput varies between roughly **1,500 and 2,200 messages/second** with no
downward trend across a 12× range in batch size. Per-message cost is flat, so
the pipeline is **linear in message count**. There is no scaling wall here to
distribute away from.

### Extrapolating honestly

At a conservative 1,500 messages/second on one thread of one laptop:

| Volume | Single-node time |
|---|---|
| 1 million messages | ~11 minutes |
| 10 million messages | ~1.9 hours |
| 100 million messages | ~18.5 hours |

So a single node comfortably absorbs daily volumes into the tens of millions.
Distribution starts to look necessary somewhere around 10^8 messages per batch
window — and even then the first move is a faster single node, not a cluster,
because Python is the constant factor here, not the architecture.

These are extrapolations from a measured linear fit, not measurements. They
assume the distribution of messages stays similar and that the filesystem keeps
up; both would need checking at those volumes.

---

## What *was* worth optimising

The useful consequence of measuring rather than assuming: the real costs were
not where parallelism would have helped.

| Optimisation | Effect | Exactness |
|---|---|---|
| Trigram blocking in screening | 93.3% fewer candidate pairs, **8.9× faster** | identical output, asserted by test |
| `quick_ratio` / `real_quick_ratio` bounds before full similarity | roughly a further 8× on screening | exact — both are upper bounds on `ratio` |
| Caching one `SequenceMatcher` per reference string | eliminated 252,818 redundant index builds at 12,660 messages | exact — the ratio functions are symmetric |
| Reusing the ingestion-time assessment in validation | removed a second parse, repair and XSD validation per message | identical |

Four algorithmic changes, each verified not to alter results, produced a larger
improvement than any amount of hardware would have. That is the practical
content of the COST argument: **fix the baseline before you scale it.**

---

## When this answer changes

The conclusion is conditional on the workload, and here are the conditions that
would reverse it:

| Condition | Why it changes the answer | First move |
|---|---|---|
| Batch volume reaches ~10^8 messages per window | Single-node wall-clock exceeds the window | Profile first; then a compiled hot path or a faster single node before a cluster |
| Per-message work grows by orders of magnitude (ML inference, cryptographic verification, external lookups) | The 0.2 ms/message assumption breaks, and the fixed parallel overhead stops dominating | Process-level parallelism, re-measuring COST |
| Freshness requirements drop below the batch window | A different problem: latency, not throughput | An append-only log plus a streaming engine, reusing the same validation functions |
| Data exceeds single-node memory | Not currently close — the batch is streamed per file and nothing accumulates unboundedly | Partitioned processing with external aggregation |
| Analytical scans dominate over ingestion | A columnar engine, not a distributed one, is the answer | DuckDB on the gold layer; see [point 6](06_DATABASE_JUSTIFICATION.md#when-this-choice-would-be-wrong) |

To re-test at any point:

```powershell
py scripts/benchmark.py --sizes 1000 10000 100000 --repeats 5
```

If `cost_experiment.cost_workers` ever returns a number instead of `null`, the
answer has changed and the doc should change with it.

---

## What is deferred, and why that is not the same as excluded

| Technology | Status | Trigger condition |
|---|---|---|
| Kafka / Redpanda | Deferred | A freshness requirement below the batch window |
| Flink / Spark | Deferred | A measured single-node ceiling |
| Iceberg / Delta | Deferred | Time-travel or multi-engine access requirements |
| dbt | Deferred | More views than fit comfortably in one file |
| Airflow / Dagster | Deferred | More than one job or schedule |

Each has a real cost: operational surface, failure modes, dependency weight, and
a baseline that becomes harder to measure once the work is spread out. Adding
any of them now would make the pipeline harder to verify and no faster, which is
the trade this project exists to avoid making.

## Sources

- McSherry, Isard & Murray, **"Scalability! But at what COST?"**, HotOS XV (2015) — [USENIX page](https://usenix.org/conference/hotos15/workshop-program/presentation/mcsherry)
- [The Morning Paper summary](https://blog.acolyer.org/2015/06/05/scalability-but-at-what-cost/) — the survey findings and the unbounded-COST case
- [MIT DSRG discussion](https://dsrg.pdos.csail.mit.edu/2016/06/26/scalability-cost) — the "scaling curves hide poor baselines" argument

See also: [performance benchmark](PERFORMANCE_BENCHMARK.md) ·
[point 6, database justification](06_DATABASE_JUSTIFICATION.md) ·
[architecture](09_ARCHITECTURE.md#deliberately-deferred)
