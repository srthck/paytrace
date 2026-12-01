"""End-to-end pipeline behaviour on the checked-in sample batch."""

from __future__ import annotations

import json
from pathlib import Path

from paytrace.pipeline import run, run_stages

SAMPLES = Path(__file__).parents[1] / "data" / "samples"

BASE_EVENT = {
    "txn_id": "SEED-1",
    "timestamp": "2026-10-27T06:00:00Z",
    "payer_vpa": "payer@example",
    "payee_vpa": "merchant@example",
    "amount": "10.00",
    "currency": "INR",
    "status": "SUCCESS",
}


def test_sample_pipeline_accounts_for_duplicate_delivery():
    report = run(SAMPLES)
    assert {key: report[key] for key in ("received", "accepted", "quarantined", "duplicates")} == {
        "received": 4,
        "accepted": 2,
        "quarantined": 1,
        "duplicates": 1,
    }
    assert report["reconciliation"][0]["payment_count"] == 1


def test_conflicting_payload_is_not_counted_as_duplicate(tmp_path):
    event = {**BASE_EVENT, "txn_id": "CONFLICT-1"}
    (tmp_path / "a.json").write_text(json.dumps(event), encoding="utf-8")
    (tmp_path / "b.json").write_text(
        json.dumps({**event, "amount": "100.00"}), encoding="utf-8"
    )
    report = run(tmp_path)
    assert report["accepted"] == 1
    assert report["duplicates"] == 0
    assert report["conflicts"] == 1


def test_exact_redelivery_is_deduplicated(tmp_path):
    event = {**BASE_EVENT, "txn_id": "DUP-1"}
    for name in ("a.json", "b.json", "c.json"):
        (tmp_path / name).write_text(json.dumps(event), encoding="utf-8")
    report = run(tmp_path)
    assert report["accepted"] == 1
    assert report["duplicates"] == 2
    assert report["conflicts"] == 0


def test_every_record_carries_its_quality_provenance():
    stages = run_stages(SAMPLES)
    for record in stages["records"]:
        assert record.source_name, "a record must know which file it came from"
        assert isinstance(record.detected_defects, list)
        assert isinstance(record.repairs, list)
        if record.disposition == "quarantined":
            assert record.reason


def test_report_arithmetic_closes():
    report = run(SAMPLES)
    assert (
        report["accepted"] + report["quarantined"] + report["duplicates"] + report["conflicts"]
        == report["received"]
    )


def test_batch_fingerprint_is_stable_across_runs():
    first = run_stages(SAMPLES)["batch_fingerprint"]
    second = run_stages(SAMPLES)["batch_fingerprint"]
    assert first == second and len(first) == 64


def test_profile_is_attached_when_requested():
    report = run(SAMPLES, include_profile=True)
    assert "profile" in report and "source_inventory" in report
    assert report["source_inventory"]["files_discovered"] == 4


def test_report_is_json_serialisable(tmp_path):
    from paytrace.pipeline import _jsonable

    report = run(SAMPLES, include_profile=True)
    text = json.dumps(report, default=_jsonable)
    assert json.loads(text)["received"] == 4
