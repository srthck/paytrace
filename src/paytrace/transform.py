"""Stage 4b: transformation into a dimensional model.

The canonical payment is correct but not analysable: you cannot ask "what did
Tuesday evening look like, in one currency, for new counterparties" of a flat
list of validated messages. This module applies ten named transformations and
assembles a Kimball-style star schema around a single fact grain.

Two choices are worth defending.

**The fact grain is the lifecycle event, not the payment.** A payment can be
observed several times -- initiated, pending, then settled or reversed -- and a
fact table at payment grain would have to either overwrite history or invent a
"current" column. At event grain the fact table is append-only and every
historical state remains queryable, which is also what makes the whole
warehouse idempotent: re-running a batch re-inserts rows with identical keys and
changes nothing.

**Cross-currency aggregation is possible but always labelled.** Summing INR and
GBP is meaningless, so the fact carries ``amount`` in its own currency *and*
``amount_gbp`` converted at an explicitly pinned, illustrative rate. The pinned
rate means the number is reproducible; the label means nobody mistakes it for a
market valuation. The dashboard shows native currency by default and requires an
explicit switch to see the converted total.

Velocity and risk features are computed with a strict "past only" window. A
feature that can see its own event, or any later one, leaks the future into the
training signal -- the single most common defect in hand-rolled feature
engineering.
"""

from __future__ import annotations

import csv
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Sequence

from .cleaning import CURRENCY_MINOR_UNITS, has_confusable
from .clock import SOURCE_UTC_OFFSET
from .models import CanonicalPayment

#: Reporting currency for the single cross-currency measure.
REPORTING_CURRENCY = "GBP"

#: Per-transaction ceiling used for the structuring signal. The NPCI retail UPI
#: limit is INR 100,000 for most person-to-person transfers; amounts parked just
#: beneath a reporting or transfer ceiling are the classic structuring pattern.
#: Configurable per currency because the threshold is a rail rule, not a fact.
STRUCTURING_THRESHOLDS: dict[str, Decimal] = {
    "INR": Decimal("100000"),
    "GBP": Decimal("10000"),
}
#: Fraction of the threshold above which an amount counts as "just beneath" it.
STRUCTURING_BAND = Decimal("0.95")

#: Amount bands, as (exclusive upper bound in reporting currency, label).
AMOUNT_BANDS: tuple[tuple[Decimal, str], ...] = (
    (Decimal("1"), "A: under 1"),
    (Decimal("10"), "B: 1-10"),
    (Decimal("100"), "C: 10-100"),
    (Decimal("1000"), "D: 100-1k"),
    (Decimal("10000"), "E: 1k-10k"),
    (Decimal("100000"), "F: 10k-100k"),
    (Decimal("1000000"), "G: 100k-1m"),
)
AMOUNT_BAND_TOP = "H: 1m and above"

RAIL_REFERENCE = {
    "UPI": {
        "message_standard": "UPI-shaped JSON (synthetic, modelled on NPCI UPI semantics)",
        "settlement_model": "Immediate retail push payment",
        "terminal_status_evidenced": "SUCCESS / FAILED / REVERSED",
        "notes": "Status in the source message evidences the outcome of the transfer.",
    },
    "ISO20022": {
        "message_standard": "ISO 20022 pacs.008-shaped XML (constrained demonstration profile)",
        "settlement_model": "Interbank credit transfer instruction",
        "terminal_status_evidenced": "RECEIVED only",
        "notes": (
            "A pacs.008 is an instruction, not a settlement confirmation. Counting RECEIVED "
            "as a completed payment would overstate settled volume, so the gold views never do."
        ),
    },
}

STATUS_REFERENCE = {
    "SUCCESS": {"is_terminal": True, "is_settled": True, "counts_as_completed": True},
    "FAILED": {"is_terminal": True, "is_settled": False, "counts_as_completed": False},
    "REVERSED": {"is_terminal": True, "is_settled": False, "counts_as_completed": False},
    "PENDING": {"is_terminal": False, "is_settled": False, "counts_as_completed": False},
    "RECEIVED": {"is_terminal": False, "is_settled": False, "counts_as_completed": False},
}

TRANSFORMATIONS = (
    ("T01", "Structural canonicalisation", "Two source formats converge on one payment/event model."),
    ("T02", "Party pseudonymisation", "Identifiers are replaced by deterministic, joinable tokens."),
    ("T03", "Temporal derivation", "UTC instant expands to date key, local hour, weekday, weekend flag."),
    ("T04", "Monetary integerisation", "Amount is carried as exact minor units alongside the decimal."),
    ("T05", "Reporting-currency conversion", "One labelled cross-currency measure at a pinned rate."),
    ("T06", "Amount banding", "Continuous amount is bucketed into an ordered ordinal band."),
    ("T07", "Party dimension conformance", "Debtor and creditor roles collapse into one conformed party dimension."),
    ("T08", "Velocity windowing", "Past-only 1-hour and 24-hour counts and sums per paying party."),
    ("T09", "Risk signal derivation", "Round-amount, near-threshold and new-counterparty flags."),
    ("T10", "Star-schema assembly", "Fact table plus five conformed dimensions with surrogate keys."),
)


@dataclass
class FxTable:
    """Pinned conversion rates with their provenance."""

    rates: dict[str, Decimal] = field(default_factory=dict)
    as_of: str = ""
    source_class: str = "pinned-illustrative"

    @classmethod
    def load(cls, path: Path) -> "FxTable":
        rates: dict[str, Decimal] = {}
        as_of = ""
        source_class = "pinned-illustrative"
        with Path(path).open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                rates[row["currency"]] = Decimal(row["rate_to_gbp"])
                as_of = row["rate_as_of"]
                source_class = row["source_class"]
        return cls(rates=rates, as_of=as_of, source_class=source_class)

    @classmethod
    def default(cls) -> "FxTable":
        return cls.load(Path(__file__).parents[2] / "data" / "reference" / "fx_rates.pinned.csv")

    def to_reporting(self, amount: Decimal, currency: str) -> Decimal | None:
        rate = self.rates.get(currency)
        if rate is None:
            return None
        return (amount * rate).quantize(Decimal("0.01"))


@dataclass
class StarSchema:
    """The dimensional model produced from one batch."""

    fact_payment_event: list[dict[str, Any]] = field(default_factory=list)
    dim_payment: list[dict[str, Any]] = field(default_factory=list)
    dim_party: list[dict[str, Any]] = field(default_factory=list)
    dim_date: list[dict[str, Any]] = field(default_factory=list)
    dim_currency: list[dict[str, Any]] = field(default_factory=list)
    dim_rail: list[dict[str, Any]] = field(default_factory=list)
    dim_status: list[dict[str, Any]] = field(default_factory=list)
    provenance: dict[str, Any] = field(default_factory=dict)

    def table_counts(self) -> dict[str, int]:
        return {
            "fact_payment_event": len(self.fact_payment_event),
            "dim_payment": len(self.dim_payment),
            "dim_party": len(self.dim_party),
            "dim_date": len(self.dim_date),
            "dim_currency": len(self.dim_currency),
            "dim_rail": len(self.dim_rail),
            "dim_status": len(self.dim_status),
        }


def amount_band(amount_gbp: Decimal | None) -> str:
    if amount_gbp is None:
        return "Z: unconvertible"
    for bound, label in AMOUNT_BANDS:
        if amount_gbp < bound:
            return label
    return AMOUNT_BAND_TOP


def minor_units(amount: Decimal, currency: str) -> int:
    """Exact integer minor units. Money is never held as a float."""
    exponent = CURRENCY_MINOR_UNITS.get(currency, 2)
    return int((amount * (Decimal(10) ** exponent)).to_integral_value())


def _near_threshold(amount: Decimal, currency: str) -> bool:
    ceiling = STRUCTURING_THRESHOLDS.get(currency)
    if ceiling is None:
        return False
    return ceiling * STRUCTURING_BAND <= amount < ceiling


def build_star_schema(
    payments: Sequence[CanonicalPayment],
    *,
    fx: FxTable | None = None,
) -> StarSchema:
    """Apply T01-T10 and assemble the star schema."""
    fx = fx or FxTable.default()
    schema = StarSchema()
    ordered = sorted(payments, key=lambda item: (item.occurred_at, item.event_id))

    # ---- T08/T09 state: strictly past-only windows -----------------------
    history: dict[str, deque[tuple[datetime, Decimal]]] = defaultdict(deque)
    seen_pairs: set[tuple[str, str]] = set()

    party_state: dict[str, dict[str, Any]] = {}
    payment_state: dict[str, dict[str, Any]] = {}
    dates: dict[str, dict[str, Any]] = {}
    currencies: set[str] = set()
    rails: set[str] = set()
    statuses: set[str] = set()

    for payment in ordered:
        occurred = payment.occurred_at
        local = occurred + SOURCE_UTC_OFFSET
        date_key = int(occurred.strftime("%Y%m%d"))

        amount_gbp = fx.to_reporting(payment.amount, payment.currency)
        window = history[payment.debtor_token]
        # Evict anything older than 24h *before* measuring, and measure before
        # appending this event, so no feature can see its own row.
        while window and occurred - window[0][0] > timedelta(hours=24):
            window.popleft()
        count_1h = sum(1 for moment, _ in window if occurred - moment <= timedelta(hours=1))
        amount_1h = sum((value for moment, value in window if occurred - moment <= timedelta(hours=1)), Decimal("0"))
        count_24h = len(window)
        amount_24h = sum((value for _, value in window), Decimal("0"))
        pair = (payment.debtor_token, payment.creditor_token)
        is_new_counterparty = pair not in seen_pairs

        schema.fact_payment_event.append(
            {
                "event_id": payment.event_id,
                "business_payment_id": payment.business_payment_id,
                "date_key": date_key,
                "occurred_at": occurred.isoformat(),
                "rail": payment.rail,
                "status": payment.status,
                "currency": payment.currency,
                "amount": str(payment.amount),
                "amount_minor_units": minor_units(payment.amount, payment.currency),
                "amount_reporting_gbp": str(amount_gbp) if amount_gbp is not None else None,
                "amount_band": amount_band(amount_gbp),
                "debtor_token": payment.debtor_token,
                "creditor_token": payment.creditor_token,
                "local_hour": local.hour,
                "day_of_week": occurred.isoweekday(),
                "is_weekend": occurred.isoweekday() >= 6,
                "is_round_amount": payment.amount == payment.amount.to_integral_value()
                and payment.amount % Decimal("1000") == 0,
                "is_near_threshold": _near_threshold(payment.amount, payment.currency),
                "payer_events_prior_1h": count_1h,
                "payer_amount_prior_1h": str(amount_1h),
                "payer_events_prior_24h": count_24h,
                "payer_amount_prior_24h": str(amount_24h),
                "is_new_counterparty_pair": is_new_counterparty,
                "payload_hash": payment.payload_hash,
            }
        )

        window.append((occurred, payment.amount))
        seen_pairs.add(pair)

        # ---- T07: conformed party dimension ------------------------------
        for role, token, handle, name in (
            ("debtor", payment.debtor_token, payment.debtor_handle, payment.debtor_name),
            ("creditor", payment.creditor_token, payment.creditor_handle, payment.creditor_name),
        ):
            state = party_state.get(token)
            if state is None:
                party_state[token] = {
                    "party_token": token,
                    "first_handle": handle,
                    "display_name": name,
                    "roles_observed": {role},
                    "rails_observed": {payment.rail},
                    "first_seen_at": occurred.isoformat(),
                    "last_seen_at": occurred.isoformat(),
                    "event_count": 1,
                    "has_confusable_name": bool(name and has_confusable(name)),
                }
            else:
                state["roles_observed"].add(role)
                state["rails_observed"].add(payment.rail)
                state["last_seen_at"] = occurred.isoformat()
                state["event_count"] += 1
                if name and has_confusable(name):
                    state["has_confusable_name"] = True

        # ---- dim_payment: one row per business payment -------------------
        existing = payment_state.get(payment.business_payment_id)
        if existing is None:
            payment_state[payment.business_payment_id] = {
                "business_payment_id": payment.business_payment_id,
                "source_message_id": payment.source_message_id,
                "rail": payment.rail,
                "currency": payment.currency,
                "first_amount": str(payment.amount),
                "debtor_token": payment.debtor_token,
                "creditor_token": payment.creditor_token,
                "debtor_name": payment.debtor_name,
                "creditor_name": payment.creditor_name,
                "first_seen_at": occurred.isoformat(),
                "last_seen_at": occurred.isoformat(),
                "observed_statuses": [payment.status],
                "event_count": 1,
            }
        else:
            existing["last_seen_at"] = occurred.isoformat()
            existing["event_count"] += 1
            if payment.status not in existing["observed_statuses"]:
                existing["observed_statuses"].append(payment.status)

        # ---- T09: dim_date ------------------------------------------------
        if str(date_key) not in dates:
            dates[str(date_key)] = {
                "date_key": date_key,
                "calendar_date": occurred.date().isoformat(),
                "year": occurred.year,
                "quarter": (occurred.month - 1) // 3 + 1,
                "month": occurred.month,
                "month_name": occurred.strftime("%B"),
                "day_of_month": occurred.day,
                "day_of_week": occurred.isoweekday(),
                "day_name": occurred.strftime("%A"),
                "iso_week": occurred.isocalendar().week,
                "is_weekend": occurred.isoweekday() >= 6,
            }
        currencies.add(payment.currency)
        rails.add(payment.rail)
        statuses.add(payment.status)

    schema.dim_party = [
        {
            **state,
            "roles_observed": "|".join(sorted(state["roles_observed"])),
            "rails_observed": "|".join(sorted(state["rails_observed"])),
        }
        for state in sorted(party_state.values(), key=lambda item: item["party_token"])
    ]
    schema.dim_payment = [
        {**state, "observed_statuses": "|".join(state["observed_statuses"])}
        for state in sorted(payment_state.values(), key=lambda item: item["business_payment_id"])
    ]
    schema.dim_date = sorted(dates.values(), key=lambda item: item["date_key"])
    schema.dim_currency = [
        {
            "currency": currency,
            "minor_units": CURRENCY_MINOR_UNITS.get(currency, 2),
            "rate_to_reporting_currency": str(fx.rates.get(currency, "")) or None,
            "reporting_currency": REPORTING_CURRENCY,
            "rate_as_of": fx.as_of,
            "rate_source_class": fx.source_class,
        }
        for currency in sorted(currencies)
    ]
    schema.dim_rail = [
        {"rail": rail, **RAIL_REFERENCE.get(rail, {})} for rail in sorted(rails)
    ]
    schema.dim_status = [
        {"status": status, **STATUS_REFERENCE.get(status, {})} for status in sorted(statuses)
    ]
    schema.provenance = {
        "transformations_applied": [
            {"id": identifier, "name": name, "effect": effect}
            for identifier, name, effect in TRANSFORMATIONS
        ],
        "fact_grain": "one lifecycle event of one business payment",
        "fact_grain_rationale": (
            "Event grain keeps the fact table append-only, so re-running a batch is a no-op "
            "and no historical state is overwritten."
        ),
        "reporting_currency": REPORTING_CURRENCY,
        "fx_rate_as_of": fx.as_of,
        "fx_source_class": fx.source_class,
        "fx_caveat": (
            "Rates are pinned illustrative values chosen for reproducibility, not market data. "
            "amount_reporting_gbp is comparable across rows within this batch and is not a valuation."
        ),
        "structuring_thresholds": {key: str(value) for key, value in STRUCTURING_THRESHOLDS.items()},
        "velocity_window_policy": (
            "Windows are strictly past-exclusive: a feature is computed before its own event is "
            "appended, so no row can observe itself or any later row."
        ),
        "table_counts": schema.table_counts(),
    }
    return schema


def reconciliation_from_star(schema: StarSchema) -> list[dict[str, Any]]:
    """Payment-grain reconciliation computed from the dimensional model.

    Deliberately recomputed from the star schema rather than reused from the
    pipeline report, so the integration test can compare two independent
    derivations of the same number.
    """
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for row in schema.dim_payment:
        key = (row["rail"], row["currency"])
        bucket = grouped.setdefault(
            key, {"rail": key[0], "currency": key[1], "payment_count": 0, "total_amount": Decimal("0"), "success_count": 0}
        )
        bucket["payment_count"] += 1
        bucket["total_amount"] += Decimal(row["first_amount"])
        if "SUCCESS" in row["observed_statuses"].split("|"):
            bucket["success_count"] += 1
    # Quantised to the currency's own minor unit so the string form is
    # canonical. Without this, 250 and 250.00 compare unequal as text while
    # being the same amount, and the SQL-versus-Python cross-check fails on
    # formatting rather than on arithmetic.
    return [
        {
            "rail": bucket["rail"],
            "currency": bucket["currency"],
            "payment_count": bucket["payment_count"],
            "total_amount": str(
                bucket["total_amount"].quantize(
                    Decimal(1).scaleb(-CURRENCY_MINOR_UNITS.get(bucket["currency"], 2))
                )
            ),
            "success_count": bucket["success_count"],
        }
        for _, bucket in sorted(grouped.items())
    ]


def transformation_catalogue() -> list[dict[str, str]]:
    return [{"id": i, "name": n, "effect": e} for i, n, e in TRANSFORMATIONS]
