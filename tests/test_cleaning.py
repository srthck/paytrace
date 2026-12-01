"""Rule-by-rule tests for the deterministic detector and cleaner.

Each repair rule gets a test that it fires, that it produces the right value,
and that it records provenance. Each non-repairable class gets a test that it
quarantines *instead of* guessing, because that is the property that makes the
cleaner safe to point at money.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from paytrace.cleaning import (
    assess_upi_payload,
    clean_amount,
    clean_currency,
    clean_name,
    clean_status,
    clean_timestamp,
    clean_vpa,
    confusable_skeleton,
    has_confusable,
    repair_rules,
)
from paytrace.clock import BATCH_ANCHOR, SOURCE_UTC_OFFSET

BASE = {
    "txn_id": "UPI-TEST-1",
    "timestamp": "2026-10-20T06:00:00Z",
    "payer_vpa": "payer1@okaxis",
    "payee_vpa": "merchant@okaxis",
    "payer_name": "Payer One",
    "payee_name": "Merchant Ltd",
    "amount": "125.50",
    "currency": "INR",
    "status": "SUCCESS",
}


def payload(**overrides) -> bytes:
    record = {**BASE, **overrides}
    for key, value in list(record.items()):
        if value is _REMOVE:
            del record[key]
    return json.dumps(record).encode("utf-8")


class _Remove:
    pass


_REMOVE = _Remove()


# ---------------------------------------------------------------------------
# Repairable classes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("1,250.50", Decimal("1250.50")),
        ("₹125.50", Decimal("125.50")),
        ("INR 125.50", Decimal("125.50")),
        ("125.50 INR", Decimal("125.50")),
        ("1.250,50", Decimal("1250.50")),
        ("1.2550E+2", Decimal("125.50")),
        ("  125.50  ", Decimal("125.50")),
    ],
)
def test_amount_formats_are_repaired_without_changing_value(raw, expected):
    outcome = clean_amount(raw, "INR")
    assert outcome.reason is None
    assert outcome.value == expected
    assert outcome.repairs, "a repair must be recorded for provenance"


def test_amount_repair_records_before_and_after():
    outcome = clean_amount("1,250.50", "INR")
    repair = next(r for r in outcome.repairs if r.rule_id == "R20")
    assert repair.before == "1,250.50"
    assert repair.after == "1250.50"
    assert repair.defect_code == "AMOUNT_THOUSANDS_SEPARATOR"


@pytest.mark.parametrize(
    "raw,expected", [("inr", "INR"), ("Inr", "INR"), ("Rs", "INR"), ("Rs.", "INR"), ("₹", "INR")]
)
def test_currency_case_and_alias_are_repaired(raw, expected):
    outcome = clean_currency(raw)
    assert outcome.reason is None
    assert outcome.value == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("success", "SUCCESS"),
        ("SUCCESSFUL", "SUCCESS"),
        ("COMPLETED", "SUCCESS"),
        ("settled", "SUCCESS"),
        ("FAILURE", "FAILED"),
        ("declined", "FAILED"),
        ("IN_PROGRESS", "PENDING"),
        ("REFUNDED", "REVERSED"),
        ("chargeback", "REVERSED"),
    ],
)
def test_status_synonyms_map_to_canonical_states(raw, expected):
    outcome = clean_status(raw)
    assert outcome.reason is None
    assert outcome.value == expected


def test_naive_timestamp_uses_the_pinned_source_offset():
    outcome = clean_timestamp("2026-10-20 11:30:00")
    assert outcome.reason is None
    assert outcome.value == datetime(2026, 10, 20, 6, 0, tzinfo=timezone.utc)
    repair = next(r for r in outcome.repairs if r.rule_id == "R41")
    assert str(SOURCE_UTC_OFFSET) in repair.note


@pytest.mark.parametrize(
    "raw,expected_day,expected_month",
    [("20/10/2026 06:00:00", 20, 10), ("20-10-2026 06:00", 20, 10), ("20 Oct 2026 06:00:00", 20, 10)],
)
def test_non_iso_dates_are_parsed_day_first(raw, expected_day, expected_month):
    outcome = clean_timestamp(raw)
    assert outcome.reason is None
    assert outcome.value.day == expected_day
    assert outcome.value.month == expected_month


def test_ambiguous_date_order_is_flagged_as_well_as_resolved():
    outcome = clean_timestamp("05/06/2026 06:00:00")
    assert "TIMESTAMP_AMBIGUOUS_ORDER" in outcome.detected
    assert outcome.value.day == 5 and outcome.value.month == 6
    assert any(repair.rule_id == "R42" for repair in outcome.repairs)


def test_epoch_seconds_need_no_offset_assumption():
    moment = datetime(2026, 10, 20, 6, 0, tzinfo=timezone.utc)
    outcome = clean_timestamp(str(int(moment.timestamp())))
    assert outcome.value == moment
    assert "TIMESTAMP_NAIVE_LOCAL" not in outcome.detected


def test_vpa_is_lowercased_for_a_stable_party_dimension():
    outcome = clean_vpa("Payer1@OKAXIS", "payer_vpa")
    assert outcome.value == "payer1@okaxis"
    assert "VPA_MIXED_CASE" in outcome.detected


def test_all_caps_name_is_title_cased():
    outcome = clean_name("MERCHANT LTD", "payee_name")
    assert outcome.value == "Merchant Ltd"
    assert "NAME_CASE_ANOMALY" in outcome.detected


def test_decomposed_unicode_is_composed_losslessly():
    outcome = clean_name("Méndez Ltd", "payee_name")
    assert outcome.value == "Méndez Ltd"
    assert "UNICODE_NON_NFC" in outcome.detected


# ---------------------------------------------------------------------------
# Non-repairable classes must quarantine rather than guess
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides,expected_code",
    [
        ({"amount": "-10.00"}, "AMOUNT_NEGATIVE"),
        ({"amount": "0.00"}, "AMOUNT_ZERO"),
        ({"amount": "N/A"}, "AMOUNT_NON_NUMERIC"),
        ({"amount": "125.5001"}, "AMOUNT_SUBUNIT_OVERFLOW"),
        ({"currency": "ZZZ"}, "CURRENCY_UNKNOWN"),
        ({"currency": "INRR"}, "CURRENCY_MALFORMED"),
        ({"status": "ESCHEATED"}, "STATUS_UNKNOWN"),
        ({"timestamp": "not-a-time"}, "TIMESTAMP_UNPARSEABLE"),
        ({"payer_vpa": "payer1@@okaxis"}, "VPA_MALFORMED"),
        ({"payee_vpa": "nohandle"}, "VPA_MALFORMED"),
        ({"amount": None}, "NULL_VALUE"),
        ({"amount": "   "}, "EMPTY_STRING"),
        ({"amount": _REMOVE}, "MISSING_REQUIRED_FIELD"),
    ],
)
def test_unrecoverable_defects_quarantine_with_a_reason(overrides, expected_code):
    assessment = assess_upi_payload(payload(**overrides))
    assert expected_code in assessment.detected
    assert assessment.quarantine_reason is not None
    assert assessment.cleaned is None, "an unrecoverable record must not produce cleaned output"


def test_unknown_field_is_a_contract_breach_not_something_to_drop():
    assessment = assess_upi_payload(payload(mandate_ref="Y"))
    assert "UNKNOWN_FIELD" in assessment.detected
    assert assessment.cleaned is None


def test_subunit_rule_follows_the_currency_not_a_hardcoded_two_places():
    # JPY has no minor unit, so one decimal place is already an overflow.
    assert clean_amount("100.5", "JPY").reason is not None
    assert clean_amount("100", "JPY").reason is None
    # KWD has three, so three places are fine.
    assert clean_amount("100.123", "KWD").reason is None
    assert clean_amount("100.1234", "KWD").reason is not None


def test_truncated_payload_is_distinguished_from_malformed():
    truncated = assess_upi_payload(b'{"txn_id": "UPI-1", "amount": "1')
    assert "TRUNCATED_PAYLOAD" in truncated.detected
    malformed = assess_upi_payload(b'{"txn_id" "UPI-1"}')
    assert "MALFORMED_PAYLOAD" in malformed.detected


def test_oversized_payload_is_rejected_before_parsing():
    assessment = assess_upi_payload(b"x" * (5 * 1024 * 1024 + 1))
    assert "PAYLOAD_TOO_LARGE" in assessment.detected
    assert assessment.quarantine_reason == "payload_too_large"


def test_blank_field_reports_emptiness_not_padding():
    assessment = assess_upi_payload(payload(payee_name="   "))
    assert "EMPTY_STRING" in assessment.detected
    assert "WHITESPACE_PADDING" not in assessment.detected


# ---------------------------------------------------------------------------
# Confusables: detected, never folded in the stored record
# ---------------------------------------------------------------------------


def test_confusable_is_detected_but_not_repaired():
    cyrillic_a = "а"
    assessment = assess_upi_payload(payload(payee_name=f"Northwind Tr{cyrillic_a}ding"))
    assert "UNICODE_CONFUSABLE" in assessment.detected
    assert "confusable_party_name" in assessment.flags
    assert assessment.cleaned is not None, "a confusable name is suspicious, not invalid"
    # Critically, the stored value still contains the homoglyph.
    assert cyrillic_a in assessment.cleaned["payee_name"]
    assert not any(
        repair.defect_code == "UNICODE_CONFUSABLE" for repair in assessment.repairs
    ), "folding a confusable in the stored record would merge two distinct parties"


def test_confusable_skeleton_folds_for_comparison_only():
    assert confusable_skeleton("Nоrthwind") == "Northwind"
    assert has_confusable("Nоrthwind") is True
    assert has_confusable("Northwind") is False


# ---------------------------------------------------------------------------
# Happy path and timeliness
# ---------------------------------------------------------------------------


def test_clean_record_passes_with_no_defects_and_no_repairs():
    assessment = assess_upi_payload(payload())
    assert assessment.detected == set()
    assert assessment.repairs == []
    assert assessment.cleaned is not None
    assert assessment.cleaned["amount"] == Decimal("125.50")


def test_future_dated_event_is_rejected():
    future = BATCH_ANCHOR.replace(year=BATCH_ANCHOR.year + 1).isoformat().replace("+00:00", "Z")
    assessment = assess_upi_payload(payload(timestamp=future))
    assert "TIMESTAMP_FUTURE" in assessment.detected
    assert assessment.cleaned is None


def test_stale_event_is_rejected():
    assessment = assess_upi_payload(payload(timestamp="2024-01-01T00:00:00Z"))
    assert "TIMESTAMP_STALE" in assessment.detected or "TIMESTAMP_UNPARSEABLE" in assessment.detected
    assert assessment.cleaned is None


def test_every_repairable_rule_is_documented():
    documented = {rule["rule_id"] for rule in repair_rules()}
    assert "R30" in documented, "deduplication is a repair rule even though it acts at batch level"
    assert len(documented) == len(repair_rules()), "rule ids must be unique"
