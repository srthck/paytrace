"""Defect taxonomy shared by the fault injector, the profiler, and the cleaner.

Every data-quality claim in PayTrace is expressed as a defect *class* drawn from
this single registry. The fault injector writes these codes into a ground-truth
manifest, the profiler emits the codes it detects, and the cleaner emits the
codes it repaired. Because all three speak the same vocabulary, detection can be
scored against truth instead of asserted (see `paytrace.evaluation`).

Dimensions follow the six DAMA data-quality dimensions (completeness,
uniqueness, validity, consistency, accuracy, timeliness), which are the
dimensions most consistently attested across DAMA-UK (2013), ISO 8000-8, and
ISO/IEC 25012. Mapping each code to exactly one dimension is a deliberate
simplification: it keeps the dimension scores additive and auditable.

`detector` distinguishes two fundamentally different kinds of claim:

- ``deterministic`` -- the defect is decidable from the record alone by a rule.
  Detection should be exact; any precision/recall gap is a bug in our detector.
- ``statistical`` -- the defect is a property of the record *relative to the
  batch* (an outlier, a distribution anomaly). Detection is inherently
  approximate and is reported with its error rates rather than as a fact.

`repairable` records whether a deterministic, information-preserving repair
exists. "Not repairable" is a design position, not a limitation: in payments,
silently guessing a missing amount or folding a Unicode confusable inside an
account identifier is worse than quarantining the record.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Dimension = Literal[
    "completeness",
    "uniqueness",
    "validity",
    "consistency",
    "accuracy",
    "timeliness",
]
Layer = Literal["structural", "field", "record", "batch"]
Detector = Literal["deterministic", "statistical"]


@dataclass(frozen=True)
class DefectClass:
    """One named, scoreable data-quality defect."""

    code: str
    dimension: Dimension
    layer: Layer
    detector: Detector
    repairable: bool
    description: str
    repair_rule: str | None = None
    rationale: str | None = None


def _d(*args, **kwargs) -> DefectClass:
    return DefectClass(*args, **kwargs)


#: The authoritative defect registry. Documentation tables are generated from
#: this object (``py -m paytrace.defects``) so docs cannot drift from code.
DEFECTS: dict[str, DefectClass] = {
    defect.code: defect
    for defect in (
        # ---------------------------------------------------------------- structural
        _d(
            "TRUNCATED_PAYLOAD",
            "validity",
            "structural",
            "deterministic",
            False,
            "Payload is not well-formed JSON/XML because the byte stream is cut short.",
            rationale="A truncated money message has unknown content. Reconstructing it would "
            "invent a payment. Truncation also points at transport rather than at the sender, "
            "which is a different operational response.",
        ),
        _d(
            "MALFORMED_PAYLOAD",
            "validity",
            "structural",
            "deterministic",
            False,
            "Payload is syntactically invalid for its declared format.",
            rationale="Parse failure leaves no trustworthy field to repair from.",
        ),
        _d(
            "WRONG_ENCODING",
            "validity",
            "structural",
            "deterministic",
            False,
            "Payload bytes are not decodable as UTF-8.",
            rationale="Mojibake in a party name would be persisted as a false legal name.",
        ),
        _d(
            "PAYLOAD_TOO_LARGE",
            "validity",
            "structural",
            "deterministic",
            False,
            "Payload exceeds the 5 MiB ingest ceiling and is rejected before parsing.",
            rationale="Bounded work per message is a denial-of-service control, not a quality rule.",
        ),
        # -------------------------------------------------------------- completeness
        _d(
            "MISSING_REQUIRED_FIELD",
            "completeness",
            "field",
            "deterministic",
            False,
            "A required field is absent from the record.",
            rationale="No defensible default exists for amount, currency, party, or timestamp.",
        ),
        _d(
            "NULL_VALUE",
            "completeness",
            "field",
            "deterministic",
            False,
            "A required field is present but explicitly null.",
            rationale="An explicit null is an assertion of absence; it is preserved as such.",
        ),
        _d(
            "EMPTY_STRING",
            "completeness",
            "field",
            "deterministic",
            False,
            "A required field is present but blank (empty or whitespace only).",
            rationale="Blank is indistinguishable from unknown; imputation would fabricate a party.",
        ),
        # ----------------------------------------------------------------- uniqueness
        _d(
            "DUPLICATE_EXACT",
            "uniqueness",
            "record",
            "deterministic",
            True,
            "A byte-identical redelivery of a message already seen in this batch.",
            repair_rule="R30",
            rationale="Idempotent redelivery is normal on payment rails; it is deduplicated, not rejected.",
        ),
        _d(
            "DUPLICATE_CONFLICT",
            "uniqueness",
            "record",
            "deterministic",
            False,
            "Same stable event identity, different payload hash: two sources disagree.",
            rationale="Choosing a winner without an authority would silently discard a real divergence.",
        ),
        # ------------------------------------------------------------------- validity
        _d(
            "AMOUNT_NON_NUMERIC",
            "validity",
            "field",
            "deterministic",
            False,
            "Amount cannot be parsed as a decimal under any supported numeric format.",
            rationale="Every supported numeric format has already been tried. What remains is not "
            "a formatting problem, and no amount can be inferred from a non-number.",
        ),
        _d(
            "AMOUNT_NEGATIVE",
            "validity",
            "field",
            "deterministic",
            False,
            "Amount is negative. Reversals are modelled as a REVERSED status, never a sign flip.",
            rationale="Sign-encoded reversals corrupt every SUM() downstream.",
        ),
        _d(
            "AMOUNT_ZERO",
            "validity",
            "field",
            "deterministic",
            False,
            "Amount is zero, which is not a transferable value on either modelled rail.",
            rationale="A zero-value transfer is almost always a serialisation or default-value bug "
            "upstream. Accepting it would add a payment that never happened to the count.",
        ),
        _d(
            "AMOUNT_SUBUNIT_OVERFLOW",
            "validity",
            "field",
            "deterministic",
            False,
            "Amount carries more decimal places than the currency's minor unit allows.",
            rationale="Rounding money during ingest changes the obligation; the scheme must resolve it.",
        ),
        _d(
            "CURRENCY_UNKNOWN",
            "validity",
            "field",
            "deterministic",
            False,
            "Currency is a well-formed three-letter code that is not in the pinned ISO 4217 allowlist.",
            rationale="Well-formed is not the same as valid. Guessing which real currency 'ZZZ' "
            "meant would attach a wrong unit to a real amount.",
        ),
        _d(
            "CURRENCY_MALFORMED",
            "validity",
            "field",
            "deterministic",
            False,
            "Currency is not a three-letter alphabetic code after normalisation.",
            rationale="The case and alias rules have already run, so what remains cannot be "
            "resolved to a code without inventing one.",
        ),
        _d(
            "STATUS_UNKNOWN",
            "validity",
            "field",
            "deterministic",
            False,
            "Status is not in the canonical set and is not a recognised vendor synonym.",
            rationale="Guessing a lifecycle state would misstate settlement.",
        ),
        _d(
            "TIMESTAMP_UNPARSEABLE",
            "validity",
            "field",
            "deterministic",
            False,
            "Timestamp does not match any accepted temporal format.",
            rationale="Substituting ingestion time for an unknown event time would silently move "
            "the payment into the wrong reporting period and the wrong velocity window.",
        ),
        _d(
            "VPA_MALFORMED",
            "validity",
            "field",
            "deterministic",
            False,
            "Virtual payment address does not satisfy the single-at-sign handle@psp grammar.",
            rationale="A repaired account identifier may address a different person. This is the "
            "one field where a plausible guess is the most dangerous outcome.",
        ),
        _d(
            "UNKNOWN_FIELD",
            "validity",
            "record",
            "deterministic",
            False,
            "Record carries a field outside the agreed contract.",
            rationale="Dropping an unmodelled field in a payment message can discard a mandate or a fee. "
            "Closed-world validation is the contract; the sender must be fixed, not the data.",
        ),
        # ---------------------------------------------------------------- consistency
        _d(
            "WHITESPACE_PADDING",
            "consistency",
            "field",
            "deterministic",
            True,
            "Value carries leading or trailing whitespace.",
            repair_rule="R01",
        ),
        _d(
            "INTERNAL_WHITESPACE_RUN",
            "consistency",
            "field",
            "deterministic",
            True,
            "Value contains runs of repeated internal whitespace.",
            repair_rule="R02",
        ),
        _d(
            "UNICODE_NON_NFC",
            "consistency",
            "field",
            "deterministic",
            True,
            "Text is not in Unicode NFC, so byte comparison fails on visually identical names.",
            repair_rule="R03",
            rationale="Canonical composition is lossless and is required for stable hashing and joins.",
        ),
        _d(
            "UNICODE_CONFUSABLE",
            "consistency",
            "field",
            "deterministic",
            False,
            "Text mixes scripts using homoglyphs (for example Cyrillic 'a' inside a Latin name).",
            rationale="Folding confusables inside an identifier would merge two distinct parties. "
            "It is therefore detected and flagged, and folded only inside the screening comparator "
            "(see docs/SCREENING_METHODOLOGY.md), never written back to the record.",
        ),
        _d(
            "CURRENCY_CASE",
            "consistency",
            "field",
            "deterministic",
            True,
            "Currency code is not upper case.",
            repair_rule="R10",
        ),
        _d(
            "CURRENCY_ALIAS",
            "consistency",
            "field",
            "deterministic",
            True,
            "Currency uses a colloquial alias (Rs, Rs., INR., GBP£) rather than the ISO 4217 code.",
            repair_rule="R11",
        ),
        _d(
            "STATUS_SYNONYM",
            "consistency",
            "field",
            "deterministic",
            True,
            "Status uses a recognised vendor synonym of a canonical lifecycle state.",
            repair_rule="R12",
        ),
        _d(
            "AMOUNT_THOUSANDS_SEPARATOR",
            "consistency",
            "field",
            "deterministic",
            True,
            "Amount is grouped with comma thousands separators.",
            repair_rule="R20",
        ),
        _d(
            "AMOUNT_CURRENCY_SYMBOL",
            "consistency",
            "field",
            "deterministic",
            True,
            "Amount is prefixed or suffixed with a currency symbol or code.",
            repair_rule="R21",
        ),
        _d(
            "AMOUNT_EUROPEAN_DECIMAL",
            "consistency",
            "field",
            "deterministic",
            True,
            "Amount uses dot grouping with a comma decimal mark (1.250,50).",
            repair_rule="R22",
            rationale="Only accepted when the grouping pattern is unambiguous; otherwise treated as non-numeric.",
        ),
        _d(
            "AMOUNT_SCIENTIFIC_NOTATION",
            "consistency",
            "field",
            "deterministic",
            True,
            "Amount is expressed in exponent notation (1.25e3).",
            repair_rule="R23",
        ),
        _d(
            "TIMESTAMP_ALT_FORMAT",
            "consistency",
            "field",
            "deterministic",
            True,
            "Timestamp is parseable but not ISO 8601 (dd/mm/yyyy, epoch seconds, space separator).",
            repair_rule="R40",
        ),
        _d(
            "TIMESTAMP_NAIVE_LOCAL",
            "consistency",
            "field",
            "deterministic",
            True,
            "Timestamp carries no UTC offset and is interpreted in the pinned source zone.",
            repair_rule="R41",
            rationale="The assumed offset is configuration, is recorded in the repair provenance, "
            "and is the single highest-risk assumption in the cleaner.",
        ),
        _d(
            "TIMESTAMP_AMBIGUOUS_ORDER",
            "consistency",
            "field",
            "deterministic",
            True,
            "A slash/dash date whose first two components are both <= 12, so day-month order is ambiguous.",
            repair_rule="R42",
            rationale="Resolved day-first per the pinned source locale and flagged, because a silent "
            "month-first reading moves a payment by up to eleven months.",
        ),
        _d(
            "VPA_MIXED_CASE",
            "consistency",
            "field",
            "deterministic",
            True,
            "Virtual payment address is not lower case, which fragments the party dimension.",
            repair_rule="R50",
        ),
        _d(
            "NAME_CASE_ANOMALY",
            "consistency",
            "field",
            "deterministic",
            True,
            "Party name is fully upper case, which defeats case-sensitive comparison.",
            repair_rule="R51",
            rationale="Case is normalised for the comparison key only; the source spelling is retained.",
        ),
        # ------------------------------------------------------------------- accuracy
        _d(
            "AMOUNT_OUTLIER_HIGH",
            "accuracy",
            "batch",
            "statistical",
            False,
            "Amount is an extreme high outlier against the batch distribution.",
            rationale="Flagged for review, never corrected: a large payment is usually genuine.",
        ),
        _d(
            "AMOUNT_OUTLIER_LOW",
            "accuracy",
            "batch",
            "statistical",
            False,
            "Amount is an extreme low outlier against the batch distribution.",
        ),
        _d(
            "AMOUNT_ROUND_SUSPICIOUS",
            "accuracy",
            "batch",
            "statistical",
            False,
            "Amount is an exact round figure far above the batch median, a known test-transaction signature.",
        ),
        # ------------------------------------------------------------------ timeliness
        _d(
            "TIMESTAMP_FUTURE",
            "timeliness",
            "record",
            "deterministic",
            False,
            "Event timestamp is later than the batch ingestion time beyond the allowed clock skew.",
            rationale="A future-dated payment cannot have occurred; accepting it corrupts every window.",
        ),
        _d(
            "TIMESTAMP_STALE",
            "timeliness",
            "record",
            "deterministic",
            False,
            "Event timestamp predates the accepted retention window for the batch.",
            rationale="An event far outside the window is usually a replay of an archived file or "
            "an epoch-zero default; admitting it would distort every trend.",
        ),
    )
}

#: Codes whose detection must be exact. Used by the evaluation gate.
DETERMINISTIC_CODES = frozenset(
    code for code, defect in DEFECTS.items() if defect.detector == "deterministic"
)
#: Codes whose detection is approximate and reported with error rates.
STATISTICAL_CODES = frozenset(
    code for code, defect in DEFECTS.items() if defect.detector == "statistical"
)
#: Codes a deterministic cleaning rule can repair without inventing information.
REPAIRABLE_CODES = frozenset(code for code, defect in DEFECTS.items() if defect.repairable)

DIMENSIONS: tuple[str, ...] = (
    "completeness",
    "uniqueness",
    "validity",
    "consistency",
    "accuracy",
    "timeliness",
)


def by_dimension() -> dict[str, list[DefectClass]]:
    """Group the registry by DAMA dimension, preserving registry order."""
    grouped: dict[str, list[DefectClass]] = {dimension: [] for dimension in DIMENSIONS}
    for defect in DEFECTS.values():
        grouped[defect.dimension].append(defect)
    return grouped


def markdown_table() -> str:
    """Render the registry as the Markdown table used in the documentation."""
    lines = [
        "| Code | Dimension | Layer | Detector | Repairable | Repair rule | Meaning |",
        "|---|---|---|---|---|---|---|",
    ]
    for defect in DEFECTS.values():
        lines.append(
            "| `{code}` | {dim} | {layer} | {det} | {rep} | {rule} | {desc} |".format(
                code=defect.code,
                dim=defect.dimension,
                layer=defect.layer,
                det=defect.detector,
                rep="yes" if defect.repairable else "no",
                rule=f"`{defect.repair_rule}`" if defect.repair_rule else "--",
                desc=defect.description,
            )
        )
    return "\n".join(lines)


def summary() -> dict[str, object]:
    counts: dict[str, int] = {dimension: 0 for dimension in DIMENSIONS}
    for defect in DEFECTS.values():
        counts[defect.dimension] += 1
    return {
        "total_classes": len(DEFECTS),
        "by_dimension": counts,
        "deterministic": len(DETERMINISTIC_CODES),
        "statistical": len(STATISTICAL_CODES),
        "repairable": len(REPAIRABLE_CODES),
    }


if __name__ == "__main__":  # pragma: no cover - documentation helper
    import json

    print(markdown_table())
    print()
    print(json.dumps(summary(), indent=2))
