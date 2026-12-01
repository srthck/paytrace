"""Batch pipeline orchestration.

Stage order is load-bearing and is the same on every run:

``ingest -> profile -> clean -> validate -> canonicalise -> deduplicate ->
transform -> screen -> store -> serve``

Cleaning sits before validation so the quarantine rate measures genuinely
unrecoverable data rather than formatting variance. Profiling sits before
cleaning so the published "before" figures describe the source, not our own
output. Deduplication sits after canonicalisation because duplicate identity is
a property of the *business event*, not of the bytes: two messages that differ
only in field order are the same delivery, and two that share an identity but
differ in amount are not a duplicate at all.

Every disposition is mutually exclusive and every received message gets exactly
one, so the counts always add up to the number of messages ingested. That
invariant is asserted in :func:`build_report`, because a quality report whose
own arithmetic does not close cannot be trusted about anything else.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any, Sequence

from .clock import BATCH_ANCHOR
from .ingestion import batch_fingerprint, read_raw_batch, source_inventory
from .models import PipelineRecord, PipelineReport, SanctionsEntry
from .profiling import profile_batch
from .screening import (
    DEFAULT_THRESHOLD,
    ScreeningIndex,
    load_sanctions_csv,
    screen_payments_indexed,
    synthetic_entries,
)
from .transform import FxTable, build_star_schema, reconciliation_from_star
from .validation import load_schema, validate_pacs008, validate_upi


def ingest(input_dir: Path) -> list[PipelineRecord]:
    """Ingest, clean, validate and classify a batch. Kept for direct callers."""
    return run_stages(input_dir)["records"]


def run_stages(input_dir: Path) -> dict[str, Any]:
    """Execute ingest -> profile -> clean -> validate -> deduplicate.

    Returns the raw records, the profile, and the classified pipeline records,
    so callers can inspect any intermediate stage rather than only the summary.
    """
    schema = load_schema()
    raw_records, assessments = read_raw_batch(input_dir, schema=schema)
    profile = profile_batch(raw_records, assessments)

    records: list[PipelineRecord] = []
    seen_events: dict[str, str] = {}

    for raw in raw_records:
        assessment = assessments[raw.name]
        detected = profile.per_record.get(raw.name, sorted(assessment.detected))
        repairs = [repair.as_dict() for repair in assessment.repairs]

        # The detector already ran during ingestion; reuse its outcome rather
        # than parsing, repairing and XSD-validating every message a second time.
        result = (
            validate_upi(raw.payload, assessment)
            if raw.rail == "UPI"
            else validate_pacs008(raw.payload, schema, assessment)
        )

        if not result.accepted or result.payment is None:
            records.append(
                PipelineRecord(
                    source_message_id=result.source_message_id,
                    rail=raw.rail,
                    disposition="quarantined",
                    payload_hash=raw.payload_hash,
                    payload=raw.payload,
                    reason=result.reason,
                    source_name=raw.name,
                    detected_defects=detected,
                    repairs=repairs,
                    flags=assessment.flags,
                )
            )
            continue

        payment = result.payment
        previous_hash = seen_events.get(payment.event_id)
        if previous_hash == raw.payload_hash:
            disposition = "duplicate-delivery"
            reason = None
            detected = sorted({*detected, "DUPLICATE_EXACT"})
        elif previous_hash is not None:
            disposition = "conflicting-delivery"
            reason = "conflicting_payload_hash"
            detected = sorted({*detected, "DUPLICATE_CONFLICT"})
        else:
            disposition = "accepted"
            reason = None
            seen_events[payment.event_id] = raw.payload_hash
        # Uniqueness is a batch-level property, so the duplicate codes can only
        # be assigned here, after canonicalisation. Feeding them back into the
        # profile keeps a single per-record defect view for the evaluator.
        profile.per_record[raw.name] = detected

        records.append(
            PipelineRecord(
                source_message_id=result.source_message_id,
                rail=payment.rail,
                disposition=disposition,
                payload_hash=raw.payload_hash,
                payload=raw.payload,
                reason=reason,
                payment=payment if disposition == "accepted" else None,
                source_name=raw.name,
                detected_defects=detected,
                repairs=repairs,
                flags=assessment.flags,
            )
        )

    # Duplicate codes were only assignable after canonicalisation, so the
    # dimension scores are rebuilt from the final per-record defect view.
    profile.recompute_aggregates(total=len(raw_records))

    return {
        "raw_records": raw_records,
        "assessments": assessments,
        "profile": profile,
        "records": records,
        "inventory": source_inventory(input_dir),
        "batch_fingerprint": batch_fingerprint(raw_records),
    }


def build_report(
    records: Sequence[PipelineRecord],
    sanctions_entries: Sequence[SanctionsEntry] | None = None,
    *,
    threshold: float = DEFAULT_THRESHOLD,
    fx: FxTable | None = None,
) -> dict[str, Any]:
    """Summarise a classified batch, including transformation and screening."""
    accepted = [record.payment for record in records if record.payment is not None]
    entries = list(sanctions_entries) if sanctions_entries is not None else synthetic_entries()

    star = build_star_schema(accepted, fx=fx)
    screening = screen_payments_indexed(
        accepted, ScreeningIndex.build(entries), threshold=threshold
    )

    quarantine_reasons = Counter(
        record.reason or "unknown" for record in records if record.disposition == "quarantined"
    )
    defect_counts: Counter[str] = Counter()
    for record in records:
        defect_counts.update(record.detected_defects)

    report = PipelineReport(
        received=len(records),
        accepted=sum(record.disposition == "accepted" for record in records),
        quarantined=sum(record.disposition == "quarantined" for record in records),
        duplicates=sum(record.disposition == "duplicate-delivery" for record in records),
        conflicts=sum(record.disposition == "conflicting-delivery" for record in records),
        payments_by_rail=dict(Counter(payment.rail for payment in accepted)),
        amounts_by_currency={
            currency: str(
                sum(payment.amount for payment in accepted if payment.currency == currency)
            )
            for currency in sorted({payment.currency for payment in accepted})
        },
        quarantine_reasons=dict(sorted(quarantine_reasons.items())),
        screening_candidates=len(screening.candidates),
        screening_reviews=sum(
            1 for candidate in screening.candidates if candidate.disposition == "review"
        ),
        repairs_applied=sum(len(record.repairs) for record in records),
        records_repaired=sum(1 for record in records if record.repairs),
        defects_detected=dict(sorted(defect_counts.items())),
    )

    # The disposition counts partition the batch. If this ever fails, every
    # downstream rate is wrong, so it is an assertion rather than a warning.
    total = report.accepted + report.quarantined + report.duplicates + report.conflicts
    assert total == report.received, (
        f"disposition counts do not partition the batch: {total} != {report.received}"
    )

    return {
        **report.model_dump(),
        "reconciliation": reconciliation_from_star(star),
        "screening": [candidate.model_dump() for candidate in screening.candidates],
        "screening_run": screening.as_dict(),
        "star_schema": star.provenance,
        "_star": star,
    }


def run(
    input_dir: Path,
    database_url: str | None = None,
    sanctions_path: Path | None = None,
    *,
    include_profile: bool = False,
) -> dict[str, Any]:
    """Run the batch pipeline end to end and return the report."""
    stages = run_stages(input_dir)
    records = stages["records"]
    entries = load_sanctions_csv(sanctions_path) if sanctions_path else synthetic_entries()
    report = build_report(records, entries)

    if database_url:
        from .models import ScreeningCandidate
        from .storage import PostgresRepository, connect_postgres

        with connect_postgres(database_url) as connection:
            PostgresRepository(connection).persist(
                records,
                [ScreeningCandidate.model_validate(item) for item in report["screening"]],
            )

    report.pop("_star", None)
    if include_profile:
        report["profile"] = stages["profile"].as_dict()
        report["source_inventory"] = stages["inventory"]
        report["batch_fingerprint"] = stages["batch_fingerprint"]
    return report


def _jsonable(value: Any) -> Any:
    from datetime import datetime as _dt
    from decimal import Decimal as _dec

    if isinstance(value, _dec):
        return str(value)
    if isinstance(value, _dt):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, set):
        return sorted(value)
    raise TypeError(f"not serialisable: {type(value).__name__}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Run the PayTrace batch pipeline.")
    parser.add_argument("--input", type=Path, default=Path("data/samples"))
    parser.add_argument("--output", type=Path, default=Path("output/pipeline_report.json"))
    parser.add_argument("--database-url", default=None, help="Optional PostgreSQL connection URL.")
    parser.add_argument("--sanctions-csv", type=Path, default=None)
    parser.add_argument("--profile", action="store_true", help="Include the raw-data profile.")
    args = parser.parse_args()

    result = run(args.input, args.database_url, args.sanctions_csv, include_profile=args.profile)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(result, indent=2, default=_jsonable), encoding="utf-8"
    )
    print(
        f"{args.output}  received={result['received']} accepted={result['accepted']} "
        f"quarantined={result['quarantined']} duplicates={result['duplicates']} "
        f"conflicts={result['conflicts']} repairs={result['repairs_applied']}"
    )
