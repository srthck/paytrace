"""Deterministic defect detection and repair.

This module is the single detection engine for every record-level, rule-decidable
defect in the taxonomy. The profiler aggregates what it reports; the pipeline
acts on what it repairs. Having one engine rather than a separate "profiler" and
"cleaner" means the before/after comparison in the data-cleaning evidence is a
comparison of the same measurement taken twice, not two different measurements.

Two design positions are worth stating explicitly, because they are the
difference between a cleaner and a data-corruption engine:

1. **Repairs are information-preserving or they do not happen.** Stripping a
   thousands separator cannot change a value. Imputing a missing amount can.
   The first is a rule; the second is a fabrication, so the record is
   quarantined instead. Every repair carries its rule id and its before/after
   values, so any cell in the cleaned output can be traced back to its source.

2. **Normalisation that changes identity is confined to comparison keys.**
   A Unicode confusable is detected and flagged but never folded in the stored
   record, because folding Cyrillic "а" to Latin "a" inside an account handle
   merges two different parties. The fold is applied only inside the screening
   comparator, where a false merge costs a review and a missed merge costs a
   sanctions breach.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from .clock import (
    BATCH_ANCHOR,
    CLOCK_SKEW_TOLERANCE,
    EPOCH_FLOOR,
    RETENTION_WINDOW,
    SOURCE_UTC_OFFSET,
)

MAX_PAYLOAD_BYTES = 5 * 1024 * 1024

#: Pinned ISO 4217 subset with minor-unit exponents. Pinning the allowlist is
#: what turns "is this a currency?" from a regex into a real validity check:
#: `ZZZ` is well-formed and still invalid. The exponents differ (JPY 0, KWD 3),
#: so the sub-unit precision rule cannot be hard-coded to two decimals.
CURRENCY_MINOR_UNITS: dict[str, int] = {
    "INR": 2,
    "GBP": 2,
    "USD": 2,
    "EUR": 2,
    "AED": 2,
    "SGD": 2,
    "AUD": 2,
    "CAD": 2,
    "CHF": 2,
    "JPY": 0,
    "KRW": 0,
    "KWD": 3,
    "BHD": 3,
    "OMR": 3,
}

#: Colloquial currency spellings seen on real feeds, mapped to ISO 4217.
CURRENCY_ALIASES: dict[str, str] = {
    "RS": "INR",
    "RS.": "INR",
    "INR.": "INR",
    "₹": "INR",
    "RUPEES": "INR",
    "£": "GBP",
    "GBP£": "GBP",
    "STERLING": "GBP",
    "$": "USD",
    "US$": "USD",
    "USD$": "USD",
    "€": "EUR",
}

CANONICAL_STATUSES = ("SUCCESS", "FAILED", "PENDING", "REVERSED")

#: Vendor synonyms accepted for each canonical lifecycle state. This mapping is
#: a business agreement, not a guess: anything outside it is quarantined rather
#: than coerced, because inventing a lifecycle state misstates settlement.
STATUS_SYNONYMS: dict[str, str] = {}
for _canonical, _synonyms in {
    "SUCCESS": ("SUCCESS", "SUCCESSFUL", "COMPLETED", "COMPLETE", "S", "SETTLED", "OK", "PAID"),
    "FAILED": ("FAILED", "FAILURE", "FAIL", "F", "DECLINED", "REJECTED", "ERROR"),
    "PENDING": ("PENDING", "IN_PROGRESS", "INPROGRESS", "P", "INITIATED", "PROCESSING"),
    "REVERSED": ("REVERSED", "REFUNDED", "RVSD", "R", "CHARGEBACK", "RETURNED"),
}.items():
    for _synonym in _synonyms:
        STATUS_SYNONYMS[_synonym] = _canonical

#: Reduced Unicode TR39 confusable skeleton: homoglyphs that render as Latin.
CONFUSABLE_FOLD: dict[str, str] = {
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c",
    "у": "y", "х": "x", "і": "i", "ј": "j", "һ": "h",
    "α": "a", "ο": "o", "ρ": "p", "ν": "v", "Α": "A",
    "Β": "B", "Ε": "E", "Η": "H", "Ι": "I", "Κ": "K",
    "Μ": "M", "Ν": "N", "Ο": "O", "Ρ": "P", "Τ": "T",
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M",
    "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T",
    "Х": "X", "І": "I", "Ѕ": "S", "Ү": "Y",
}

VPA_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._\-]{0,63}@[a-z][a-z0-9.\-]{1,63}$")

_THOUSANDS = re.compile(r"^-?\d{1,3}(,\d{3})+(\.\d+)?$")
_EUROPEAN = re.compile(r"^-?\d{1,3}(\.\d{3})+(,\d+)?$")
_SCIENTIFIC = re.compile(r"^-?\d+(\.\d+)?[eE][+-]?\d+$")
_PLAIN_DECIMAL = re.compile(r"^-?\d+(\.\d+)?$")
_EPOCH = re.compile(r"^\d{9,13}$")
_SLASH_DATE = re.compile(r"^(\d{1,2})[/\-](\d{1,2})[/\-](\d{4})")

#: Non-ISO temporal formats accepted by the cleaner, in priority order.
#: ``day_first`` records the locale assumption; ``naive`` whether an offset is absent.
ALT_TIME_FORMATS: tuple[tuple[str, bool], ...] = (
    ("%d/%m/%Y %H:%M:%S", True),
    ("%d/%m/%Y %H:%M", True),
    ("%d-%m-%Y %H:%M:%S", True),
    ("%d-%m-%Y %H:%M", True),
    ("%d %b %Y %H:%M:%S", True),
    ("%d %b %Y %H:%M", True),
    ("%d/%m/%Y", True),
)

REQUIRED_UPI_FIELDS = ("txn_id", "timestamp", "payer_vpa", "payee_vpa", "amount", "currency", "status")
OPTIONAL_UPI_FIELDS = ("payer_name", "payee_name", "rail")
NAME_FIELDS = ("payer_name", "payee_name")


@dataclass(frozen=True)
class Repair:
    """One applied, information-preserving transformation with full provenance."""

    rule_id: str
    field: str
    defect_code: str
    before: str
    after: str
    note: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "rule_id": self.rule_id,
            "field": self.field,
            "defect_code": self.defect_code,
            "before": self.before,
            "after": self.after,
            "note": self.note,
        }


@dataclass
class FieldOutcome:
    value: Any = None
    repairs: list[Repair] = field(default_factory=list)
    detected: list[str] = field(default_factory=list)
    reason: str | None = None


@dataclass
class RecordAssessment:
    """Result of detecting and repairing one raw record."""

    cleaned: dict[str, Any] | None = None
    repairs: list[Repair] = field(default_factory=list)
    detected: set[str] = field(default_factory=set)
    flags: list[str] = field(default_factory=list)
    quarantine_reason: str | None = None

    @property
    def repairable(self) -> bool:
        return self.quarantine_reason is None

    def merge(self, name: str, outcome: FieldOutcome) -> Any:
        self.repairs.extend(outcome.repairs)
        self.detected.update(outcome.detected)
        if outcome.reason and self.quarantine_reason is None:
            self.quarantine_reason = f"{name}:{outcome.reason}"
        return outcome.value

    def as_dict(self) -> dict[str, Any]:
        return {
            "detected_defects": sorted(self.detected),
            "repairs": [repair.as_dict() for repair in self.repairs],
            "flags": sorted(self.flags),
            "quarantine_reason": self.quarantine_reason,
        }


# ---------------------------------------------------------------------------
# Text primitives
# ---------------------------------------------------------------------------


def has_confusable(text: str) -> bool:
    """True when the text mixes Latin letters with Latin-looking homoglyphs."""
    if not text:
        return False
    has_latin = any("a" <= ch.lower() <= "z" for ch in text)
    has_homoglyph = any(ch in CONFUSABLE_FOLD for ch in text)
    return has_latin and has_homoglyph


def confusable_skeleton(text: str) -> str:
    """Fold homoglyphs to their Latin look-alike. Used only for comparison keys."""
    return "".join(CONFUSABLE_FOLD.get(ch, ch) for ch in text)


def clean_text(raw: Any, field_name: str, *, required: bool) -> FieldOutcome:
    """Normalise a free-text field, detecting completeness and consistency defects."""
    outcome = FieldOutcome()
    if raw is None:
        outcome.detected.append("NULL_VALUE" if required else "NULL_VALUE")
        if required:
            outcome.reason = "null_value"
        return outcome
    if not isinstance(raw, str):
        raw = str(raw)

    value = raw
    if not value.strip():
        # Whitespace-only is blankness, not padding. Reporting both codes would
        # inflate the consistency count with a defect nobody can act on.
        outcome.detected.append("EMPTY_STRING")
        if required:
            outcome.reason = "empty_string"
        return outcome

    if value != value.strip():
        outcome.detected.append("WHITESPACE_PADDING")
        stripped = value.strip()
        outcome.repairs.append(Repair("R01", field_name, "WHITESPACE_PADDING", value, stripped))
        value = stripped

    if re.search(r"\s{2,}", value):
        outcome.detected.append("INTERNAL_WHITESPACE_RUN")
        collapsed = re.sub(r"\s+", " ", value)
        outcome.repairs.append(Repair("R02", field_name, "INTERNAL_WHITESPACE_RUN", value, collapsed))
        value = collapsed

    composed = unicodedata.normalize("NFC", value)
    if composed != value:
        outcome.detected.append("UNICODE_NON_NFC")
        outcome.repairs.append(
            Repair(
                "R03",
                field_name,
                "UNICODE_NON_NFC",
                value,
                composed,
                note="Unicode NFC composition; lossless and required for stable hashing",
            )
        )
        value = composed

    if has_confusable(value):
        # Detected, deliberately not repaired. See the module docstring.
        outcome.detected.append("UNICODE_CONFUSABLE")

    outcome.value = value
    return outcome


def clean_name(raw: Any, field_name: str) -> FieldOutcome:
    """Clean a party name and detect the all-caps anomaly."""
    outcome = clean_text(raw, field_name, required=False)
    value = outcome.value
    if isinstance(value, str) and value:
        letters = [ch for ch in value if ch.isalpha()]
        if letters and value == value.upper() and len(letters) > 3:
            outcome.detected.append("NAME_CASE_ANOMALY")
            titled = value.title()
            outcome.repairs.append(
                Repair(
                    "R51",
                    field_name,
                    "NAME_CASE_ANOMALY",
                    value,
                    titled,
                    note="Title case applied for display and comparison; screening is case-insensitive anyway",
                )
            )
            outcome.value = titled
    return outcome


# ---------------------------------------------------------------------------
# Currency
# ---------------------------------------------------------------------------


def clean_currency(raw: Any) -> FieldOutcome:
    outcome = clean_text(raw, "currency", required=True)
    if outcome.reason or not outcome.value:
        return outcome
    value: str = outcome.value

    upper = value.upper()
    if upper != value:
        outcome.detected.append("CURRENCY_CASE")
        outcome.repairs.append(Repair("R10", "currency", "CURRENCY_CASE", value, upper))
        value = upper

    if value in CURRENCY_ALIASES:
        mapped = CURRENCY_ALIASES[value]
        outcome.detected.append("CURRENCY_ALIAS")
        outcome.repairs.append(
            Repair("R11", "currency", "CURRENCY_ALIAS", value, mapped, note="Pinned ISO 4217 alias map")
        )
        value = mapped

    if len(value) != 3 or not value.isascii() or not value.isalpha():
        outcome.detected.append("CURRENCY_MALFORMED")
        outcome.reason = "malformed_currency"
        return outcome

    if value not in CURRENCY_MINOR_UNITS:
        outcome.detected.append("CURRENCY_UNKNOWN")
        outcome.reason = "unknown_currency"
        return outcome

    outcome.value = value
    return outcome


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


def clean_status(raw: Any) -> FieldOutcome:
    outcome = clean_text(raw, "status", required=True)
    if outcome.reason or not outcome.value:
        return outcome
    value: str = outcome.value
    key = value.upper().replace(" ", "_").replace("-", "_")

    canonical = STATUS_SYNONYMS.get(key)
    if canonical is None:
        outcome.detected.append("STATUS_UNKNOWN")
        outcome.reason = "unknown_status"
        return outcome

    if value != canonical:
        outcome.detected.append("STATUS_SYNONYM")
        outcome.repairs.append(
            Repair("R12", "status", "STATUS_SYNONYM", value, canonical, note="Pinned vendor synonym map")
        )
    outcome.value = canonical
    return outcome


# ---------------------------------------------------------------------------
# Amount
# ---------------------------------------------------------------------------


def clean_amount(raw: Any, currency: str | None) -> FieldOutcome:
    outcome = clean_text(raw, "amount", required=True)
    if outcome.reason or not outcome.value:
        return outcome
    text: str = outcome.value

    # R21: strip a currency symbol or code sitting beside the number.
    stripped = re.sub(r"(?i)^\s*(?:inr|gbp|usd|eur|rs\.?|₹|£|\$|€)\s*", "", text)
    stripped = re.sub(r"(?i)\s*(?:inr|gbp|usd|eur|rs\.?|₹|£|\$|€)\s*$", "", stripped)
    if stripped != text:
        outcome.detected.append("AMOUNT_CURRENCY_SYMBOL")
        outcome.repairs.append(
            Repair(
                "R21",
                "amount",
                "AMOUNT_CURRENCY_SYMBOL",
                text,
                stripped,
                note="Symbol discarded only after the currency field was validated independently",
            )
        )
        text = stripped

    if _THOUSANDS.match(text):
        degrouped = text.replace(",", "")
        outcome.detected.append("AMOUNT_THOUSANDS_SEPARATOR")
        outcome.repairs.append(Repair("R20", "amount", "AMOUNT_THOUSANDS_SEPARATOR", text, degrouped))
        text = degrouped
    elif _EUROPEAN.match(text):
        # Only accepted when dot-grouping is unambiguous (1.250,50). A bare
        # "1.250" stays a plain decimal, because guessing would change it 1000x.
        converted = text.replace(".", "").replace(",", ".")
        outcome.detected.append("AMOUNT_EUROPEAN_DECIMAL")
        outcome.repairs.append(
            Repair(
                "R22",
                "amount",
                "AMOUNT_EUROPEAN_DECIMAL",
                text,
                converted,
                note="Dot grouping with comma decimal mark; pattern is unambiguous",
            )
        )
        text = converted

    if _SCIENTIFIC.match(text):
        try:
            expanded = format(Decimal(text), "f")
        except InvalidOperation:
            outcome.detected.append("AMOUNT_NON_NUMERIC")
            outcome.reason = "non_numeric_amount"
            return outcome
        outcome.detected.append("AMOUNT_SCIENTIFIC_NOTATION")
        outcome.repairs.append(Repair("R23", "amount", "AMOUNT_SCIENTIFIC_NOTATION", text, expanded))
        text = expanded

    if not _PLAIN_DECIMAL.match(text):
        outcome.detected.append("AMOUNT_NON_NUMERIC")
        outcome.reason = "non_numeric_amount"
        return outcome

    try:
        amount = Decimal(text)
    except InvalidOperation:
        outcome.detected.append("AMOUNT_NON_NUMERIC")
        outcome.reason = "non_numeric_amount"
        return outcome

    if amount < 0:
        outcome.detected.append("AMOUNT_NEGATIVE")
        outcome.reason = "negative_amount"
        return outcome
    if amount == 0:
        outcome.detected.append("AMOUNT_ZERO")
        outcome.reason = "zero_amount"
        return outcome

    exponent = -amount.as_tuple().exponent
    allowed = CURRENCY_MINOR_UNITS.get(currency or "", 2)
    if exponent > allowed:
        outcome.detected.append("AMOUNT_SUBUNIT_OVERFLOW")
        outcome.reason = f"subunit_overflow:{exponent}>{allowed}"
        return outcome

    outcome.value = amount
    return outcome


# ---------------------------------------------------------------------------
# Timestamp
# ---------------------------------------------------------------------------


def clean_timestamp(raw: Any, field_name: str = "timestamp") -> FieldOutcome:
    outcome = clean_text(raw, field_name, required=True)
    if outcome.reason or not outcome.value:
        return outcome
    text: str = outcome.value
    original = text
    day_first_applied = False
    parsed: datetime | None = None

    if _EPOCH.match(text):
        seconds = int(text)
        if len(text) >= 12:  # milliseconds
            seconds //= 1000
        parsed = datetime.fromtimestamp(seconds, tz=timezone.utc)
        outcome.detected.append("TIMESTAMP_ALT_FORMAT")
        outcome.repairs.append(
            Repair(
                "R40",
                field_name,
                "TIMESTAMP_ALT_FORMAT",
                original,
                parsed.isoformat(),
                note="Epoch seconds are UTC by definition; no offset assumption required",
            )
        )
    else:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            parsed = None

        if parsed is None:
            slash = _SLASH_DATE.match(text)
            if slash:
                first, second = int(slash.group(1)), int(slash.group(2))
                if first <= 12 and second <= 12:
                    outcome.detected.append("TIMESTAMP_AMBIGUOUS_ORDER")
            for pattern, day_first in ALT_TIME_FORMATS:
                try:
                    parsed = datetime.strptime(text, pattern)
                except ValueError:
                    continue
                day_first_applied = day_first
                break
            if parsed is None:
                outcome.detected.append("TIMESTAMP_UNPARSEABLE")
                outcome.reason = "unparseable_timestamp"
                return outcome
            outcome.detected.append("TIMESTAMP_ALT_FORMAT")
            outcome.repairs.append(
                Repair(
                    "R40",
                    field_name,
                    "TIMESTAMP_ALT_FORMAT",
                    original,
                    parsed.isoformat(),
                    note="Non-ISO temporal format parsed with the pinned format list",
                )
            )
            if day_first_applied and "TIMESTAMP_AMBIGUOUS_ORDER" in outcome.detected:
                outcome.repairs.append(
                    Repair(
                        "R42",
                        field_name,
                        "TIMESTAMP_AMBIGUOUS_ORDER",
                        original,
                        parsed.isoformat(),
                        note="Day-first resolution per the pinned source locale; flagged for review",
                    )
                )

    if parsed.tzinfo is None:
        outcome.detected.append("TIMESTAMP_NAIVE_LOCAL")
        localised = (parsed - SOURCE_UTC_OFFSET).replace(tzinfo=timezone.utc)
        outcome.repairs.append(
            Repair(
                "R41",
                field_name,
                "TIMESTAMP_NAIVE_LOCAL",
                parsed.isoformat(),
                localised.isoformat(),
                note=f"Assumed source offset {SOURCE_UTC_OFFSET}; highest-risk assumption in the cleaner",
            )
        )
        parsed = localised
    else:
        parsed = parsed.astimezone(timezone.utc)

    if parsed < EPOCH_FLOOR:
        outcome.detected.append("TIMESTAMP_UNPARSEABLE")
        outcome.reason = "implausible_timestamp"
        return outcome
    if parsed > BATCH_ANCHOR + CLOCK_SKEW_TOLERANCE:
        outcome.detected.append("TIMESTAMP_FUTURE")
        outcome.reason = "future_dated"
        return outcome
    if parsed < BATCH_ANCHOR - RETENTION_WINDOW:
        outcome.detected.append("TIMESTAMP_STALE")
        outcome.reason = "stale_event"
        return outcome

    outcome.value = parsed
    return outcome


# ---------------------------------------------------------------------------
# VPA
# ---------------------------------------------------------------------------


def clean_vpa(raw: Any, field_name: str) -> FieldOutcome:
    outcome = clean_text(raw, field_name, required=True)
    if outcome.reason or not outcome.value:
        return outcome
    value: str = outcome.value

    lowered = value.lower()
    if lowered != value:
        outcome.detected.append("VPA_MIXED_CASE")
        outcome.repairs.append(
            Repair(
                "R50",
                field_name,
                "VPA_MIXED_CASE",
                value,
                lowered,
                note="VPA handles are case-insensitive by NPCI convention; folding prevents a split party dimension",
            )
        )
        value = lowered

    if not VPA_PATTERN.match(value):
        outcome.detected.append("VPA_MALFORMED")
        outcome.reason = "malformed_vpa"
        return outcome

    outcome.value = value
    return outcome


# ---------------------------------------------------------------------------
# Whole-record assessment
# ---------------------------------------------------------------------------


def assess_upi_payload(payload: bytes) -> RecordAssessment:
    """Detect and repair every deterministic defect in one raw UPI payload."""
    assessment = RecordAssessment()

    if len(payload) > MAX_PAYLOAD_BYTES:
        assessment.detected.add("PAYLOAD_TOO_LARGE")
        assessment.quarantine_reason = "payload_too_large"
        return assessment

    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        assessment.detected.add("WRONG_ENCODING")
        assessment.quarantine_reason = "wrong_encoding"
        return assessment

    try:
        raw = json.loads(text)
    except json.JSONDecodeError:
        # Distinguishing truncation from general malformation matters
        # operationally: truncation points at transport, malformation at the
        # sender's serialiser.
        if _looks_truncated(text):
            assessment.detected.add("TRUNCATED_PAYLOAD")
            assessment.quarantine_reason = "truncated_payload"
        else:
            assessment.detected.add("MALFORMED_PAYLOAD")
            assessment.quarantine_reason = "malformed_json"
        return assessment

    if not isinstance(raw, dict):
        assessment.detected.add("MALFORMED_PAYLOAD")
        assessment.quarantine_reason = "payload_not_an_object"
        return assessment

    unknown = sorted(set(raw) - set(REQUIRED_UPI_FIELDS) - set(OPTIONAL_UPI_FIELDS))
    if unknown:
        assessment.detected.add("UNKNOWN_FIELD")
        assessment.quarantine_reason = f"unknown_field:{','.join(unknown)}"

    missing = [name for name in REQUIRED_UPI_FIELDS if name not in raw]
    if missing:
        assessment.detected.add("MISSING_REQUIRED_FIELD")
        if assessment.quarantine_reason is None:
            assessment.quarantine_reason = f"missing_field:{','.join(missing)}"

    cleaned: dict[str, Any] = {}
    cleaned["txn_id"] = assessment.merge("txn_id", clean_text(raw.get("txn_id"), "txn_id", required=True))

    currency_outcome = clean_currency(raw["currency"]) if "currency" in raw else FieldOutcome()
    if "currency" in raw:
        cleaned["currency"] = assessment.merge("currency", currency_outcome)

    if "amount" in raw:
        cleaned["amount"] = assessment.merge("amount", clean_amount(raw["amount"], currency_outcome.value))
    if "status" in raw:
        cleaned["status"] = assessment.merge("status", clean_status(raw["status"]))
    if "timestamp" in raw:
        cleaned["timestamp"] = assessment.merge("timestamp", clean_timestamp(raw["timestamp"]))
    if "payer_vpa" in raw:
        cleaned["payer_vpa"] = assessment.merge("payer_vpa", clean_vpa(raw["payer_vpa"], "payer_vpa"))
    if "payee_vpa" in raw:
        cleaned["payee_vpa"] = assessment.merge("payee_vpa", clean_vpa(raw["payee_vpa"], "payee_vpa"))
    for name in NAME_FIELDS:
        if name in raw:
            cleaned[name] = assessment.merge(name, clean_name(raw[name], name))

    if "UNICODE_CONFUSABLE" in assessment.detected:
        assessment.flags.append("confusable_party_name")
    if "TIMESTAMP_AMBIGUOUS_ORDER" in assessment.detected:
        assessment.flags.append("ambiguous_date_order_resolved_day_first")

    if assessment.quarantine_reason is None:
        assessment.cleaned = {key: value for key, value in cleaned.items() if value is not None}
    return assessment


def _looks_truncated(text: str) -> bool:
    """Heuristic: unbalanced braces or quotes with no closing brace at the end."""
    stripped = text.rstrip()
    if not stripped:
        return True
    if stripped.count("{") > stripped.count("}"):
        return True
    return not stripped.endswith(("}", "]"))


def serialise_cleaned(cleaned: dict[str, Any]) -> bytes:
    """Serialise a cleaned record back to canonical JSON bytes for validation."""
    payload = dict(cleaned)
    value = payload.get("amount")
    if isinstance(value, Decimal):
        payload["amount"] = format(value, "f")
    moment = payload.get("timestamp")
    if isinstance(moment, datetime):
        payload["timestamp"] = moment.isoformat().replace("+00:00", "Z")
    return json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")


def repair_rules() -> list[dict[str, str]]:
    """The rule catalogue, for documentation generation."""
    return [
        {"rule_id": "R01", "name": "Trim surrounding whitespace", "defect": "WHITESPACE_PADDING"},
        {"rule_id": "R02", "name": "Collapse internal whitespace runs", "defect": "INTERNAL_WHITESPACE_RUN"},
        {"rule_id": "R03", "name": "Unicode NFC composition", "defect": "UNICODE_NON_NFC"},
        {"rule_id": "R10", "name": "Upper-case currency code", "defect": "CURRENCY_CASE"},
        {"rule_id": "R11", "name": "Map colloquial currency alias to ISO 4217", "defect": "CURRENCY_ALIAS"},
        {"rule_id": "R12", "name": "Map vendor status synonym to canonical state", "defect": "STATUS_SYNONYM"},
        {"rule_id": "R20", "name": "Remove comma thousands separators", "defect": "AMOUNT_THOUSANDS_SEPARATOR"},
        {"rule_id": "R21", "name": "Strip currency symbol or code from amount", "defect": "AMOUNT_CURRENCY_SYMBOL"},
        {"rule_id": "R22", "name": "Convert unambiguous European decimal mark", "defect": "AMOUNT_EUROPEAN_DECIMAL"},
        {"rule_id": "R23", "name": "Expand exponent notation", "defect": "AMOUNT_SCIENTIFIC_NOTATION"},
        {"rule_id": "R30", "name": "Deduplicate byte-identical redelivery", "defect": "DUPLICATE_EXACT"},
        {"rule_id": "R40", "name": "Parse non-ISO temporal format", "defect": "TIMESTAMP_ALT_FORMAT"},
        {"rule_id": "R41", "name": "Localise naive timestamp with pinned offset", "defect": "TIMESTAMP_NAIVE_LOCAL"},
        {"rule_id": "R42", "name": "Resolve ambiguous date order day-first", "defect": "TIMESTAMP_AMBIGUOUS_ORDER"},
        {"rule_id": "R50", "name": "Lower-case virtual payment address", "defect": "VPA_MIXED_CASE"},
        {"rule_id": "R51", "name": "Title-case all-caps party name", "defect": "NAME_CASE_ANOMALY"},
    ]


def assess_many(payloads: Iterable[tuple[str, bytes]]) -> dict[str, RecordAssessment]:
    return {name: assess_upi_payload(payload) for name, payload in payloads}
