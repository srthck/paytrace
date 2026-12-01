"""Run and column-level lineage, emitted in an OpenLineage-shaped envelope.

Lineage here is not decoration. Three questions get asked of a payment
warehouse the moment anyone trusts it, and none of them can be answered from
the code alone:

* *Where did this column come from?* -- answered by the column-level map below,
  which names the source field and the transformation for every column in the
  gold layer.
* *Was this number produced by the code I am looking at?* -- answered by the
  input fingerprint plus the generator seed: the same seed and the same code
  reproduce the same bytes, so a mismatch is detectable rather than arguable.
* *What else is affected if this input was wrong?* -- answered by walking the
  dataset edges forward from the input.

The envelope follows the OpenLineage ``RunEvent`` shape (``eventType``, ``run``,
``job``, ``inputs``, ``outputs``, with facets) so it can be posted to a
compatible backend such as Marquez without translation. It is deliberately
emitted as a file rather than over HTTP: a coursework pipeline should not
require a running collector to produce its own provenance.
"""

from __future__ import annotations

import hashlib
import json
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

OPENLINEAGE_PRODUCER = "https://github.com/paytrace-global/paytrace/tree/main/src/paytrace"
NAMESPACE = "paytrace"

#: Column-level lineage: output column -> (source, transformation ids, note).
#:
#: Kept as data rather than prose so it can be asserted in a test. A lineage
#: document that nothing checks drifts from the code within one sprint.
COLUMN_LINEAGE: dict[str, dict[str, Any]] = {
    "silver_payment.business_payment_id": {
        "inputs": ["upi.txn_id", "iso20022.GrpHdr.MsgId", "iso20022.PmtId.EndToEndId"],
        "transformations": ["T01"],
        "note": "SHA-256 over (rail, source identifiers); deterministic, so replay reproduces it.",
    },
    "silver_payment.amount_minor_units": {
        "inputs": ["upi.amount", "iso20022.IntrBkSttlmAmt"],
        "transformations": ["R20", "R21", "R22", "R23", "T04"],
        "note": "Repaired numeric string -> exact Decimal -> integer minor units. No float at any step.",
    },
    "silver_payment.currency": {
        "inputs": ["upi.currency", "iso20022.IntrBkSttlmAmt@Ccy"],
        "transformations": ["R10", "R11"],
        "note": "Case-folded and alias-mapped, then checked against the pinned ISO 4217 allowlist.",
    },
    "silver_payment.debtor_token": {
        "inputs": ["upi.payer_vpa", "iso20022.Dbtr.Nm"],
        "transformations": ["R01", "R50", "T02"],
        "note": "Lower-cased identifier, then keyed pseudonym. Not production cryptography.",
    },
    "silver_payment_event.occurred_at": {
        "inputs": ["upi.timestamp", "iso20022.GrpHdr.CreDtTm"],
        "transformations": ["R40", "R41", "R42", "T03"],
        "note": "Multi-format parse, then UTC normalisation using the pinned +05:30 source offset.",
    },
    "silver_payment_event.status": {
        "inputs": ["upi.status", "<derived>"],
        "transformations": ["R12"],
        "note": "Vendor synonym -> canonical state. ISO 20022 yields RECEIVED, never SUCCESS.",
    },
    "fact_payment_event.amount_reporting_gbp": {
        "inputs": ["silver_payment_event.amount_minor_units", "reference.fx_rates_pinned"],
        "transformations": ["T05"],
        "note": "Pinned illustrative rate. Comparable within a batch; not a market valuation.",
    },
    "fact_payment_event.payer_events_prior_24h": {
        "inputs": ["silver_payment_event.debtor_token", "silver_payment_event.occurred_at"],
        "transformations": ["T08"],
        "note": "Strictly past-exclusive window: computed before the row is appended, so no leakage.",
    },
    "fact_payment_event.is_near_threshold": {
        "inputs": ["silver_payment_event.amount_minor_units", "config.structuring_thresholds"],
        "transformations": ["T09"],
        "note": "Amount in [0.95 x ceiling, ceiling). A triage signal, not an allegation.",
    },
    "silver_screening_candidate.score": {
        "inputs": ["silver_payment.debtor_name", "silver_payment.creditor_name", "reference.sanctions_snapshot"],
        "transformations": ["S01-blocking", "S02-confusable-fold", "S03-similarity"],
        "note": "Best of suffix-stripped and full-form similarity; 1.0 for exact, alias or folded equality.",
    },
    "gold_payment_reconciliation.total_amount_minor_units": {
        "inputs": ["silver_payment.amount_minor_units"],
        "transformations": ["T10"],
        "note": "Summed on the INTEGER column only, grouped by rail and currency. Never cross-currency.",
    },
    "bronze_detected_defect.defect_code": {
        "inputs": ["<raw payload>"],
        "transformations": ["profiling", "cleaning"],
        "note": "Emitted by the deterministic detector and the batch-level statistical detectors.",
    },
}

#: Forward edges, for impact analysis.
DATASET_EDGES: tuple[tuple[str, str], ...] = (
    ("source.upi_json", "bronze_raw_payment_message"),
    ("source.iso20022_xml", "bronze_raw_payment_message"),
    ("bronze_raw_payment_message", "bronze_detected_defect"),
    ("bronze_raw_payment_message", "bronze_applied_repair"),
    ("bronze_raw_payment_message", "silver_payment"),
    ("silver_payment", "silver_payment_event"),
    ("silver_payment", "silver_screening_candidate"),
    ("reference.sanctions_snapshot", "silver_screening_candidate"),
    ("silver_payment_event", "fact_payment_event"),
    ("reference.fx_rates_pinned", "fact_payment_event"),
    ("silver_payment", "dim_payment"),
    ("silver_payment", "dim_party"),
    ("silver_payment_event", "dim_date"),
    ("fact_payment_event", "gold_payment_activity"),
    ("fact_payment_event", "gold_payment_status_summary"),
    ("fact_payment_event", "gold_payment_daily_volume"),
    ("fact_payment_event", "gold_hourly_profile"),
    ("fact_payment_event", "gold_risk_signals"),
    ("silver_payment", "gold_payment_reconciliation"),
    ("bronze_raw_payment_message", "gold_data_quality_summary"),
    ("bronze_detected_defect", "gold_defect_profile"),
    ("bronze_applied_repair", "gold_repair_summary"),
    ("silver_screening_candidate", "gold_screening_review"),
    ("dim_party", "gold_party_concentration"),
)


def downstream_of(dataset: str) -> list[str]:
    """Every dataset reachable from ``dataset``, for impact analysis."""
    reached: list[str] = []
    frontier = [dataset]
    seen = {dataset}
    while frontier:
        current = frontier.pop()
        for source, target in DATASET_EDGES:
            if source == current and target not in seen:
                seen.add(target)
                reached.append(target)
                frontier.append(target)
    return sorted(reached)


def _dataset(name: str, *, fields: Sequence[str] = ()) -> dict[str, Any]:
    entry: dict[str, Any] = {"namespace": NAMESPACE, "name": name}
    if fields:
        entry["facets"] = {
            "schema": {
                "_producer": OPENLINEAGE_PRODUCER,
                "fields": [{"name": field} for field in fields],
            }
        }
    return entry


def build_run_event(
    *,
    run_id: str,
    started_at: str,
    completed_at: str,
    inventory: Mapping[str, Any],
    batch_fingerprint: str,
    report: Mapping[str, Any],
    warehouse_counts: Mapping[str, int],
    manifest: Mapping[str, Any] | None,
    duration_seconds: float,
) -> dict[str, Any]:
    """Assemble one OpenLineage-shaped COMPLETE RunEvent for the batch."""
    outputs = [_dataset(name) for name in sorted(warehouse_counts)]
    inputs = [
        _dataset(
            "source.payment_messages",
            fields=["txn_id", "timestamp", "payer_vpa", "payee_vpa", "amount", "currency", "status"],
        ),
        _dataset("reference.sanctions_snapshot", fields=["entry_id", "name", "aliases", "country"]),
        _dataset("reference.fx_rates_pinned", fields=["currency", "rate_to_gbp", "rate_as_of"]),
    ]
    return {
        "eventType": "COMPLETE",
        "eventTime": completed_at,
        "producer": OPENLINEAGE_PRODUCER,
        "schemaURL": "https://openlineage.io/spec/1-0-5/OpenLineage.json#/definitions/RunEvent",
        "run": {
            "runId": run_id,
            "facets": {
                "nominalTime": {
                    "_producer": OPENLINEAGE_PRODUCER,
                    "nominalStartTime": started_at,
                    "nominalEndTime": completed_at,
                },
                "paytraceReproducibility": {
                    "_producer": OPENLINEAGE_PRODUCER,
                    "batchContentFingerprint": batch_fingerprint,
                    "generatorSeed": (manifest or {}).get("config", {}).get("seed"),
                    "generatorVersion": (manifest or {}).get("generator_version"),
                    "groundTruthManifestSha256": (manifest or {}).get("manifest_sha256"),
                    "pythonVersion": platform.python_version(),
                    "platform": platform.platform(),
                    "note": (
                        "The batch fingerprint is a hash of the sorted per-message hashes, so it "
                        "identifies batch content independently of read order."
                    ),
                },
                "paytraceQuality": {
                    "_producer": OPENLINEAGE_PRODUCER,
                    "received": report.get("received"),
                    "accepted": report.get("accepted"),
                    "quarantined": report.get("quarantined"),
                    "duplicateDeliveries": report.get("duplicates"),
                    "conflictingDeliveries": report.get("conflicts"),
                    "repairsApplied": report.get("repairs_applied"),
                    "defectClassesObserved": len(report.get("defects_detected") or {}),
                },
            },
        },
        "job": {
            "namespace": NAMESPACE,
            "name": "paytrace.batch_pipeline",
            "facets": {
                "documentation": {
                    "_producer": OPENLINEAGE_PRODUCER,
                    "description": (
                        "ingest -> profile -> clean -> validate -> canonicalise -> deduplicate -> "
                        "transform -> screen -> store -> serve"
                    ),
                },
                "sourceCodeLocation": {
                    "_producer": OPENLINEAGE_PRODUCER,
                    "type": "git",
                    "url": OPENLINEAGE_PRODUCER,
                },
                "jobType": {
                    "_producer": OPENLINEAGE_PRODUCER,
                    "processingType": "BATCH",
                    "integration": "PYTHON",
                    "jobType": "JOB",
                },
            },
        },
        "inputs": inputs,
        "outputs": outputs,
        "paytraceColumnLineage": COLUMN_LINEAGE,
        "paytraceDatasetEdges": [
            {"from": source, "to": target} for source, target in DATASET_EDGES
        ],
        "paytraceSourceInventory": dict(inventory),
        "paytraceWarehouseRowCounts": dict(warehouse_counts),
        "paytraceDurationSeconds": round(duration_seconds, 4),
    }


def run_id_for(batch_fingerprint: str, seed: Any) -> str:
    """Deterministic run id derived from batch content, formatted as a UUID.

    A random run id would change on every execution of an identical batch,
    which defeats the point: two runs of the same inputs should be recognisably
    the same run.
    """
    digest = hashlib.sha256(f"{batch_fingerprint}|{seed}".encode("utf-8")).hexdigest()
    return f"{digest[0:8]}-{digest[8:12]}-{digest[12:16]}-{digest[16:20]}-{digest[20:32]}"


def write_lineage(path: Path, event: Mapping[str, Any]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(event, indent=2), encoding="utf-8")
    return path


def mermaid_flow() -> str:
    """Dataset-level lineage as a Mermaid flowchart, for the architecture doc."""
    def node_id(name: str) -> str:
        return name.replace(".", "_")

    lines = ["flowchart LR"]
    layers = {
        "source": "Source",
        "reference": "Reference",
        "bronze": "Bronze",
        "silver": "Silver",
        "dim": "Dimensional",
        "fact": "Dimensional",
        "gold": "Gold",
    }
    seen: set[str] = set()
    for source, target in DATASET_EDGES:
        for name in (source, target):
            if name in seen:
                continue
            seen.add(name)
            prefix = name.split(".")[0].split("_")[0]
            layer = layers.get(prefix, "Other")
            lines.append(f'  {node_id(name)}["{name}<br/><i>{layer}</i>"]')
    for source, target in DATASET_EDGES:
        lines.append(f"  {node_id(source)} --> {node_id(target)}")
    return "\n".join(lines)
