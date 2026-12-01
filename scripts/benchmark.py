"""Measured performance, including the COST experiment behind the design.

Four things are measured here, each because a specific claim in the
documentation depends on it:

1. **Stage breakdown.** Where the wall clock actually goes, so the throughput
   figure can be attributed rather than quoted.
2. **Scaling curve.** Throughput at several batch sizes, to show the pipeline is
   linear in message count and to make the single-node argument quantitative.
3. **The COST experiment.** McSherry, Isard and Murray (HotOS XV, 2015) define
   the COST of a parallel system as the "Configuration that Outperforms a Single
   Thread". Their finding was that many published data-parallel systems need
   hundreds of cores before they beat a competent single-threaded
   implementation. This script runs the per-message stage under a process pool
   and reports the crossover point, so ``docs/10_DISTRIBUTED_PROCESSING.md``
   answers the distributed-processing question with a measurement instead of an
   opinion.
4. **Blocking effectiveness.** Screening with and without the trigram index, to
   put a number on the pair-reduction claim.

Every figure is the median of repeated runs with the spread reported, because a
single wall-clock sample on a laptop is noise. Generation and file I/O are timed
separately from compute, since on Windows the filesystem dominates and quoting a
combined number would misattribute the cost.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import platform
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from paytrace.cleaning import assess_upi_payload  # noqa: E402
from paytrace.generators import GeneratorConfig, generate_batch  # noqa: E402
from paytrace.ingestion import discover, read_raw_batch  # noqa: E402
from paytrace.pipeline import build_report, run_stages  # noqa: E402
from paytrace.profiling import profile_batch  # noqa: E402
from paytrace.screening import (  # noqa: E402
    ScreeningIndex,
    load_sanctions_csv,
    screen_payments_indexed,
)
from paytrace.transform import build_star_schema  # noqa: E402
from paytrace.validation import load_schema  # noqa: E402

SANCTIONS = Path("data/reference/uk_sanctions_snapshot.synthetic.csv")


def _time(callable_: Callable[[], Any], repeats: int, *, warmup: bool = True) -> dict[str, Any]:
    """Run ``callable_`` ``repeats`` times and summarise the wall clock.

    One untimed warm-up pass runs first. Without it the measurement includes
    first-touch filesystem cost on freshly written files, which on Windows
    includes on-access antivirus scanning. That is a real cost, but it is a cost
    of *creating* the batch, not of processing it, and attributing it to the
    pipeline understated throughput by a factor of 27 on a 12,660-message batch
    while making the spread between runs 39x.
    """
    samples: list[float] = []
    result = None
    if warmup:
        result = callable_()
    for _ in range(repeats):
        start = time.perf_counter()
        result = callable_()
        samples.append(time.perf_counter() - start)
    samples.sort()
    return {
        "repeats": repeats,
        "median_seconds": round(statistics.median(samples), 6),
        "min_seconds": round(samples[0], 6),
        "max_seconds": round(samples[-1], 6),
        "spread_ratio": round(samples[-1] / samples[0], 3) if samples[0] > 0 else None,
        "_result": result,
    }


# ---------------------------------------------------------------------------
# COST experiment
# ---------------------------------------------------------------------------


def _assess_paths(paths: Sequence[str]) -> int:
    """Worker: assess a chunk of messages, returning only a count.

    Only a count comes back, so the measurement is of parallel *compute* rather
    than of pickling a large result set across the process boundary.
    """
    detected = 0
    for path in paths:
        payload = Path(path).read_bytes()
        detected += len(assess_upi_payload(payload).detected)
    return detected


def _chunk(items: Sequence[str], parts: int) -> list[list[str]]:
    if parts <= 1:
        return [list(items)]
    size = (len(items) + parts - 1) // parts
    return [list(items[index : index + size]) for index in range(0, len(items), size)]


def cost_experiment(input_dir: Path, *, repeats: int, max_workers: int) -> dict[str, Any]:
    """Measure the COST of parallelising the per-message stage."""
    paths = [str(path) for path in discover(input_dir) if path.suffix == ".json"]
    if not paths:
        return {"skipped": "no JSON messages in batch"}

    single = _time(lambda: _assess_paths(paths), repeats)
    single_median = single["median_seconds"]
    rows: list[dict[str, Any]] = [
        {
            "workers": 1,
            "median_seconds": single_median,
            "throughput_per_second": round(len(paths) / single_median, 1) if single_median else None,
            "speedup_vs_single_thread": 1.0,
            "beats_single_thread": True,
        }
    ]

    for workers in (2, 4, 8):
        if workers > max_workers:
            break
        chunks = _chunk(paths, workers)

        def run_pool(chunks=chunks, workers=workers) -> int:
            with mp.Pool(processes=workers) as pool:
                return sum(pool.map(_assess_paths, chunks))

        measured = _time(run_pool, repeats)
        median = measured["median_seconds"]
        rows.append(
            {
                "workers": workers,
                "median_seconds": median,
                "throughput_per_second": round(len(paths) / median, 1) if median else None,
                "speedup_vs_single_thread": round(single_median / median, 3) if median else None,
                "beats_single_thread": bool(median < single_median),
            }
        )

    winner = next((row["workers"] for row in rows[1:] if row["beats_single_thread"]), None)
    return {
        "messages": len(paths),
        "logical_cpus": os.cpu_count(),
        "reference": (
            "McSherry, Isard & Murray, 'Scalability! But at what COST?', HotOS XV (2015). "
            "COST is the configuration that outperforms a single thread."
        ),
        "measurements": rows,
        "cost_workers": winner,
        "verdict": (
            f"A {winner}-process pool is the smallest configuration that beats one thread "
            f"on this workload and batch size."
            if winner
            else "No process-pool configuration tested beat a single thread at this batch size: "
            "process startup and task dispatch exceed the parallel saving, so the COST of "
            "parallelising this stage is unbounded here."
        ),
        "caveat": (
            "This measures one embarrassingly parallel stage on one machine with a process pool, "
            "not a distributed cluster. A cluster adds serialisation, network transfer and "
            "scheduling on top of everything measured here, so its crossover point is strictly "
            "worse than this one."
        ),
    }


# ---------------------------------------------------------------------------
# Stage breakdown and scaling
# ---------------------------------------------------------------------------


def stage_breakdown(input_dir: Path, *, repeats: int) -> dict[str, Any]:
    entries = load_sanctions_csv(SANCTIONS) if SANCTIONS.exists() else []
    schema = load_schema()

    read = _time(lambda: read_raw_batch(input_dir, schema=schema), repeats)
    raw_records, assessments = read.pop("_result")

    profile_timing = _time(lambda: profile_batch(raw_records, assessments), repeats)
    profile_timing.pop("_result")

    stages_timing = _time(lambda: run_stages(input_dir), repeats)
    stages = stages_timing.pop("_result")
    records = stages["records"]
    payments = [record.payment for record in records if record.payment is not None]

    transform_timing = _time(lambda: build_star_schema(payments), repeats)
    transform_timing.pop("_result")

    index = ScreeningIndex.build(entries)
    screen_timing = _time(lambda: screen_payments_indexed(payments, index), repeats)
    screening = screen_timing.pop("_result")

    report_timing = _time(lambda: build_report(records, entries), repeats)
    report_timing.pop("_result")

    total = stages_timing["median_seconds"] + transform_timing["median_seconds"] + screen_timing["median_seconds"]
    return {
        "messages": len(raw_records),
        "accepted_payments": len(payments),
        "stages": {
            "ingest_and_detect": read,
            "profile": profile_timing,
            "ingest_profile_clean_validate_dedupe": stages_timing,
            "transform_star_schema": transform_timing,
            "screen": screen_timing,
            "build_report_end_to_end": report_timing,
        },
        "end_to_end_median_seconds": round(total, 6),
        "end_to_end_throughput_messages_per_second": round(len(raw_records) / total, 1) if total else None,
        "screening_candidates": len(screening.candidates),
        "note": (
            "Stage timings are measured independently and therefore overlap: "
            "'ingest_profile_clean_validate_dedupe' already contains ingest and profile. The "
            "end-to-end figure sums the three non-overlapping phases."
        ),
    }


def scaling_curve(sizes: Sequence[int], *, seed: int, repeats: int, work_dir: Path) -> list[dict[str, Any]]:
    entries = load_sanctions_csv(SANCTIONS) if SANCTIONS.exists() else []
    rows: list[dict[str, Any]] = []
    for size in sizes:
        batch_dir = work_dir / f"scale-{size}"
        generation = _time(
            lambda size=size, batch_dir=batch_dir: generate_batch(
                batch_dir, GeneratorConfig(count=size, seed=seed)
            ),
            1,
        )
        generation.pop("_result")
        emitted = len(discover(batch_dir))

        measured = _time(
            lambda batch_dir=batch_dir: build_report(run_stages(batch_dir)["records"], entries),
            repeats,
        )
        report = measured.pop("_result")
        median = measured["median_seconds"]
        rows.append(
            {
                "requested_count": size,
                "messages_ingested": emitted,
                "generation_seconds": generation["median_seconds"],
                "pipeline_median_seconds": median,
                "pipeline_min_seconds": measured["min_seconds"],
                "pipeline_max_seconds": measured["max_seconds"],
                "spread_ratio": measured["spread_ratio"],
                "throughput_messages_per_second": round(emitted / median, 1) if median else None,
                "microseconds_per_message": round(median / emitted * 1_000_000, 1) if emitted else None,
                "accepted": report["accepted"],
                "quarantined": report["quarantined"],
                "duplicates": report["duplicates"],
                "conflicts": report["conflicts"],
                "repairs_applied": report["repairs_applied"],
            }
        )
    return rows


def blocking_experiment(input_dir: Path, *, repeats: int) -> dict[str, Any]:
    """Screening with the trigram index versus the full cross product."""
    if not SANCTIONS.exists():
        return {"skipped": "no sanctions snapshot"}
    entries = load_sanctions_csv(SANCTIONS)
    records = run_stages(input_dir)["records"]
    payments = [record.payment for record in records if record.payment is not None]
    index = ScreeningIndex.build(entries)

    blocked = _time(lambda: screen_payments_indexed(payments, index), repeats)
    blocked_run = blocked.pop("_result")

    # Force the full cross product by making every reference variant a candidate.
    class NoBlocking(ScreeningIndex):
        def candidates(self, *keys: str) -> set[tuple[int, int]]:
            return set(self.variants)

    unblocked_index = NoBlocking(
        entries=index.entries, postings=index.postings, variants=index.variants
    )
    unblocked = _time(lambda: screen_payments_indexed(payments, unblocked_index), repeats)
    unblocked_run = unblocked.pop("_result")

    return {
        "parties_screened": blocked_run.parties_screened,
        "reference_name_variants": blocked_run.reference_variants,
        "with_blocking": {
            "pairs_scored": blocked_run.pairs_scored,
            "median_seconds": blocked["median_seconds"],
            "candidates": len(blocked_run.candidates),
        },
        "without_blocking": {
            "pairs_scored": unblocked_run.pairs_scored,
            "median_seconds": unblocked["median_seconds"],
            "candidates": len(unblocked_run.candidates),
        },
        "pair_reduction_ratio": round(blocked_run.reduction_ratio, 6),
        "speedup": round(unblocked["median_seconds"] / blocked["median_seconds"], 2)
        if blocked["median_seconds"]
        else None,
        "identical_candidate_count": len(blocked_run.candidates) == len(unblocked_run.candidates),
        "note": (
            "Candidate counts must match. Blocking is an exactness-preserving optimisation: if it "
            "changed the result it would be a recall bug, not a speedup."
        ),
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(description="Measure PayTrace performance.")
    parser.add_argument("--input", type=Path, default=Path("data/generated"))
    parser.add_argument("--output", type=Path, default=Path("output/benchmark.json"))
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--sizes", type=int, nargs="*", default=[1000, 4000, 12000])
    parser.add_argument("--seed", type=int, default=20261101)
    parser.add_argument("--work-dir", type=Path, default=Path("output/benchmark_input"))
    parser.add_argument("--skip-scaling", action="store_true")
    parser.add_argument("--skip-cost", action="store_true")
    parser.add_argument("--max-workers", type=int, default=8)
    args = parser.parse_args()

    print(f"Benchmarking on {platform.platform()} / Python {platform.python_version()}")
    result: dict[str, Any] = {
        "measured_at": datetime.now(timezone.utc).isoformat(),
        "environment": {
            "python": platform.python_version(),
            "implementation": platform.python_implementation(),
            "platform": platform.platform(),
            "processor": platform.processor(),
            "logical_cpus": os.cpu_count(),
        },
        "methodology": (
            "Each figure is the median of repeated in-process runs with min/max reported. "
            "Generation and filesystem writes are timed separately from compute. No database "
            "server is involved. These are single-machine batch measurements and are not "
            "p95 latency, streaming throughput, or a production capacity claim."
        ),
        "repeats": args.repeats,
        "warmup": (
            "One untimed pass precedes every measurement, so first-touch filesystem and "
            "antivirus-scan cost on freshly written files is excluded. That cost belongs to "
            "creating the batch, not to processing it."
        ),
    }

    print("  stage breakdown...")
    result["stage_breakdown"] = stage_breakdown(args.input, repeats=args.repeats)
    print(
        f"    {result['stage_breakdown']['end_to_end_throughput_messages_per_second']} messages/s "
        f"on {result['stage_breakdown']['messages']} messages"
    )

    print("  blocking experiment...")
    result["blocking"] = blocking_experiment(args.input, repeats=args.repeats)
    if "speedup" in result["blocking"]:
        print(
            f"    blocking: {result['blocking']['speedup']}x faster, "
            f"{result['blocking']['pair_reduction_ratio']:.4f} pair reduction, "
            f"identical candidates={result['blocking']['identical_candidate_count']}"
        )

    if not args.skip_cost:
        print("  COST experiment...")
        result["cost_experiment"] = cost_experiment(
            args.input, repeats=max(3, args.repeats // 2), max_workers=args.max_workers
        )
        print(f"    {result['cost_experiment'].get('verdict', '')}")

    if not args.skip_scaling:
        print(f"  scaling curve {args.sizes}...")
        result["scaling_curve"] = scaling_curve(
            args.sizes, seed=args.seed, repeats=max(3, args.repeats // 2), work_dir=args.work_dir
        )
        for row in result["scaling_curve"]:
            print(
                f"    {row['messages_ingested']:>6} messages: "
                f"{row['pipeline_median_seconds']:.3f}s = "
                f"{row['throughput_messages_per_second']:>7} msg/s "
                f"({row['microseconds_per_message']} us/message)"
            )

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(f"Wrote {args.output}")


if __name__ == "__main__":
    mp.freeze_support()
    main()
