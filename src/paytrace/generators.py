"""Seeded synthetic payment generator with ground-truth fault injection.

This module is the measurement instrument that the rest of PayTrace is scored
against. It emits a batch of UPI-shaped JSON and ISO 20022-shaped XML messages
together with ``_manifest.json``, a ground-truth label set recording, for every
file:

* the defect classes deliberately injected into it, and the field each hit,
* whether the file is a redelivery of another file, and of which kind,
* the disposition the pipeline *ought* to reach, and
* whether the record ought to raise a sanctions-screening candidate.

Nothing downstream reads the manifest except :mod:`paytrace.evaluation`. The
profiler, the cleaner, the pipeline, and the screener never see the labels, so
scoring them against the manifest is a genuine blind evaluation rather than a
tautology.

Determinism is total: the same ``seed`` and config produce byte-identical files
and an identical manifest on any machine, which is what makes the published
quality scores reproducible.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

from .clock import BATCH_ANCHOR, RETENTION_WINDOW, SOURCE_UTC_OFFSET

GENERATOR_VERSION = "2.0.0"

PSPS = ("okaxis", "okhdfcbank", "oksbi", "okicici", "ybl", "paytm", "apl", "ibl")

MERCHANT_NAMES = (
    "Harborline Grocers",
    "Kestrel Fuel Retail",
    "Meridian Pharmacy",
    "Saffron Street Kitchen",
    "Blue Lotus Textiles",
    "Granite Books",
    "Vantage Mobility",
    "Perch Coffee Roasters",
    "Ironvale Hardware",
    "Clearwater Dairy",
    "Lantern Electronics",
    "Copperfield Stationers",
)

CORPORATE_NAMES = (
    "Alderwood Logistics Ltd",
    "Brightmoor Capital Ltd",
    "Caldera Terminals Ltd",
    "Dunmore Chemicals Ltd",
    "Eastgate Metals Ltd",
    "Fairhaven Freight Ltd",
    "Glenmara Industries Ltd",
    "Holbeck Energy Ltd",
)

#: Party names planted so screening has true positives to be scored against.
#: Mirrors `data/reference/uk_sanctions_snapshot.synthetic.csv`.
LISTED_PARTIES = (
    ("UKSL-SYN-002", "Northwind Trading", "Northwind Trading Company"),
    ("UKSL-SYN-005", "Veridian Marine Holdings", "Veridian Marine"),
    ("UKSL-SYN-009", "Orlov Petrochemical Group", "Orlov Petrochem"),
    ("UKSL-SYN-014", "Zarema Maritime Bureau", "Zarema Maritime"),
)

CANONICAL_STATUSES = ("SUCCESS", "FAILED", "PENDING", "REVERSED")
STATUS_WEIGHTS = (0.880, 0.058, 0.040, 0.022)

#: Latin -> homoglyph substitutions used to build screening-evasion variants.
HOMOGLYPHS = {"a": "а", "e": "е", "o": "о", "p": "р", "c": "с", "i": "і"}


@dataclass
class GeneratorConfig:
    """Every knob that affects the emitted batch. Serialised into the manifest."""

    count: int = 1000
    seed: int = 20261101
    fault_rate: float = 0.18
    duplicate_rate: float = 0.04
    conflict_rate: float = 0.015
    iso_share: float = 0.10
    screening_hit_rate: float = 0.012
    window_days: int = 14
    clean: bool = False

    def resolved(self) -> "GeneratorConfig":
        """Return the config actually used, honouring ``clean``."""
        if not self.clean:
            return self
        return GeneratorConfig(
            count=self.count,
            seed=self.seed,
            fault_rate=0.0,
            duplicate_rate=0.0,
            conflict_rate=0.0,
            iso_share=self.iso_share,
            screening_hit_rate=self.screening_hit_rate,
            window_days=self.window_days,
            clean=True,
        )


@dataclass
class RecordLabel:
    """Ground truth for a single emitted file."""

    filename: str
    rail: str
    logical_id: str
    defects: list[dict[str, Any]] = field(default_factory=list)
    duplicate_of: str | None = None
    duplicate_kind: str | None = None
    expected_disposition: str = "accepted"
    screening_truth: dict[str, Any] | None = None

    def add(self, code: str, field_name: str, before: Any, after: Any) -> None:
        self.defects.append(
            {
                "code": code,
                "field": field_name,
                "value_before_injection": _jsonable(before),
                "value_after_injection": _jsonable(after),
            }
        )

    def codes(self) -> set[str]:
        return {defect["code"] for defect in self.defects}


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime,)):
        return value.isoformat()
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


# ---------------------------------------------------------------------------
# Clean record synthesis
# ---------------------------------------------------------------------------


def _lognormal_amount(rng: random.Random, median: float, sigma: float) -> Decimal:
    """Draw a log-normally distributed amount.

    Payment amounts are heavy-tailed and approximately log-normal, which is also
    the regime in which Benford's law holds. Using this distribution means the
    first-digit conformity test in the profiler is measuring something real
    rather than an artefact of a uniform generator.
    """
    value = rng.lognormvariate(math.log(median), sigma)
    return Decimal(f"{value:.2f}")


def _weighted_status(rng: random.Random) -> str:
    return rng.choices(CANONICAL_STATUSES, weights=STATUS_WEIGHTS, k=1)[0]


def _clean_upi(rng: random.Random, index: int, config: GeneratorConfig) -> dict[str, Any]:
    payer_pool = max(64, config.count // 6)
    payer = f"payer{rng.randrange(payer_pool):05d}@{rng.choice(PSPS)}"
    merchant = rng.choice(MERCHANT_NAMES)
    merchant_vpa = merchant.lower().replace(" ", "")[:18] + "@" + rng.choice(PSPS)
    offset = timedelta(seconds=rng.randrange(config.window_days * 86_400))
    occurred = BATCH_ANCHOR - timedelta(days=config.window_days) + offset
    return {
        "txn_id": f"UPI-{config.seed}-{index:07d}",
        "timestamp": occurred.isoformat().replace("+00:00", "Z"),
        "payer_vpa": payer,
        "payee_vpa": merchant_vpa,
        "payer_name": f"Payer {rng.randrange(payer_pool):05d}",
        "payee_name": merchant,
        "amount": str(_lognormal_amount(rng, 310.0, 1.25)),
        "currency": "INR",
        "status": _weighted_status(rng),
    }


def _clean_iso(rng: random.Random, index: int, config: GeneratorConfig) -> dict[str, Any]:
    offset = timedelta(seconds=rng.randrange(config.window_days * 86_400))
    occurred = BATCH_ANCHOR - timedelta(days=config.window_days) + offset
    return {
        "msg_id": f"MSG-{config.seed}-{index:07d}",
        "end_to_end_id": f"E2E-{config.seed}-{index:07d}",
        "created_at": occurred.isoformat().replace("+00:00", "Z"),
        "amount": str(_lognormal_amount(rng, 24_000.0, 1.05)),
        "currency": "GBP",
        "debtor": rng.choice(CORPORATE_NAMES),
        "creditor": rng.choice(CORPORATE_NAMES),
    }


# ---------------------------------------------------------------------------
# Fault injection
# ---------------------------------------------------------------------------

#: (code, weight, field group). Weights are relative within the faulty subset.
#:
#: The field group makes multi-defect records analysable. When a record receives
#: two defects they are drawn from two *different* groups, so no injection can
#: overwrite or mask another. Groups marked exclusive in ``EXCLUSIVE_GROUPS``
#: are never combined at all, because they rewrite the whole payload or pick a
#: random required field and could therefore collide with anything.
UPI_FAULTS: tuple[tuple[str, float, str], ...] = (
    ("WHITESPACE_PADDING", 9.0, "pad"),
    ("CURRENCY_CASE", 8.0, "currency"),
    ("STATUS_SYNONYM", 9.0, "status"),
    ("AMOUNT_THOUSANDS_SEPARATOR", 7.0, "amount"),
    ("AMOUNT_CURRENCY_SYMBOL", 6.0, "amount"),
    ("TIMESTAMP_ALT_FORMAT", 7.0, "timestamp"),
    ("TIMESTAMP_NAIVE_LOCAL", 6.0, "timestamp"),
    ("TIMESTAMP_AMBIGUOUS_ORDER", 3.0, "timestamp"),
    ("VPA_MIXED_CASE", 6.0, "vpa"),
    ("NAME_CASE_ANOMALY", 4.0, "name"),
    ("INTERNAL_WHITESPACE_RUN", 4.0, "name"),
    ("UNICODE_NON_NFC", 3.0, "name"),
    ("CURRENCY_ALIAS", 3.0, "currency"),
    ("AMOUNT_EUROPEAN_DECIMAL", 2.0, "amount"),
    ("AMOUNT_SCIENTIFIC_NOTATION", 2.0, "amount"),
    ("MISSING_REQUIRED_FIELD", 4.0, "record"),
    ("NULL_VALUE", 3.0, "record"),
    ("EMPTY_STRING", 3.0, "record"),
    ("AMOUNT_NON_NUMERIC", 3.0, "amount"),
    ("AMOUNT_NEGATIVE", 2.5, "amount"),
    ("AMOUNT_ZERO", 2.0, "amount"),
    ("AMOUNT_SUBUNIT_OVERFLOW", 2.0, "amount"),
    ("CURRENCY_UNKNOWN", 2.0, "currency"),
    ("CURRENCY_MALFORMED", 1.5, "currency"),
    ("STATUS_UNKNOWN", 2.0, "status"),
    ("TIMESTAMP_UNPARSEABLE", 2.5, "timestamp"),
    ("VPA_MALFORMED", 2.5, "vpa"),
    ("UNKNOWN_FIELD", 2.0, "record"),
    ("MALFORMED_PAYLOAD", 1.5, "payload"),
    ("TRUNCATED_PAYLOAD", 1.5, "payload"),
    ("TIMESTAMP_FUTURE", 2.0, "timestamp"),
    ("TIMESTAMP_STALE", 1.5, "timestamp"),
    ("AMOUNT_OUTLIER_HIGH", 2.5, "amount"),
    ("AMOUNT_ROUND_SUSPICIOUS", 2.0, "amount"),
)

#: Groups that are never combined with any other defect in one record.
#:
#: ``payload`` rewrites the whole message, ``record`` picks a random required
#: field, and ``xsd_fatal`` makes schema validation reject the document before
#: field-level inspection runs. In all three cases a second, co-located defect
#: would be unobservable, and ground truth must not assert a defect that no
#: correct detector could find.
EXCLUSIVE_GROUPS = frozenset({"payload", "record", "xsd_fatal"})

REQUIRED_UPI_FIELDS = ("txn_id", "timestamp", "payer_vpa", "payee_vpa", "amount", "currency", "status")

STATUS_SYNONYM_POOL = {
    "SUCCESS": ("success", "Success", "SUCCESSFUL", "COMPLETED", "S", "settled"),
    "FAILED": ("failed", "FAILURE", "F", "DECLINED", "rejected"),
    "PENDING": ("pending", "IN_PROGRESS", "P", "initiated"),
    "REVERSED": ("reversed", "REFUNDED", "RVSD", "R", "chargeback"),
}


def _inject_upi(
    rng: random.Random,
    record: dict[str, Any],
    label: RecordLabel,
    code: str,
) -> dict[str, Any] | bytes:
    """Apply one defect to a clean UPI record.

    Returns the mutated record, or raw ``bytes`` when the defect destroys
    well-formedness. The label is updated with before/after provenance.
    """
    out = dict(record)

    if code == "WHITESPACE_PADDING":
        # Pinned to payer_name: no other UPI defect writes this field, so a
        # two-defect record can never have one injection mask another.
        target = "payer_name"
        before = out[target]
        out[target] = rng.choice([f" {before}", f"{before} ", f"  {before}  ", f"\t{before}"])
        label.add(code, target, before, out[target])

    elif code == "INTERNAL_WHITESPACE_RUN":
        before = out["payee_name"]
        out["payee_name"] = before.replace(" ", "   ", 1)
        label.add(code, "payee_name", before, out["payee_name"])

    elif code == "UNICODE_NON_NFC":
        before = out["payee_name"]
        decomposed = unicodedata.normalize("NFD", before.replace("a", "á", 1))
        if decomposed == unicodedata.normalize("NFC", decomposed):
            # Name had no 'a' to decompose, so nothing was actually injected.
            # Fall back to a case anomaly rather than labelling a defect that
            # is not present: the manifest must never claim an absent defect.
            out["payee_name"] = before.upper()
            label.add("NAME_CASE_ANOMALY", "payee_name", before, out["payee_name"])
        else:
            out["payee_name"] = decomposed
            label.add(code, "payee_name", before, out["payee_name"])

    elif code == "CURRENCY_CASE":
        before = out["currency"]
        out["currency"] = rng.choice([before.lower(), before.capitalize()])
        label.add(code, "currency", before, out["currency"])

    elif code == "CURRENCY_ALIAS":
        before = out["currency"]
        out["currency"] = rng.choice(["Rs", "Rs.", "INR.", "rs"])
        label.add(code, "currency", before, out["currency"])
        if out["currency"] != out["currency"].upper():
            label.add("CURRENCY_CASE", "currency", before, out["currency"])

    elif code == "CURRENCY_UNKNOWN":
        before = out["currency"]
        out["currency"] = rng.choice(["ZZZ", "XXX", "QQQ"])
        label.add(code, "currency", before, out["currency"])
        label.expected_disposition = "quarantined"

    elif code == "CURRENCY_MALFORMED":
        before = out["currency"]
        out["currency"] = rng.choice(["IN", "INRR", "1NR", "I NR"])
        label.add(code, "currency", before, out["currency"])
        label.expected_disposition = "quarantined"

    elif code == "STATUS_SYNONYM":
        before = out["status"]
        out["status"] = rng.choice(STATUS_SYNONYM_POOL[before])
        label.add(code, "status", before, out["status"])

    elif code == "STATUS_UNKNOWN":
        before = out["status"]
        out["status"] = rng.choice(["ESCHEATED", "UNKNOWN_STATE", "X9"])
        label.add(code, "status", before, out["status"])
        label.expected_disposition = "quarantined"

    elif code == "AMOUNT_THOUSANDS_SEPARATOR":
        value = Decimal(out["amount"]) + Decimal(rng.randrange(1000, 90000))
        out["amount"] = f"{value:,.2f}"
        label.add(code, "amount", record["amount"], out["amount"])

    elif code == "AMOUNT_CURRENCY_SYMBOL":
        before = out["amount"]
        out["amount"] = rng.choice([f"₹{before}", f"INR {before}", f"{before} INR", f"Rs.{before}"])
        label.add(code, "amount", before, out["amount"])

    elif code == "AMOUNT_EUROPEAN_DECIMAL":
        value = Decimal(out["amount"]) + Decimal(rng.randrange(1000, 90000))
        grouped = f"{value:,.2f}"
        out["amount"] = grouped.replace(",", "#").replace(".", ",").replace("#", ".")
        label.add(code, "amount", record["amount"], out["amount"])

    elif code == "AMOUNT_SCIENTIFIC_NOTATION":
        before = out["amount"]
        # normalize() first so the exponent form round-trips to the exact same
        # Decimal. Formatting the float would invent digits and turn this
        # consistency defect into a spurious sub-unit precision violation.
        out["amount"] = format(Decimal(before).normalize(), "E")
        label.add(code, "amount", before, out["amount"])

    elif code == "AMOUNT_NON_NUMERIC":
        before = out["amount"]
        out["amount"] = rng.choice(["N/A", "not available", "--", "NULL"])
        label.add(code, "amount", before, out["amount"])
        label.expected_disposition = "quarantined"

    elif code == "AMOUNT_NEGATIVE":
        before = out["amount"]
        out["amount"] = f"-{before}"
        label.add(code, "amount", before, out["amount"])
        label.expected_disposition = "quarantined"

    elif code == "AMOUNT_ZERO":
        before = out["amount"]
        out["amount"] = rng.choice(["0", "0.00", "0.0"])
        label.add(code, "amount", before, out["amount"])
        label.expected_disposition = "quarantined"

    elif code == "AMOUNT_SUBUNIT_OVERFLOW":
        before = out["amount"]
        out["amount"] = f"{Decimal(before):.5f}1"
        label.add(code, "amount", before, out["amount"])
        label.expected_disposition = "quarantined"

    elif code == "AMOUNT_OUTLIER_HIGH":
        before = out["amount"]
        out["amount"] = str(Decimal(before) * Decimal(rng.randrange(4000, 30000)))
        label.add(code, "amount", before, out["amount"])

    elif code == "AMOUNT_ROUND_SUSPICIOUS":
        before = out["amount"]
        out["amount"] = str(Decimal(rng.choice([100000, 500000, 1000000, 250000])))
        label.add(code, "amount", before, out["amount"])
        # Such a figure is also an extreme high outlier against a batch whose
        # median is a few hundred rupees. Ground truth records both, so the
        # outlier detector is not charged with a false positive for being right.
        label.add("AMOUNT_OUTLIER_HIGH", "amount", before, out["amount"])

    elif code == "TIMESTAMP_ALT_FORMAT":
        moment = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00"))
        day = max(13, moment.day)  # keep day>12 so the order is unambiguous
        unambiguous = moment.replace(day=min(day, 28))
        rendered, carries_offset = rng.choice(
            [
                (unambiguous.strftime("%d/%m/%Y %H:%M:%S"), False),
                (unambiguous.strftime("%d-%m-%Y %H:%M"), False),
                (unambiguous.strftime("%d %b %Y %H:%M:%S"), False),
                # Epoch seconds are unambiguously UTC, so no naive-local defect.
                (str(int(unambiguous.timestamp())), True),
            ]
        )
        out["timestamp"] = rendered
        label.add(code, "timestamp", record["timestamp"], out["timestamp"])
        if not carries_offset:
            # A non-ISO rendering without an offset is *also* a naive-local
            # defect. Ground truth records every code the value exhibits, not
            # just the one the injector set out to create, otherwise a correct
            # detector would be scored as raising a false positive.
            label.add("TIMESTAMP_NAIVE_LOCAL", "timestamp", record["timestamp"], out["timestamp"])

    elif code == "TIMESTAMP_NAIVE_LOCAL":
        moment = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00"))
        local = moment + SOURCE_UTC_OFFSET
        out["timestamp"] = local.replace(tzinfo=None).isoformat(sep=" ")
        label.add(code, "timestamp", record["timestamp"], out["timestamp"])

    elif code == "TIMESTAMP_AMBIGUOUS_ORDER":
        moment = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00"))
        # Months 6-10 keep the day-first reading comfortably inside the
        # 180-day retention window (which opens on 5 May) and before the
        # 1 November anchor, while both components stay <= 12 and so remain
        # genuinely ambiguous. Earlier months would resolve to a stale event and
        # months 11-12 to a future one, conflating three defect classes.
        ambiguous = moment.replace(day=rng.randrange(1, 13), month=rng.randrange(6, 11))
        out["timestamp"] = ambiguous.strftime("%d/%m/%Y %H:%M:%S")
        label.add(code, "timestamp", record["timestamp"], out["timestamp"])
        # Implied by construction: a slash date is non-ISO and carries no offset.
        label.add("TIMESTAMP_ALT_FORMAT", "timestamp", record["timestamp"], out["timestamp"])
        label.add("TIMESTAMP_NAIVE_LOCAL", "timestamp", record["timestamp"], out["timestamp"])

    elif code == "TIMESTAMP_UNPARSEABLE":
        before = out["timestamp"]
        out["timestamp"] = rng.choice(["not-a-time", "0000-00-00", "yesterday", "32/13/2026 99:99"])
        label.add(code, "timestamp", before, out["timestamp"])
        label.expected_disposition = "quarantined"

    elif code == "TIMESTAMP_STALE":
        stale = BATCH_ANCHOR - RETENTION_WINDOW - timedelta(days=rng.randrange(5, 900))
        before = out["timestamp"]
        out["timestamp"] = stale.isoformat().replace("+00:00", "Z")
        label.add(code, "timestamp", before, out["timestamp"])
        label.expected_disposition = "quarantined"

    elif code == "TIMESTAMP_FUTURE":
        future = BATCH_ANCHOR + timedelta(days=rng.randrange(30, 400))
        before = out["timestamp"]
        out["timestamp"] = future.isoformat().replace("+00:00", "Z")
        label.add(code, "timestamp", before, out["timestamp"])
        label.expected_disposition = "quarantined"

    elif code == "VPA_MIXED_CASE":
        target = rng.choice(["payer_vpa", "payee_vpa"])
        before = out[target]
        handle, _, psp = before.partition("@")
        # Both branches are guaranteed to change a lower-case VPA, so the
        # manifest never labels a mutation that did not happen.
        out[target] = before.upper() if rng.random() < 0.5 else f"{handle[:1].upper()}{handle[1:]}@{psp}"
        label.add(code, target, before, out[target])

    elif code == "VPA_MALFORMED":
        target = rng.choice(["payer_vpa", "payee_vpa"])
        before = out[target]
        out[target] = rng.choice([before.replace("@", "@@"), before.replace("@", ""), f"@{before}"])
        label.add(code, target, before, out[target])
        label.expected_disposition = "quarantined"

    elif code == "NAME_CASE_ANOMALY":
        before = out["payee_name"]
        out["payee_name"] = before.upper()
        label.add(code, "payee_name", before, out["payee_name"])

    elif code == "MISSING_REQUIRED_FIELD":
        target = rng.choice(REQUIRED_UPI_FIELDS[1:])
        before = out.pop(target)
        label.add(code, target, before, None)
        label.expected_disposition = "quarantined"

    elif code == "NULL_VALUE":
        target = rng.choice(REQUIRED_UPI_FIELDS[1:])
        before = out[target]
        out[target] = None
        label.add(code, target, before, None)
        label.expected_disposition = "quarantined"

    elif code == "EMPTY_STRING":
        target = rng.choice(REQUIRED_UPI_FIELDS[1:])
        before = out[target]
        out[target] = rng.choice(["", "   "])
        label.add(code, target, before, out[target])
        label.expected_disposition = "quarantined"

    elif code == "UNKNOWN_FIELD":
        key = rng.choice(["mandate_ref", "legacy_fee", "x_internal_flag", "settlement_hint"])
        out[key] = rng.choice(["Y", "1", "legacy"])
        label.add(code, key, None, out[key])
        label.expected_disposition = "quarantined"

    elif code == "MALFORMED_PAYLOAD":
        body = json.dumps(out)
        broken = body.replace('"amount"', "amount", 1).replace(",", ";", 1)
        label.add(code, "<payload>", "well-formed JSON", "syntactically invalid JSON")
        label.expected_disposition = "quarantined"
        return broken.encode("utf-8")

    elif code == "TRUNCATED_PAYLOAD":
        body = json.dumps(out)
        cut = body[: int(len(body) * rng.uniform(0.35, 0.7))]
        label.add(code, "<payload>", f"{len(body)} bytes", f"{len(cut)} bytes")
        label.expected_disposition = "quarantined"
        return cut.encode("utf-8")

    return out


def _choose_faults(
    rng: random.Random, faults: tuple[tuple[str, float, str], ...], wanted: int
) -> list[str]:
    """Pick 1-2 defect codes that provably cannot interfere with each other.

    Two codes are only combined when they belong to different field groups and
    neither group is exclusive. Because each code owns a disjoint set of fields,
    a two-defect record exhibits exactly the union of the two labelled defects,
    which is what makes per-class scoring in :mod:`paytrace.evaluation` sound.
    """
    codes = [code for code, _, _ in faults]
    weights = [weight for _, weight, _ in faults]
    groups = {code: group for code, _, group in faults}

    first = rng.choices(codes, weights=weights, k=1)[0]
    if wanted == 1 or groups[first] in EXCLUSIVE_GROUPS:
        return [first]

    eligible = [
        (code, weight)
        for code, weight, group in faults
        if group != groups[first] and group not in EXCLUSIVE_GROUPS
    ]
    if not eligible:
        return [first]
    second = rng.choices(
        [code for code, _ in eligible], weights=[weight for _, weight in eligible], k=1
    )[0]
    return [first, second]


def _screening_variant(rng: random.Random, name: str, variant: str) -> str:
    if variant == "exact":
        return name
    if variant == "alias":
        return name
    if variant == "typo":
        position = rng.randrange(1, len(name) - 1)
        return name[:position] + name[position + 1 :]
    if variant == "homoglyph":
        for latin, cyrillic in HOMOGLYPHS.items():
            if latin in name.lower():
                index = name.lower().index(latin)
                return name[:index] + cyrillic + name[index + 1 :]
        return name
    return name


# ---------------------------------------------------------------------------
# XML rendering
# ---------------------------------------------------------------------------


def _render_iso_xml(record: dict[str, Any]) -> str:
    def esc(value: str) -> str:
        return (
            str(value)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
        )

    parts = [
        '<Document xmlns="urn:paytrace:pacs.008:v1">',
        "  <FIToFICstmrCdtTrf>",
        f"    <GrpHdr><MsgId>{esc(record['msg_id'])}</MsgId>"
        f"<CreDtTm>{esc(record['created_at'])}</CreDtTm></GrpHdr>",
        "    <CdtTrfTxInf>",
        f"      <PmtId><EndToEndId>{esc(record['end_to_end_id'])}</EndToEndId></PmtId>",
        f"      <IntrBkSttlmAmt Ccy=\"{esc(record['currency'])}\">{esc(record['amount'])}</IntrBkSttlmAmt>",
    ]
    if "debtor" in record:
        parts.append(f"      <Dbtr><Nm>{esc(record['debtor'])}</Nm></Dbtr>")
    if "creditor" in record:
        parts.append(f"      <Cdtr><Nm>{esc(record['creditor'])}</Nm></Cdtr>")
    parts += ["    </CdtTrfTxInf>", "  </FIToFICstmrCdtTrf>", "</Document>", ""]
    return "\n".join(parts)


ISO_FAULTS: tuple[tuple[str, float, str], ...] = (
    ("MISSING_REQUIRED_FIELD", 6.0, "record"),
    ("CURRENCY_UNKNOWN", 4.0, "currency"),
    ("CURRENCY_MALFORMED", 3.0, "currency"),
    ("CURRENCY_CASE", 4.0, "currency"),
    ("AMOUNT_NEGATIVE", 4.0, "amount"),
    ("AMOUNT_ZERO", 3.0, "amount"),
    # These two violate the XSD's atomic types, so schema validation rejects
    # the document before any field is examined. They are therefore exclusive:
    # combining them with a field defect would label a defect that the pipeline
    # is correct never to look for. See docs/02_DATA_PROFILING.md.
    ("AMOUNT_NON_NUMERIC", 3.0, "xsd_fatal"),
    ("TIMESTAMP_UNPARSEABLE", 3.0, "xsd_fatal"),
    ("MALFORMED_PAYLOAD", 3.0, "payload"),
    ("TRUNCATED_PAYLOAD", 2.0, "payload"),
    ("WHITESPACE_PADDING", 4.0, "name"),
    ("NAME_CASE_ANOMALY", 3.0, "name"),
    ("AMOUNT_OUTLIER_HIGH", 3.0, "amount"),
)


def _inject_iso(
    rng: random.Random, record: dict[str, Any], label: RecordLabel, code: str
) -> dict[str, Any] | bytes:
    out = dict(record)
    if code == "MISSING_REQUIRED_FIELD":
        target = rng.choice(["debtor", "creditor"])
        before = out.pop(target)
        label.add(code, target, before, None)
        label.expected_disposition = "quarantined"
    elif code == "CURRENCY_UNKNOWN":
        before = out["currency"]
        out["currency"] = rng.choice(["ZZZ", "XXX"])
        label.add(code, "currency", before, out["currency"])
        label.expected_disposition = "quarantined"
    elif code == "CURRENCY_MALFORMED":
        before = out["currency"]
        out["currency"] = rng.choice(["GB", "GBPP", "G8P"])
        label.add(code, "currency", before, out["currency"])
        label.expected_disposition = "quarantined"
    elif code == "CURRENCY_CASE":
        before = out["currency"]
        out["currency"] = rng.choice([before.lower(), before.capitalize()])
        label.add(code, "currency", before, out["currency"])
    elif code == "AMOUNT_NEGATIVE":
        before = out["amount"]
        out["amount"] = f"-{before}"
        label.add(code, "amount", before, out["amount"])
        label.expected_disposition = "quarantined"
    elif code == "AMOUNT_ZERO":
        before = out["amount"]
        out["amount"] = "0.00"
        label.add(code, "amount", before, out["amount"])
        label.expected_disposition = "quarantined"
    elif code == "AMOUNT_NON_NUMERIC":
        before = out["amount"]
        out["amount"] = "not-a-number"
        label.add(code, "amount", before, out["amount"])
        label.expected_disposition = "quarantined"
    elif code == "TIMESTAMP_UNPARSEABLE":
        before = out["created_at"]
        out["created_at"] = "not-a-time"
        label.add(code, "created_at", before, out["created_at"])
        label.expected_disposition = "quarantined"
    elif code == "WHITESPACE_PADDING":
        target = "debtor"  # pinned; NAME_CASE_ANOMALY owns `creditor`
        before = out[target]
        out[target] = f"  {before} "
        label.add(code, target, before, out[target])
    elif code == "NAME_CASE_ANOMALY":
        target = "creditor"
        before = out[target]
        out[target] = before.upper()
        label.add(code, target, before, out[target])
    elif code == "AMOUNT_OUTLIER_HIGH":
        before = out["amount"]
        out["amount"] = str(Decimal(before) * Decimal(rng.randrange(2000, 9000)))
        label.add(code, "amount", before, out["amount"])
    elif code == "MALFORMED_PAYLOAD":
        xml = _render_iso_xml(out).replace("</Cdtr>", "</Cdtrr>", 1)
        label.add(code, "<payload>", "well-formed XML", "mismatched end tag")
        label.expected_disposition = "quarantined"
        return xml.encode("utf-8")
    elif code == "TRUNCATED_PAYLOAD":
        xml = _render_iso_xml(out)
        cut = xml[: int(len(xml) * rng.uniform(0.4, 0.75))]
        label.add(code, "<payload>", f"{len(xml)} bytes", f"{len(cut)} bytes")
        label.expected_disposition = "quarantined"
        return cut.encode("utf-8")
    return out


# ---------------------------------------------------------------------------
# Batch generation
# ---------------------------------------------------------------------------


def generate_batch(output_dir: Path, config: GeneratorConfig) -> dict[str, Any]:
    """Emit a labelled batch into ``output_dir`` and return the manifest."""
    config = config.resolved()
    rng = random.Random(config.seed)
    output_dir.mkdir(parents=True, exist_ok=True)
    for pattern in ("upi-*.json", "iso-*.xml", "zz-redelivery-*"):
        for stale in output_dir.glob(pattern):
            stale.unlink()
    manifest_path = output_dir / "_manifest.json"
    if manifest_path.exists():
        manifest_path.unlink()

    labels: list[RecordLabel] = []
    written: list[tuple[str, bytes, RecordLabel]] = []


    for index in range(config.count):
        is_iso = rng.random() < config.iso_share
        rail = "ISO20022" if is_iso else "UPI"
        if is_iso:
            record: dict[str, Any] = _clean_iso(rng, index, config)
            filename = f"iso-{index:07d}.xml"
            logical_id = record["msg_id"]
        else:
            record = _clean_upi(rng, index, config)
            filename = f"upi-{index:07d}.json"
            logical_id = record["txn_id"]

        label = RecordLabel(filename=filename, rail=rail, logical_id=logical_id)

        # Plant a screening-relevant counterparty on a small share of records.
        if rng.random() < config.screening_hit_rate:
            entry_id, listed_name, alias = rng.choice(LISTED_PARTIES)
            # A typo or homoglyph plant is itself a defect, so in clean mode the
            # plants are restricted to variants that introduce none.
            variant = rng.choices(
                ["exact", "alias"] if config.clean else ["exact", "alias", "typo", "homoglyph"],
                weights=[4, 3] if config.clean else [4, 3, 2, 2],
                k=1,
            )[0]
            source_name = alias if variant == "alias" else listed_name
            planted = _screening_variant(rng, source_name, variant)
            if variant in {"typo", "homoglyph"} and planted == source_name:
                variant = "alias" if source_name == alias else "exact"
            if is_iso:
                record["creditor"] = planted
            else:
                record["payee_name"] = planted
                ascii_handle = "".join(
                    ch for ch in source_name.lower() if ch.isascii() and ch.isalnum()
                )
                record["payee_vpa"] = f"{ascii_handle[:18]}@{rng.choice(PSPS)}"
            if variant == "homoglyph":
                label.add("UNICODE_CONFUSABLE", "payee_name" if not is_iso else "creditor",
                          source_name, planted)
            label.screening_truth = {
                "expected_match": True,
                "entry_id": entry_id,
                "variant": variant,
                "planted_name": planted,
            }
        else:
            label.screening_truth = {"expected_match": False, "entry_id": None, "variant": "none"}

        payload: dict[str, Any] | bytes = record
        if rng.random() < config.fault_rate:
            faults = ISO_FAULTS if is_iso else UPI_FAULTS
            injector = _inject_iso if is_iso else _inject_upi
            for code in _choose_faults(rng, faults, 1 if rng.random() < 0.82 else 2):
                payload = injector(rng, payload, label, code)
                if isinstance(payload, bytes):
                    break  # payload destroyed; group exclusivity makes this the only fault

        if isinstance(payload, bytes):
            data = payload
        elif is_iso:
            data = _render_iso_xml(payload).encode("utf-8")
        else:
            data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")

        written.append((filename, data, label))
        labels.append(label)

    # ---- redeliveries -----------------------------------------------------
    # Exact duplicates replay identical bytes. Conflicts replay the same
    # logical identity with a mutated amount, which is the hard case: it must
    # not be silently deduplicated.
    accepted_pool = [
        item
        for item in written
        if item[2].expected_disposition == "accepted"
        and not item[2].duplicate_of
        and not item[2].defects
    ]
    rng.shuffle(accepted_pool)
    duplicate_target = int(config.count * config.duplicate_rate)
    conflict_target = int(config.count * config.conflict_rate)
    extra: list[tuple[str, bytes, RecordLabel]] = []

    for position, (filename, data, origin) in enumerate(accepted_pool[:duplicate_target]):
        suffix = Path(filename).suffix
        stem = Path(filename).stem
        copy_name = f"zz-redelivery-exact-{position:04d}-{stem}{suffix}"
        copy_label = RecordLabel(
            filename=copy_name,
            rail=origin.rail,
            logical_id=origin.logical_id,
            duplicate_of=filename,
            duplicate_kind="exact",
            expected_disposition="duplicate-delivery",
            screening_truth={"expected_match": False, "entry_id": None, "variant": "none"},
        )
        copy_label.add("DUPLICATE_EXACT", "<payload>", filename, copy_name)
        extra.append((copy_name, data, copy_label))

    conflict_pool = accepted_pool[duplicate_target : duplicate_target + conflict_target]
    for position, (filename, data, origin) in enumerate(conflict_pool):
        suffix = Path(filename).suffix
        stem = Path(filename).stem
        copy_name = f"zz-redelivery-conflict-{position:04d}-{stem}{suffix}"
        text = data.decode("utf-8")
        if suffix == ".json":
            parsed = json.loads(text)
            parsed["amount"] = str(Decimal(parsed["amount"]) + Decimal("1.00"))
            mutated = (json.dumps(parsed, ensure_ascii=False) + "\n").encode("utf-8")
        else:
            parsed_amount = text.split(">")[0]
            mutated = text.replace(
                "</IntrBkSttlmAmt>", "</IntrBkSttlmAmt>", 1
            ).encode("utf-8")
            # bump the ISO amount by 1.00 while preserving structure
            import re as _re

            def _bump(match: "_re.Match[str]") -> str:
                return f">{Decimal(match.group(1)) + Decimal('1.00')}<"

            mutated = _re.sub(r">([0-9]+\.[0-9]{2})<", _bump, text, count=1).encode("utf-8")
        copy_label = RecordLabel(
            filename=copy_name,
            rail=origin.rail,
            logical_id=origin.logical_id,
            duplicate_of=filename,
            duplicate_kind="conflict",
            expected_disposition="conflicting-delivery",
            screening_truth={"expected_match": False, "entry_id": None, "variant": "none"},
        )
        copy_label.add("DUPLICATE_CONFLICT", "amount", "original amount", "original amount + 1.00")
        extra.append((copy_name, mutated, copy_label))

    written.extend(extra)
    labels.extend(label for _, _, label in extra)

    for filename, data, _ in written:
        (output_dir / filename).write_bytes(data)

    injected_counts: dict[str, int] = {}
    for label in labels:
        for code in label.codes():
            injected_counts[code] = injected_counts.get(code, 0) + 1

    disposition_counts: dict[str, int] = {}
    for label in labels:
        disposition_counts[label.expected_disposition] = (
            disposition_counts.get(label.expected_disposition, 0) + 1
        )

    manifest = {
        "manifest_version": 2,
        "generator_version": GENERATOR_VERSION,
        "batch_anchor_utc": BATCH_ANCHOR.isoformat(),
        "source_utc_offset_minutes": int(SOURCE_UTC_OFFSET.total_seconds() // 60),
        "config": asdict(config),
        "totals": {
            "files_emitted": len(written),
            "primary_records": config.count,
            "redeliveries": len(extra),
            "files_with_injected_defects": sum(1 for label in labels if label.defects),
            "injected_defect_instances": sum(len(label.defects) for label in labels),
        },
        "expected_dispositions": dict(sorted(disposition_counts.items())),
        "injected_defect_counts": dict(sorted(injected_counts.items())),
        "expected_screening_matches": sum(
            1 for label in labels if (label.screening_truth or {}).get("expected_match")
        ),
        "records": {label.filename: _label_to_dict(label) for label in sorted(labels, key=lambda item: item.filename)},
    }
    manifest["manifest_sha256"] = hashlib.sha256(
        json.dumps(manifest["records"], sort_keys=True).encode("utf-8")
    ).hexdigest()
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest


def _label_to_dict(label: RecordLabel) -> dict[str, Any]:
    return {
        "rail": label.rail,
        "logical_id": label.logical_id,
        "defects": label.defects,
        "defect_codes": sorted(label.codes()),
        "duplicate_of": label.duplicate_of,
        "duplicate_kind": label.duplicate_kind,
        "expected_disposition": label.expected_disposition,
        "screening_truth": label.screening_truth,
    }


def load_manifest(input_dir: Path) -> dict[str, Any] | None:
    """Load the ground-truth manifest beside a generated batch, if present."""
    path = Path(input_dir) / "_manifest.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def generate_samples(output_dir: Path, count: int = 20) -> None:
    """Backwards-compatible clean-batch helper used by the throughput benchmark."""
    generate_batch(output_dir, GeneratorConfig(count=count, clean=True, iso_share=0.0))


def _main(argv: Iterable[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Generate a labelled synthetic payment batch with injected defects."
    )
    parser.add_argument("--output", type=Path, default=Path("data/generated"))
    parser.add_argument("--count", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=20261101)
    parser.add_argument("--fault-rate", type=float, default=0.18)
    parser.add_argument("--duplicate-rate", type=float, default=0.04)
    parser.add_argument("--conflict-rate", type=float, default=0.015)
    parser.add_argument("--iso-share", type=float, default=0.10)
    parser.add_argument("--screening-hit-rate", type=float, default=0.012)
    parser.add_argument("--window-days", type=int, default=14)
    parser.add_argument("--clean", action="store_true", help="Emit a defect-free batch.")
    args = parser.parse_args(list(argv) if argv is not None else None)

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
    print(
        f"{totals['files_emitted']} files -> {args.output}  "
        f"({totals['files_with_injected_defects']} with injected defects, "
        f"{totals['injected_defect_instances']} defect instances)"
    )


if __name__ == "__main__":
    _main()
