"""Stage 1: ingestion.

Ingestion reads a defined source directory and produces one immutable
:class:`~paytrace.profiling.RawRecord` per message. It does exactly three
things, and deliberately nothing else:

* reads the bytes exactly as they arrived,
* fingerprints them with SHA-256 before anything can mutate them, and
* attempts a *lenient* parse so the profiler can see malformed records as data
  rather than as exceptions.

No validation, no cleaning, no rejection happens here. That separation is what
makes the raw layer replayable: every later stage is a pure function of these
bytes, so a bug fixed in the cleaner can be re-run over the original batch
without re-fetching anything from the source.

The hash is computed on arrival rather than after parsing because the hash is
the identity used for duplicate detection and for the Bronze uniqueness
constraint. Hashing a re-serialised record would make two byte-different
messages collide and hide a genuine source disagreement.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable

from .cleaning import RecordAssessment, assess_upi_payload
from .identifiers import payload_hash
from .profiling import RawRecord

#: File extensions recognised as ingestible, mapped to their rail.
RAIL_BY_SUFFIX = {".json": "UPI", ".xml": "ISO20022"}

#: Files skipped without comment. The ground-truth manifest lives beside the
#: batch and must never be ingested as a payment message.
RESERVED_NAMES = frozenset({"_manifest.json"})


def discover(input_dir: Path) -> list[Path]:
    """List ingestible files in a stable, reproducible order."""
    paths = [
        path
        for path in sorted(Path(input_dir).iterdir())
        if path.is_file()
        and path.suffix.lower() in RAIL_BY_SUFFIX
        and path.name not in RESERVED_NAMES
    ]
    return paths


def read_raw_batch(
    input_dir: Path,
    *,
    schema=None,
) -> tuple[list[RawRecord], dict[str, RecordAssessment]]:
    """Read a batch and assess every record with the deterministic detector.

    Returns the raw records and, keyed by filename, the detection/repair
    outcome for each. XML records are assessed against the pinned XSD, which is
    loaded lazily so that a pure-JSON batch does not pay for schema parsing.
    """
    records: list[RawRecord] = []
    assessments: dict[str, RecordAssessment] = {}
    iso_schema = schema

    for path in discover(input_dir):
        payload = path.read_bytes()
        rail = RAIL_BY_SUFFIX[path.suffix.lower()]
        digest = payload_hash(payload)

        logical_id: str | None = None
        if rail == "UPI":
            assessment = assess_upi_payload(payload)
            parsed = None
            parse_error = None
            try:
                candidate = json.loads(payload.decode("utf-8"))
                if isinstance(candidate, dict):
                    parsed = candidate
                    identifier = candidate.get("txn_id")
                    logical_id = str(identifier).strip() or None if identifier else None
                else:
                    parse_error = "payload_not_an_object"
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                parse_error = type(exc).__name__
        else:
            from .validation import assess_iso_payload, load_schema

            if iso_schema is None:
                iso_schema = load_schema()
            assessment = assess_iso_payload(payload, iso_schema)
            parsed = None
            parse_error = assessment.quarantine_reason
            if assessment.cleaned:
                message_id = assessment.cleaned.get("msg_id")
                end_to_end = assessment.cleaned.get("end_to_end_id")
                if message_id:
                    logical_id = f"{message_id}|{end_to_end or ''}"

        records.append(
            RawRecord(
                name=path.name,
                rail=rail,
                payload=payload,
                payload_hash=digest,
                parsed=parsed,
                parse_error=parse_error,
                logical_id=logical_id,
            )
        )
        assessments[path.name] = assessment

    return records, assessments


def source_inventory(input_dir: Path) -> dict[str, object]:
    """Describe the ingested source: what arrived, in what shape, how big."""
    paths = discover(input_dir)
    by_rail: dict[str, int] = {}
    total_bytes = 0
    for path in paths:
        rail = RAIL_BY_SUFFIX[path.suffix.lower()]
        by_rail[rail] = by_rail.get(rail, 0) + 1
        total_bytes += path.stat().st_size
    return {
        "source_directory": str(input_dir),
        "files_discovered": len(paths),
        "messages_by_rail": dict(sorted(by_rail.items())),
        "total_bytes": total_bytes,
        "mean_message_bytes": round(total_bytes / len(paths), 1) if paths else 0,
        "ingestion_order": "lexicographic by filename, for reproducibility",
        "hash_algorithm": "SHA-256 over the arrival bytes, before any parsing",
    }


def batch_fingerprint(records: Iterable[RawRecord]) -> str:
    """Order-independent fingerprint of a whole batch.

    Hashing the sorted per-message hashes means the fingerprint identifies the
    *content* of the batch, not the order it happened to be read in. Two runs
    that agree on this value provably ingested identical bytes, which is what
    lets the lineage record assert reproducibility.
    """
    import hashlib

    digest = hashlib.sha256()
    for value in sorted(record.payload_hash for record in records):
        digest.update(value.encode("ascii"))
    return digest.hexdigest()
