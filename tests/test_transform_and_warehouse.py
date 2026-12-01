"""Transformation correctness and warehouse behaviour.

The transformation tests are mostly about two failure modes that are easy to
introduce and hard to notice: floating-point money, and features that can see
the future. The warehouse tests are about idempotency and about the exact
round-trip of money through a database with no decimal type.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from paytrace.clock import BATCH_ANCHOR
from paytrace.models import CanonicalPayment, ScreeningCandidate
from paytrace.pipeline import build_report, run_stages
from paytrace.transform import (
    FxTable,
    amount_band,
    build_star_schema,
    minor_units,
    reconciliation_from_star,
)
from paytrace.warehouse import SqliteWarehouse, verify_idempotency


def _payment(
    index: int,
    *,
    amount: str = "100.00",
    currency: str = "INR",
    status: str = "SUCCESS",
    debtor: str = "debtor-a",
    creditor: str = "creditor-a",
    minutes: int = 0,
) -> CanonicalPayment:
    moment = BATCH_ANCHOR - timedelta(days=1) + timedelta(minutes=minutes)
    return CanonicalPayment(
        source_message_id=f"MSG-{index}",
        business_payment_id=f"pay-{index:04d}",
        event_id=f"evt-{index:04d}",
        rail="UPI",
        amount=Decimal(amount),
        currency=currency,
        status=status,
        debtor_token=debtor,
        creditor_token=creditor,
        debtor_handle=f"{debtor}@psp",
        creditor_handle=f"{creditor}@psp",
        debtor_name="Debtor A",
        creditor_name="Creditor A",
        occurred_at=moment,
        payload_hash=f"{index:064d}",
    )


# ---------------------------------------------------------------------------
# Money
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "amount,currency,expected",
    [
        ("125.50", "INR", 12550),
        ("0.01", "INR", 1),
        ("100", "JPY", 100),
        ("100.123", "KWD", 100123),
        ("99999999.99", "GBP", 9999999999),
    ],
)
def test_minor_units_are_exact(amount, currency, expected):
    assert minor_units(Decimal(amount), currency) == expected


def test_classic_float_error_does_not_occur():
    """0.1 + 0.2 != 0.3 in binary float. It must be exact here."""
    total = sum(minor_units(Decimal(value), "INR") for value in ("0.10", "0.20"))
    assert total == minor_units(Decimal("0.30"), "INR")


def test_reconciliation_total_is_exact_over_many_rows():
    payments = [_payment(index, amount="0.01", minutes=index) for index in range(1000)]
    star = build_star_schema(payments)
    rows = reconciliation_from_star(star)
    assert Decimal(rows[0]["total_amount"]) == Decimal("10.00")


def test_fx_conversion_is_labelled_and_pinned():
    fx = FxTable.default()
    star = build_star_schema([_payment(1, amount="1000.00", currency="INR")], fx=fx)
    assert star.provenance["fx_source_class"] == "pinned-illustrative"
    assert "not a valuation" in star.provenance["fx_caveat"]
    converted = star.fact_payment_event[0]["amount_reporting_gbp"]
    assert Decimal(converted) == (Decimal("1000.00") * fx.rates["INR"]).quantize(Decimal("0.01"))


def test_amount_bands_are_ordered_and_total():
    assert amount_band(Decimal("0.50")) < amount_band(Decimal("5"))
    assert amount_band(Decimal("5")) < amount_band(Decimal("5000"))
    assert amount_band(None).startswith("Z")


# ---------------------------------------------------------------------------
# Velocity features must not see the future
# ---------------------------------------------------------------------------


def test_velocity_window_is_strictly_past_exclusive():
    payments = [_payment(index, debtor="shared", minutes=index * 5) for index in range(6)]
    star = build_star_schema(payments)
    counts = [row["payer_events_prior_1h"] for row in star.fact_payment_event]
    # The first event has nothing before it; each later one sees exactly the
    # events that preceded it, never itself and never a later one.
    assert counts == [0, 1, 2, 3, 4, 5]


def test_velocity_window_expires_old_events():
    payments = [
        _payment(0, debtor="shared", minutes=0),
        _payment(1, debtor="shared", minutes=30),
        _payment(2, debtor="shared", minutes=120),  # 1h window has expired
    ]
    star = build_star_schema(payments)
    rows = star.fact_payment_event
    assert rows[2]["payer_events_prior_1h"] == 0
    assert rows[2]["payer_events_prior_24h"] == 2


def test_new_counterparty_flag_is_true_only_on_first_sight():
    payments = [
        _payment(0, debtor="d", creditor="c", minutes=0),
        _payment(1, debtor="d", creditor="c", minutes=10),
        _payment(2, debtor="d", creditor="other", minutes=20),
    ]
    star = build_star_schema(payments)
    flags = [row["is_new_counterparty_pair"] for row in star.fact_payment_event]
    assert flags == [True, False, True]


def test_near_threshold_flag_targets_the_structuring_band():
    just_under = build_star_schema([_payment(0, amount="96000.00")])
    well_under = build_star_schema([_payment(0, amount="5000.00")])
    at_limit = build_star_schema([_payment(0, amount="100000.00")])
    assert just_under.fact_payment_event[0]["is_near_threshold"] is True
    assert well_under.fact_payment_event[0]["is_near_threshold"] is False
    # At or above the ceiling is not "just beneath" it.
    assert at_limit.fact_payment_event[0]["is_near_threshold"] is False


def test_party_dimension_conforms_both_roles():
    payments = [
        _payment(0, debtor="alpha", creditor="beta", minutes=0),
        _payment(1, debtor="beta", creditor="gamma", minutes=10),
    ]
    star = build_star_schema(payments)
    beta = next(row for row in star.dim_party if row["party_token"] == "beta")
    assert beta["roles_observed"] == "creditor|debtor"
    assert beta["event_count"] == 2


def test_fact_grain_is_the_event_not_the_payment():
    payments = [
        _payment(0, status="PENDING", minutes=0),
        CanonicalPayment(
            **{**_payment(0, status="SUCCESS", minutes=5).model_dump(), "event_id": "evt-0001b"}
        ),
    ]
    star = build_star_schema(payments)
    assert len(star.fact_payment_event) == 2
    assert len(star.dim_payment) == 1
    statuses = star.dim_payment[0]["observed_statuses"].split("|")
    assert set(statuses) == {"PENDING", "SUCCESS"}


# ---------------------------------------------------------------------------
# Warehouse
# ---------------------------------------------------------------------------


@pytest.fixture
def loaded_warehouse(tmp_path):
    stages = run_stages("data/samples")
    records = stages["records"]
    report = build_report(records)
    star = report.pop("_star")
    candidates = [ScreeningCandidate.model_validate(item) for item in report["screening"]]
    warehouse = SqliteWarehouse(tmp_path / "wh.sqlite")
    warehouse.apply_schema()
    warehouse.persist_batch(records, candidates, star, received_at=BATCH_ANCHOR.isoformat())
    yield warehouse, records, candidates, star, report
    warehouse.close()


def test_schema_creates_the_expected_surface(loaded_warehouse):
    warehouse, *_ = loaded_warehouse
    tables = warehouse.table_counts()
    for expected in (
        "bronze_raw_payment_message",
        "bronze_detected_defect",
        "bronze_applied_repair",
        "silver_payment",
        "silver_payment_event",
        "silver_screening_candidate",
        "fact_payment_event",
        "dim_party",
        "dim_date",
        "dim_currency",
    ):
        assert expected in tables
    assert "gold_payment_reconciliation" in warehouse.view_names()


def test_persisting_the_same_batch_twice_changes_nothing(loaded_warehouse):
    warehouse, records, candidates, star, _ = loaded_warehouse
    result = verify_idempotency(
        warehouse, records, candidates, star, received_at=BATCH_ANCHOR.isoformat()
    )
    assert result["idempotent"] is True, result["tables_that_changed"]


def test_every_ingested_message_is_retained_in_bronze(loaded_warehouse):
    warehouse, records, *_ = loaded_warehouse
    assert warehouse.scalar("SELECT COUNT(*) FROM bronze_raw_payment_message") == len(records)


def test_sql_reconciliation_matches_the_python_report(loaded_warehouse):
    """Two independent derivations of the same number must agree.

    The Python figure comes from the star schema in memory; the SQL figure is
    summed from INTEGER minor units in the warehouse and divided back down.
    """
    warehouse, _, _, _, report = loaded_warehouse
    assert warehouse.reconciliation() == report["reconciliation"]


def test_money_round_trips_through_sqlite_exactly(loaded_warehouse):
    warehouse, *_ = loaded_warehouse
    rows = warehouse.query("SELECT amount_text, amount_minor_units, currency FROM silver_payment")
    for row in rows:
        assert minor_units(Decimal(row["amount_text"]), row["currency"]) == row["amount_minor_units"]


def test_gold_views_are_all_queryable(loaded_warehouse):
    warehouse, *_ = loaded_warehouse
    for view in warehouse.view_names():
        warehouse.query(f'SELECT * FROM "{view}" LIMIT 1')


def test_amount_constraint_rejects_non_positive_money(loaded_warehouse):
    import sqlite3

    warehouse, *_ = loaded_warehouse
    with pytest.raises(sqlite3.IntegrityError):
        warehouse.connection.execute(
            "INSERT INTO silver_payment (business_payment_id, source_message_id, rail, amount_text,"
            " amount_minor_units, currency, debtor_token, creditor_token, first_seen_at)"
            " VALUES ('x','x','UPI','0.00',0,'INR','a','b','2026-01-01T00:00:00+00:00')"
        )
    warehouse.connection.rollback()


def test_status_constraint_rejects_an_invented_lifecycle_state(loaded_warehouse):
    import sqlite3

    warehouse, *_ = loaded_warehouse
    payment_id = warehouse.scalar("SELECT business_payment_id FROM silver_payment LIMIT 1")
    with pytest.raises(sqlite3.IntegrityError):
        warehouse.connection.execute(
            "INSERT INTO silver_payment_event (event_id, business_payment_id, status, occurred_at,"
            " amount_text, amount_minor_units, currency, payload_hash)"
            " VALUES ('e-x', ?, 'DEFINITELY_SETTLED', '2026-01-01T00:00:00+00:00','1.00',100,'INR', ?)",
            (payment_id, "a" * 64),
        )
    warehouse.connection.rollback()


def test_received_is_never_counted_as_completed(loaded_warehouse):
    warehouse, *_ = loaded_warehouse
    row = warehouse.query("SELECT counts_as_completed FROM dim_status WHERE status = 'RECEIVED'")
    assert row and row[0]["counts_as_completed"] == 0
    iso = [item for item in warehouse.reconciliation() if item["rail"] == "ISO20022"]
    for entry in iso:
        assert entry["success_count"] == 0, "a pacs.008 instruction is not a settled payment"
