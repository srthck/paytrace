"""``paytrace`` command line interface.

The headline command is ``paytrace run-all``. It executes every one of the ten
mandatory data-engineering stages against a freshly generated, labelled batch
and writes every artefact a marker or reviewer needs, including the measured
quality scorecard and a working dashboard. One command, no services, no
credentials, no manual steps.

Each stage is also available on its own, because "it only works as one opaque
script" is not a defence of a pipeline.
"""

from __future__ import annotations

import argparse
import json
import platform
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Sequence

from . import defects as defects_module
from .clock import BATCH_ANCHOR
from .dashboard import write_dashboard
from .evaluation import evaluate, render_markdown as render_scorecard
from .generators import GeneratorConfig, generate_batch, load_manifest
from .lineage import build_run_event, run_id_for, write_lineage
from .models import ScreeningCandidate
from .pipeline import build_report, run_stages
from .profiling import render_markdown as render_profile_markdown
from .screening import DEFAULT_THRESHOLD, load_sanctions_csv, synthetic_entries, threshold_sweep
from .transform import FxTable
from .warehouse import SqliteWarehouse, verify_idempotency

DEFAULT_SANCTIONS = Path("data/reference/uk_sanctions_snapshot.synthetic.csv")
DEFAULT_FX = Path("data/reference/fx_rates.pinned.csv")


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, set):
        return sorted(value)
    raise TypeError(f"not serialisable: {type(value).__name__}")


def _write_json(path: Path, payload: Any) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, default=_jsonable), encoding="utf-8")
    return path


def _load_entries(path: Path | None):
    candidate = path or DEFAULT_SANCTIONS
    if candidate and Path(candidate).exists():
        return load_sanctions_csv(Path(candidate))
    return synthetic_entries()


def _load_fx(path: Path | None) -> FxTable:
    candidate = path or DEFAULT_FX
    if candidate and Path(candidate).exists():
        return FxTable.load(Path(candidate))
    return FxTable.default()


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_generate(args: argparse.Namespace) -> int:
    manifest = generate_batch(
        args.output,
        GeneratorConfig(
            count=args.count,
            seed=args.seed,
            fault_rate=args.fault_rate,
            duplicate_rate=args.duplicate_rate,
            conflict_rate=args.conflict_rate,
            iso_share=args.iso_share,
            screening_hit_rate=args.screening_hit_rate,
            window_days=args.window_days,
            clean=args.clean,
        ),
    )
    totals = manifest["totals"]
    print(f"Generated {totals['files_emitted']} messages into {args.output}")
    print(
        f"  {totals['files_with_injected_defects']} files carry injected defects "
        f"({totals['injected_defect_instances']} instances across "
        f"{len(manifest['injected_defect_counts'])} classes)"
    )
    print(f"  expected dispositions: {manifest['expected_dispositions']}")
    print(f"  ground truth: {args.output}/_manifest.json  sha256={manifest['manifest_sha256'][:16]}...")
    return 0


def cmd_profile(args: argparse.Namespace) -> int:
    stages = run_stages(args.input)
    profile = stages["profile"]
    _write_json(args.output, profile.as_dict())
    summary = profile.summary
    print(f"Profiled {summary['messages_profiled']} messages -> {args.output}")
    print(
        f"  {summary['distinct_defect_classes_observed']} defect classes, "
        f"{summary['defect_instances_observed']} instances"
    )
    benford = profile.benford
    if benford.get("sample_size"):
        print(f"  Benford first-digit MAD {benford['mean_absolute_deviation']} ({benford['mad_verdict']})")
    if args.markdown:
        Path(args.markdown).write_text(render_profile_markdown(profile), encoding="utf-8")
        print(f"  markdown tables -> {args.markdown}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    stages = run_stages(args.input)
    report = build_report(
        stages["records"],
        _load_entries(args.sanctions_csv),
        threshold=args.threshold,
        fx=_load_fx(args.fx_csv),
    )
    report.pop("_star", None)
    report["source_inventory"] = stages["inventory"]
    report["batch_fingerprint"] = stages["batch_fingerprint"]
    _write_json(args.output, report)
    print(
        f"received={report['received']} accepted={report['accepted']} "
        f"quarantined={report['quarantined']} duplicates={report['duplicates']} "
        f"conflicts={report['conflicts']} repairs={report['repairs_applied']} -> {args.output}"
    )
    return 0


def cmd_defects(args: argparse.Namespace) -> int:
    if args.json:
        print(json.dumps(defects_module.summary(), indent=2))
    else:
        print(defects_module.markdown_table())
        print()
        print(json.dumps(defects_module.summary(), indent=2))
    return 0


def cmd_run_all(args: argparse.Namespace) -> int:
    """Execute all ten mandatory stages and write every artefact."""
    started = time.perf_counter()
    started_at = datetime.now(timezone.utc).isoformat()
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    steps: list[tuple[str, str]] = []

    def step(number: int, title: str, detail: str) -> None:
        steps.append((f"{number:02d}", f"{title}: {detail}"))
        print(f"  [{number:>2}/10] {title:<26} {detail}")

    print(f"PayTrace run-all -> {output_dir}")

    # ---- 1. ingestion (generate the defined source, then read it) --------
    if args.generate:
        manifest = generate_batch(
            args.input,
            GeneratorConfig(
                count=args.count,
                seed=args.seed,
                fault_rate=args.fault_rate,
                iso_share=args.iso_share,
            ),
        )
    else:
        manifest = load_manifest(args.input)

    stages = run_stages(args.input)
    records = stages["records"]
    profile = stages["profile"]
    inventory = stages["inventory"]
    fingerprint = stages["batch_fingerprint"]
    step(
        1,
        "Data ingestion",
        f"{inventory['files_discovered']} messages, {inventory['messages_by_rail']}, "
        f"{inventory['total_bytes']:,} bytes",
    )

    # ---- 2. profiling ----------------------------------------------------
    profile_path = _write_json(output_dir / "profile.json", profile.as_dict())
    step(
        2,
        "Data profiling",
        f"{profile.summary['distinct_defect_classes_observed']} defect classes, "
        f"{profile.summary['defect_instances_observed']} instances -> {profile_path.name}",
    )

    # ---- 3. cleaning -----------------------------------------------------
    report = build_report(
        records,
        _load_entries(args.sanctions_csv),
        threshold=args.threshold,
        fx=_load_fx(args.fx_csv),
    )
    star = report.pop("_star")
    cleaning_evidence = _build_cleaning_evidence(records, profile)
    cleaning_path = _write_json(output_dir / "cleaning_report.json", cleaning_evidence)
    step(
        3,
        "Data cleaning",
        f"{report['repairs_applied']} repairs on {report['records_repaired']} records, "
        f"{report['quarantined']} unrecoverable -> {cleaning_path.name}",
    )

    # ---- 4. transformation ----------------------------------------------
    step(
        4,
        "Data transformation",
        f"{len(star.provenance['transformations_applied'])} transformations, "
        f"{star.table_counts()['fact_payment_event']} fact rows",
    )

    # ---- 5. storage ------------------------------------------------------
    database_path = output_dir / "paytrace.sqlite"
    warehouse = SqliteWarehouse(database_path)
    if args.rebuild:
        warehouse.reset()
    warehouse.apply_schema()
    candidates = [ScreeningCandidate.model_validate(item) for item in report["screening"]]
    written = warehouse.persist_batch(
        records, candidates, star, received_at=BATCH_ANCHOR.isoformat()
    )
    idempotency = verify_idempotency(
        warehouse, records, candidates, star, received_at=BATCH_ANCHOR.isoformat()
    )
    step(
        5,
        "Data storage",
        f"{sum(warehouse.table_counts().values()):,} rows across "
        f"{len(warehouse.table_counts())} tables in {database_path.name}; "
        f"replay idempotent={idempotency['idempotent']}",
    )

    # ---- 6. database justification (documented, verified here) -----------
    step(6, "Database justification", "docs/06_DATABASE_JUSTIFICATION.md (exact-decimal + ACID upsert)")

    # ---- 7. schema design ------------------------------------------------
    snapshot = warehouse.gold_snapshot()
    snapshot["_dim_currency"] = warehouse.query(
        "SELECT currency, minor_units FROM dim_currency ORDER BY currency"
    )
    step(
        7,
        "Schema design",
        f"{len(snapshot['table_counts'])} tables, {len(snapshot['views'])} gold views "
        "-> docs/07_SCHEMA_DESIGN.md",
    )

    # ---- evaluation (the measured scorecard) -----------------------------
    evaluation_dict: dict[str, Any] | None = None
    if manifest:
        evaluation = evaluate(manifest, records, profile.per_record, candidates)
        evaluation_dict = evaluation.as_dict()
        _write_json(output_dir / "quality_scorecard.json", evaluation_dict)
        (output_dir / "quality_scorecard.md").write_text(
            "# Measured quality scorecard\n\n"
            f"Generator seed `{evaluation.verdict['generator_seed']}`, manifest "
            f"`{str(evaluation.verdict['manifest_sha256'])[:16]}...`\n\n"
            + render_scorecard(evaluation)
            + "\n",
            encoding="utf-8",
        )
        detection = evaluation_dict["detection"]["deterministic"]
        print(
            f"         scorecard              deterministic detection exact="
            f"{detection['exact_agreement']} (P={detection['micro_precision']}, "
            f"R={detection['micro_recall']}), disposition accuracy="
            f"{evaluation_dict['dispositions']['accuracy']}, screening recall="
            f"{evaluation_dict['screening']['recall']}"
        )

    # ---- 8. dashboard ----------------------------------------------------
    meta = {
        "generator_seed": (manifest or {}).get("config", {}).get("seed"),
        "generator_version": (manifest or {}).get("generator_version"),
        "manifest_sha256": (manifest or {}).get("manifest_sha256"),
        "batch_fingerprint": fingerprint,
        "batch_anchor": BATCH_ANCHOR.isoformat(),
        "idempotent": idempotency["idempotent"],
        "python": platform.python_version(),
        "platform": platform.platform(),
        "rendered_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }
    dashboard_path = write_dashboard(
        output_dir / "dashboard" / "index.html",
        snapshot,
        report,
        profile.as_dict(),
        evaluation_dict,
        meta,
    )
    step(
        8,
        "BI dashboard",
        f"7 pages, self-contained, {dashboard_path.stat().st_size // 1024} KiB -> "
        f"{dashboard_path.relative_to(output_dir)}",
    )

    # ---- 9. architecture / lineage --------------------------------------
    completed_at = datetime.now(timezone.utc).isoformat()
    event = build_run_event(
        run_id=run_id_for(fingerprint, meta["generator_seed"]),
        started_at=started_at,
        completed_at=completed_at,
        inventory=inventory,
        batch_fingerprint=fingerprint,
        report=report,
        warehouse_counts=warehouse.table_counts(),
        manifest=manifest,
        duration_seconds=time.perf_counter() - started,
    )
    lineage_path = write_lineage(output_dir / "lineage.json", event)
    step(
        9,
        "Architecture + lineage",
        f"{len(event['paytraceDatasetEdges'])} dataset edges, "
        f"{len(event['paytraceColumnLineage'])} column mappings -> {lineage_path.name}",
    )

    # ---- 10. distributed-processing justification ------------------------
    step(10, "Distributed processing", "justified as unnecessary; see docs/10_DISTRIBUTED_PROCESSING.md")

    # ---- screening threshold sweep (evidence for the chosen threshold) ---
    accepted_payments = [record.payment for record in records if record.payment is not None]
    if manifest:
        truth = {}
        for record in records:
            if record.payment is None:
                continue
            label = manifest["records"].get(record.source_name or "", {})
            truth[record.payment.business_payment_id] = bool(
                (label.get("screening_truth") or {}).get("expected_match")
            )
        sweep = threshold_sweep(accepted_payments, _load_entries(args.sanctions_csv), truth)
        _write_json(output_dir / "screening_threshold_sweep.json", sweep)

    report["source_inventory"] = inventory
    report["batch_fingerprint"] = fingerprint
    report["warehouse"] = {
        "engine": "sqlite",
        "path": str(database_path),
        "rows_written": written,
        "row_counts": warehouse.table_counts(),
        "idempotency": idempotency,
    }
    _write_json(output_dir / "pipeline_report.json", report)
    _write_json(output_dir / "gold_snapshot.json", snapshot)

    elapsed = time.perf_counter() - started
    _write_json(
        output_dir / "run_all_summary.json",
        {
            "completed_at": completed_at,
            "elapsed_seconds": round(elapsed, 3),
            "mandatory_stages": [{"stage": number, "evidence": text} for number, text in steps],
            # Only this run's own outputs. An unscoped rglob also swept up the
            # benchmark's generated input batches -- tens of thousands of
            # message files -- which inflated this summary to ~900 KB and
            # buried the artefacts it is supposed to list.
            "artefacts": sorted(
                str(path.relative_to(output_dir))
                for path in [
                    *output_dir.glob("*.json"),
                    *output_dir.glob("*.md"),
                    *output_dir.glob("*.sqlite"),
                    *(output_dir / "dashboard").glob("*.html"),
                ]
                if path.is_file()
            ),
        },
    )
    warehouse.close()
    print(f"Done in {elapsed:.2f}s. Open {dashboard_path} in a browser.")
    return 0


def _build_cleaning_evidence(records, profile) -> dict[str, Any]:
    """The before/after evidence the mandatory workflow asks for in point 3."""
    from collections import Counter

    before: Counter[str] = Counter()
    for codes in profile.per_record.values():
        before.update(codes)

    repaired: Counter[str] = Counter()
    by_rule: Counter[str] = Counter()
    examples: list[dict[str, str]] = []
    seen_rules: set[str] = set()
    for record in records:
        for repair in record.repairs:
            repaired[repair["defect_code"]] += 1
            by_rule[repair["rule_id"]] += 1
            if repair["rule_id"] not in seen_rules:
                seen_rules.add(repair["rule_id"])
                examples.append({**repair, "source_name": record.source_name or ""})

    quarantined = [record for record in records if record.disposition == "quarantined"]
    residual = Counter()
    for record in quarantined:
        residual.update(record.detected_defects)

    return {
        "question_answered": (
            "What was wrong with the original data, and what improved after cleaning?"
        ),
        "before_cleaning": {
            "defect_instances_by_class": dict(sorted(before.items())),
            "total_defect_instances": sum(before.values()),
            "records_with_at_least_one_defect": sum(1 for codes in profile.per_record.values() if codes),
            "records_profiled": len(profile.per_record),
        },
        "repaired_by_cleaning": {
            "defect_instances_repaired": dict(sorted(repaired.items())),
            "total_repairs": sum(repaired.values()),
            "by_rule": dict(sorted(by_rule.items())),
            "records_repaired": sum(1 for record in records if record.repairs),
        },
        "after_cleaning": {
            "records_accepted": sum(1 for record in records if record.disposition == "accepted"),
            "records_quarantined": len(quarantined),
            "residual_defects_in_quarantined_records": dict(sorted(residual.items())),
            "note": (
                "Residual defects are the unrecoverable ones. They are not repaired because every "
                "available repair would have had to invent a value: an absent amount, a blank "
                "party, an unparseable timestamp, or a lifecycle state outside the agreed set."
            ),
        },
        "worked_examples": examples,
        "principle": (
            "A repair is applied only when it is information-preserving and reversible from the "
            "recorded provenance. Everything else is quarantined with a reason, because in "
            "payments a wrong value is more expensive than a missing one."
        ),
    }


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="paytrace",
        description="Reproducible payment data engineering with measured data quality.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    generate = subparsers.add_parser("generate", help="Emit a labelled synthetic batch.")
    generate.add_argument("--output", type=Path, default=Path("data/generated"))
    generate.add_argument("--count", type=int, default=1000)
    generate.add_argument("--seed", type=int, default=20261101)
    generate.add_argument("--fault-rate", type=float, default=0.18)
    generate.add_argument("--duplicate-rate", type=float, default=0.04)
    generate.add_argument("--conflict-rate", type=float, default=0.015)
    generate.add_argument("--iso-share", type=float, default=0.10)
    generate.add_argument("--screening-hit-rate", type=float, default=0.012)
    generate.add_argument("--window-days", type=int, default=14)
    generate.add_argument("--clean", action="store_true")
    generate.set_defaults(func=cmd_generate)

    profile = subparsers.add_parser("profile", help="Profile a raw batch before cleaning.")
    profile.add_argument("--input", type=Path, default=Path("data/generated"))
    profile.add_argument("--output", type=Path, default=Path("output/profile.json"))
    profile.add_argument("--markdown", type=Path, default=None)
    profile.set_defaults(func=cmd_profile)

    run = subparsers.add_parser("run", help="Run the batch pipeline.")
    run.add_argument("--input", type=Path, default=Path("data/samples"))
    run.add_argument("--output", type=Path, default=Path("output/pipeline_report.json"))
    run.add_argument("--sanctions-csv", type=Path, default=None)
    run.add_argument("--fx-csv", type=Path, default=None)
    run.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    run.set_defaults(func=cmd_run)

    run_all = subparsers.add_parser(
        "run-all", help="Execute all ten mandatory stages and write every artefact."
    )
    run_all.add_argument("--input", type=Path, default=Path("data/generated"))
    run_all.add_argument("--output-dir", type=Path, default=Path("output"))
    run_all.add_argument("--count", type=int, default=1000)
    run_all.add_argument("--seed", type=int, default=20261101)
    run_all.add_argument("--fault-rate", type=float, default=0.18)
    run_all.add_argument("--iso-share", type=float, default=0.10)
    run_all.add_argument("--sanctions-csv", type=Path, default=None)
    run_all.add_argument("--fx-csv", type=Path, default=None)
    run_all.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    run_all.add_argument(
        "--no-generate", dest="generate", action="store_false", help="Use the batch already present."
    )
    run_all.add_argument(
        "--no-rebuild", dest="rebuild", action="store_false", help="Keep the existing warehouse."
    )
    run_all.set_defaults(func=cmd_run_all, generate=True, rebuild=True)

    taxonomy = subparsers.add_parser("defects", help="Print the defect taxonomy.")
    taxonomy.add_argument("--json", action="store_true")
    taxonomy.set_defaults(func=cmd_defects)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
