"""Raw-data profiling: what is wrong with the data before anything touches it.

The profiler answers the four questions the mandatory workflow asks of a raw
dataset -- missing values, duplicate records, outliers, inconsistent formats --
and answers them *on the raw bytes*, before validation or cleaning. That
ordering matters: a profile taken after cleaning measures the cleaner, not the
source.

Three things distinguish this profile from a generic ``df.describe()`` dump.

**Format inconsistency is enumerated, not summarised.** For every field the
profiler reports a histogram of the *format families* actually present (how many
timestamps are ISO-8601 with an offset, how many are ``dd/mm/yyyy``, how many
are epoch seconds). "73% valid" tells you nothing actionable; "61 values arrive
as ``dd/mm/yyyy``" tells you which upstream system to go and fix.

**Outliers are tested on the right scale with a robust estimator.** Payment
amounts are log-normal and heavy-tailed, so a mean/standard-deviation z-score is
doubly wrong: the mean is dragged by the tail it is meant to detect, and the
distribution is not symmetric. The profiler uses the modified z-score of
Iglewicz and Hoaglin (median and MAD, threshold 3.5) computed on log10(amount),
which is both robust to contamination and applied on the scale where the data
is approximately symmetric.

**Distributional plausibility is tested, not assumed.** Because genuine payment
amounts span several orders of magnitude, their leading digits should follow
Benford's law. The profiler reports first-digit conformity by mean absolute
deviation against Nigrini's thresholds, and reports the chi-square statistic
alongside it while explicitly noting that chi-square rejects almost any
real-world dataset at these sample sizes -- which is why MAD, not the p-value,
is the headline measure.
"""

from __future__ import annotations

import json
import math
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Sequence

from .cleaning import (
    _EPOCH,
    _EUROPEAN,
    _PLAIN_DECIMAL,
    _SCIENTIFIC,
    _THOUSANDS,
    RecordAssessment,
)
from .clock import BATCH_ANCHOR
from .defects import DEFECTS, DIMENSIONS

#: Iglewicz & Hoaglin (1993) recommend 3.5 for the modified z-score.
MODIFIED_Z_THRESHOLD = 3.5
#: 0.6745 is the 0.75 quantile of the standard normal, making MAD a consistent
#: estimator of sigma for normally distributed data.
MAD_SCALE = 0.6745

#: Nigrini's first-digit MAD conformity bands.
BENFORD_FIRST_DIGIT_BANDS = (
    (0.006, "close conformity"),
    (0.012, "acceptable conformity"),
    (0.015, "marginal conformity"),
    (float("inf"), "non-conformity"),
)

#: An amount is treated as a suspicious round figure when it is an exact
#: multiple of this and far above the batch median -- the classic signature of
#: a test transaction or a manually keyed adjustment.
ROUND_MULTIPLE = Decimal("10000")
ROUND_MEDIAN_FACTOR = Decimal("50")


@dataclass
class RawRecord:
    """One ingested message as it arrived, before any interpretation."""

    name: str
    rail: str
    payload: bytes
    payload_hash: str
    parsed: dict[str, Any] | None = None
    parse_error: str | None = None
    #: Rail-native business identity, where one could be extracted. Set for
    #: both rails so uniqueness analysis is not silently JSON-only.
    logical_id: str | None = None


@dataclass
class Profile:
    """Structured profile of one raw batch."""

    summary: dict[str, Any] = field(default_factory=dict)
    fields: dict[str, Any] = field(default_factory=dict)
    uniqueness: dict[str, Any] = field(default_factory=dict)
    outliers: dict[str, Any] = field(default_factory=dict)
    benford: dict[str, Any] = field(default_factory=dict)
    timeliness: dict[str, Any] = field(default_factory=dict)
    dimension_incidence: dict[str, Any] = field(default_factory=dict)
    defect_counts: dict[str, int] = field(default_factory=dict)
    per_record: dict[str, list[str]] = field(default_factory=dict)

    def recompute_aggregates(self, total: int | None = None) -> None:
        """Rebuild the defect counts and dimension scores from ``per_record``.

        Uniqueness is a batch-level property that can only be decided after
        canonicalisation, so the pipeline writes the duplicate codes back into
        ``per_record`` once dispositions are known. Without this recomputation
        the uniqueness dimension would always read 100% conforming, which is
        exactly the kind of flattering-but-wrong number this project exists to
        avoid.
        """
        counts: Counter[str] = Counter()
        for codes in self.per_record.values():
            counts.update(codes)
        self.defect_counts = dict(sorted(counts.items()))

        population = total if total is not None else len(self.per_record)
        incidence: dict[str, Any] = {}
        for dimension in DIMENSIONS:
            affected = sum(
                1
                for codes in self.per_record.values()
                if any(DEFECTS[code].dimension == dimension for code in codes if code in DEFECTS)
            )
            incidence[dimension] = {
                "records_affected": affected,
                "incidence_rate": round(affected / population, 6) if population else None,
                "conformance_rate": round(1 - affected / population, 6) if population else None,
            }
        clean_records = sum(1 for codes in self.per_record.values() if not codes)
        self.dimension_incidence["by_dimension"] = incidence
        self.dimension_incidence["records_with_no_detected_defect"] = clean_records
        self.dimension_incidence["fully_conforming_rate"] = (
            round(clean_records / population, 6) if population else None
        )
        self.summary["distinct_defect_classes_observed"] = len(counts)
        self.summary["defect_instances_observed"] = sum(counts.values())

    def as_dict(self) -> dict[str, Any]:
        return {
            "summary": self.summary,
            "fields": self.fields,
            "uniqueness": self.uniqueness,
            "outliers": self.outliers,
            "benford": self.benford,
            "timeliness": self.timeliness,
            "dimension_incidence": self.dimension_incidence,
            "defect_counts": self.defect_counts,
            "per_record_detected_defects": self.per_record,
        }


# ---------------------------------------------------------------------------
# Format-family classification
# ---------------------------------------------------------------------------

_ISO_OFFSET = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})$")
_ISO_NAIVE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?$")
_DMY_SLASH = re.compile(r"^\d{1,2}/\d{1,2}/\d{4}")
_DMY_DASH = re.compile(r"^\d{1,2}-\d{1,2}-\d{4}")
_DMY_TEXT = re.compile(r"^\d{1,2} [A-Za-z]{3} \d{4}")


def timestamp_format_family(value: Any) -> str:
    if value is None:
        return "null"
    text = str(value)
    if not text.strip():
        return "blank"
    text = text.strip()
    if _ISO_OFFSET.match(text):
        return "iso8601_with_offset"
    if _ISO_NAIVE.match(text):
        return "iso8601_naive"
    if _EPOCH.match(text):
        return "epoch_seconds"
    if _DMY_SLASH.match(text):
        return "dd/mm/yyyy"
    if _DMY_DASH.match(text):
        return "dd-mm-yyyy"
    if _DMY_TEXT.match(text):
        return "dd_mon_yyyy"
    return "unrecognised"


def amount_format_family(value: Any) -> str:
    if value is None:
        return "null"
    text = str(value)
    if not text.strip():
        return "blank"
    text = text.strip()
    if re.search(r"(?i)(inr|gbp|usd|eur|rs\.?|₹|£|\$|€)", text):
        return "currency_decorated"
    if _THOUSANDS.match(text):
        return "comma_grouped"
    if _EUROPEAN.match(text):
        return "european_decimal"
    if _SCIENTIFIC.match(text):
        return "scientific_notation"
    if _PLAIN_DECIMAL.match(text):
        if text.startswith("-"):
            return "plain_decimal_negative"
        return "plain_decimal"
    return "unrecognised"


def currency_format_family(value: Any) -> str:
    if value is None:
        return "null"
    text = str(value)
    if not text.strip():
        return "blank"
    stripped = text.strip()
    if stripped != text:
        return "padded"
    if len(stripped) == 3 and stripped.isalpha() and stripped.isupper():
        return "iso4217_upper"
    if len(stripped) == 3 and stripped.isalpha():
        return "iso4217_mixed_case"
    return "non_iso_token"


def status_format_family(value: Any) -> str:
    if value is None:
        return "null"
    text = str(value)
    if not text.strip():
        return "blank"
    stripped = text.strip()
    if stripped.isupper() and stripped.isalpha():
        return "upper_word"
    if stripped.islower():
        return "lower_word"
    if stripped != stripped.upper() and stripped != stripped.lower():
        return "mixed_case"
    return "other_token"


def vpa_format_family(value: Any) -> str:
    if value is None:
        return "null"
    text = str(value)
    if not text.strip():
        return "blank"
    stripped = text.strip()
    if stripped.count("@") != 1:
        return "malformed_at_count"
    if not stripped.isascii():
        return "non_ascii"
    if stripped != stripped.lower():
        return "mixed_case"
    return "canonical_lower"


FORMAT_CLASSIFIERS = {
    "timestamp": timestamp_format_family,
    "amount": amount_format_family,
    "currency": currency_format_family,
    "status": status_format_family,
    "payer_vpa": vpa_format_family,
    "payee_vpa": vpa_format_family,
}


# ---------------------------------------------------------------------------
# Statistics helpers
# ---------------------------------------------------------------------------


def _percentile(sorted_values: Sequence[float], fraction: float) -> float:
    if not sorted_values:
        return float("nan")
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    position = fraction * (len(sorted_values) - 1)
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return float(sorted_values[int(position)])
    weight = position - lower
    return float(sorted_values[lower] * (1 - weight) + sorted_values[upper] * weight)


def modified_z_scores(values: Sequence[float]) -> tuple[list[float], float, float]:
    """Modified z-scores with the median/MAD estimator.

    Returns ``(scores, median, mad)``. When MAD is zero -- which happens when
    more than half the values are identical -- the function falls back to the
    mean absolute deviation, as Iglewicz and Hoaglin prescribe, rather than
    dividing by zero and declaring everything an outlier.
    """
    if not values:
        return [], float("nan"), float("nan")
    median = statistics.median(values)
    deviations = [abs(value - median) for value in values]
    mad = statistics.median(deviations)
    if mad == 0:
        mean_ad = statistics.fmean(deviations)
        if mean_ad == 0:
            return [0.0] * len(values), median, 0.0
        return [0.7979 * (value - median) / mean_ad for value in values], median, 0.0
    return [MAD_SCALE * (value - median) / mad for value in values], median, mad


def benford_first_digit(values: Iterable[Decimal]) -> dict[str, Any]:
    """First-digit conformity against Benford's law."""
    observed = Counter()
    total = 0
    for value in values:
        digits = [ch for ch in str(abs(value)) if ch.isdigit() and ch != "0"]
        if not digits:
            continue
        observed[int(digits[0])] += 1
        total += 1
    if total == 0:
        return {"sample_size": 0, "verdict": "not assessed: no usable amounts"}

    expected_proportion = {digit: math.log10(1 + 1 / digit) for digit in range(1, 10)}
    observed_proportion = {digit: observed.get(digit, 0) / total for digit in range(1, 10)}
    mad = statistics.fmean(
        abs(observed_proportion[digit] - expected_proportion[digit]) for digit in range(1, 10)
    )
    chi_square = sum(
        (observed.get(digit, 0) - total * expected_proportion[digit]) ** 2
        / (total * expected_proportion[digit])
        for digit in range(1, 10)
    )
    verdict = next(label for bound, label in BENFORD_FIRST_DIGIT_BANDS if mad < bound)
    return {
        "sample_size": total,
        "observed_counts": {str(d): observed.get(d, 0) for d in range(1, 10)},
        "observed_proportion": {str(d): round(observed_proportion[d], 5) for d in range(1, 10)},
        "expected_proportion": {str(d): round(expected_proportion[d], 5) for d in range(1, 10)},
        "mean_absolute_deviation": round(mad, 6),
        "mad_verdict": verdict,
        "mad_thresholds": {
            "close_conformity": "< 0.006",
            "acceptable_conformity": "0.006 - 0.012",
            "marginal_conformity": "0.012 - 0.015",
            "non_conformity": "> 0.015",
        },
        "chi_square": round(chi_square, 4),
        "chi_square_degrees_of_freedom": 8,
        "chi_square_critical_value_p05": 15.507,
        "interpretation_note": (
            "MAD is the headline measure. The chi-square statistic is reported for completeness "
            "but is size-dependent: at these sample sizes it rejects conformity for almost any "
            "real dataset, so a significant chi-square alone is not evidence of a data problem."
        ),
    }


# ---------------------------------------------------------------------------
# Profiling
# ---------------------------------------------------------------------------

PROFILED_FIELDS = (
    "txn_id",
    "timestamp",
    "payer_vpa",
    "payee_vpa",
    "payer_name",
    "payee_name",
    "amount",
    "currency",
    "status",
)
REQUIRED_FIELDS = ("txn_id", "timestamp", "payer_vpa", "payee_vpa", "amount", "currency", "status")


def profile_batch(
    records: Sequence[RawRecord],
    assessments: dict[str, RecordAssessment],
) -> Profile:
    """Profile a raw batch, combining rule-based and statistical detection."""
    profile = Profile()
    total = len(records)
    json_records = [record for record in records if record.rail == "UPI"]
    parsed_records = [record for record in json_records if record.parsed is not None]

    # ---- per-field completeness, cardinality and format families ----------
    field_report: dict[str, Any] = {}
    for name in PROFILED_FIELDS:
        present = 0
        nulls = 0
        blanks = 0
        values: list[str] = []
        families: Counter[str] = Counter()
        for record in parsed_records:
            assert record.parsed is not None
            if name not in record.parsed:
                continue
            present += 1
            raw = record.parsed[name]
            if raw is None:
                nulls += 1
            elif isinstance(raw, str) and not raw.strip():
                blanks += 1
            else:
                values.append(str(raw))
            classifier = FORMAT_CLASSIFIERS.get(name)
            if classifier is not None:
                families[classifier(raw)] += 1
        entry: dict[str, Any] = {
            "required": name in REQUIRED_FIELDS,
            "records_considered": len(parsed_records),
            "present": present,
            "absent": len(parsed_records) - present,
            "null": nulls,
            "blank": blanks,
            "populated": len(values),
            "distinct_populated": len(set(values)),
            "completeness_rate": round(len(values) / len(parsed_records), 6) if parsed_records else None,
        }
        if families:
            entry["format_families"] = dict(families.most_common())
            entry["format_family_count"] = len(families)
        field_report[name] = entry
    profile.fields = field_report

    # ---- numeric distribution of amounts ---------------------------------
    amounts: list[Decimal] = []
    amount_owner: list[str] = []
    for record in parsed_records:
        assert record.parsed is not None
        raw = record.parsed.get("amount")
        if raw is None:
            continue
        text = str(raw).strip()
        candidate = text.replace(",", "") if _THOUSANDS.match(text) else text
        try:
            value = Decimal(candidate)
        except (InvalidOperation, ValueError):
            continue
        if value <= 0:
            continue
        amounts.append(value)
        amount_owner.append(record.name)

    if amounts:
        floats = sorted(float(value) for value in amounts)
        field_report["amount"]["distribution"] = {
            "count": len(floats),
            "min": round(floats[0], 2),
            "p25": round(_percentile(floats, 0.25), 2),
            "median": round(_percentile(floats, 0.50), 2),
            "p75": round(_percentile(floats, 0.75), 2),
            "p95": round(_percentile(floats, 0.95), 2),
            "p99": round(_percentile(floats, 0.99), 2),
            "max": round(floats[-1], 2),
            "mean": round(statistics.fmean(floats), 2),
            "note": (
                "The gap between the mean and the median is the signature of the log-normal tail "
                "that makes a mean-based outlier test unusable on this field."
            ),
        }

    # ---- outliers ---------------------------------------------------------
    statistical_per_record: dict[str, list[str]] = defaultdict(list)
    outlier_report: dict[str, Any] = {
        "method": "modified z-score (median/MAD, Iglewicz & Hoaglin) on log10(amount)",
        "threshold": MODIFIED_Z_THRESHOLD,
        "rationale": (
            "Amounts are log-normal and heavy-tailed. A mean/standard-deviation z-score is "
            "contaminated by the very tail it is meant to find, and assumes a symmetry this "
            "field does not have. The median/MAD estimator has a 50% breakdown point, and the "
            "log transform makes the distribution approximately symmetric so the test is valid."
        ),
        "flagged_high": 0,
        "flagged_low": 0,
        "round_suspicious": 0,
    }
    if len(amounts) >= 8:
        logs = [math.log10(float(value)) for value in amounts]
        scores, log_median, log_mad = modified_z_scores(logs)
        median_amount = Decimal(str(round(10 ** log_median, 2)))
        iqr_low = _percentile(sorted(logs), 0.25)
        iqr_high = _percentile(sorted(logs), 0.75)
        iqr = iqr_high - iqr_low
        iqr_flagged = sum(
            1 for value in logs if value < iqr_low - 1.5 * iqr or value > iqr_high + 1.5 * iqr
        )
        high_examples: list[dict[str, Any]] = []
        for name, value, score in zip(amount_owner, amounts, scores):
            if score > MODIFIED_Z_THRESHOLD:
                statistical_per_record[name].append("AMOUNT_OUTLIER_HIGH")
                outlier_report["flagged_high"] += 1
                if len(high_examples) < 10:
                    high_examples.append(
                        {"record": name, "amount": str(value), "modified_z": round(score, 3)}
                    )
            elif score < -MODIFIED_Z_THRESHOLD:
                statistical_per_record[name].append("AMOUNT_OUTLIER_LOW")
                outlier_report["flagged_low"] += 1
            if (
                value % ROUND_MULTIPLE == 0
                and median_amount > 0
                and value >= median_amount * ROUND_MEDIAN_FACTOR
            ):
                statistical_per_record[name].append("AMOUNT_ROUND_SUSPICIOUS")
                outlier_report["round_suspicious"] += 1
        outlier_report.update(
            {
                "log10_median": round(log_median, 5),
                "log10_mad": round(log_mad, 5),
                "implied_median_amount": str(median_amount),
                "round_rule": (
                    f"exact multiple of {ROUND_MULTIPLE} and at least "
                    f"{ROUND_MEDIAN_FACTOR}x the batch median"
                ),
                "iqr_cross_check_flagged": iqr_flagged,
                "iqr_note": (
                    "Tukey's 1.5xIQR fence is reported as an independent cross-check. It is more "
                    "permissive here, which is expected: it is a quartile rule, not a scaled "
                    "deviation test."
                ),
                "highest_scoring_examples": high_examples,
            }
        )
    profile.outliers = outlier_report

    # ---- Benford ----------------------------------------------------------
    profile.benford = benford_first_digit(amounts)

    # ---- uniqueness -------------------------------------------------------
    hash_groups: dict[str, list[str]] = defaultdict(list)
    identity_groups: dict[str, list[str]] = defaultdict(list)
    for record in records:
        hash_groups[record.payload_hash].append(record.name)
        identity = record.logical_id or ""
        if identity:
            identity_groups[identity].append(record.name)

    exact_duplicate_groups = {
        digest: names for digest, names in hash_groups.items() if len(names) > 1
    }
    repeated_identities = {
        identity: names for identity, names in identity_groups.items() if len(names) > 1
    }
    conflicting_identities = {
        identity: names
        for identity, names in repeated_identities.items()
        if len({_hash_of(records, name) for name in names}) > 1
    }
    profile.uniqueness = {
        "messages": total,
        "distinct_payload_hashes": len(hash_groups),
        "exact_duplicate_groups": len(exact_duplicate_groups),
        "redundant_exact_copies": sum(len(names) - 1 for names in exact_duplicate_groups.values()),
        "distinct_logical_identities": len(identity_groups),
        "repeated_logical_identities": len(repeated_identities),
        "conflicting_logical_identities": len(conflicting_identities),
        "conflict_examples": [
            {"logical_id": identity, "records": names}
            for identity, names in list(conflicting_identities.items())[:10]
        ],
        "note": (
            "Two different duplicate phenomena are separated here. A repeated identity with one "
            "payload hash is an idempotent redelivery and is safe to deduplicate. A repeated "
            "identity with differing hashes is a source disagreement; deduplicating it would "
            "silently discard one party's version of a payment."
        ),
    }

    # ---- timeliness -------------------------------------------------------
    observed: list[datetime] = []
    for name, assessment in assessments.items():
        if assessment.cleaned and isinstance(assessment.cleaned.get("timestamp"), datetime):
            observed.append(assessment.cleaned["timestamp"])
    if observed:
        observed.sort()
        lags = [(BATCH_ANCHOR - moment).total_seconds() / 3600 for moment in observed]
        profile.timeliness = {
            "batch_anchor_utc": BATCH_ANCHOR.isoformat(),
            "earliest_event_utc": observed[0].isoformat(),
            "latest_event_utc": observed[-1].isoformat(),
            "event_span_days": round((observed[-1] - observed[0]).total_seconds() / 86400, 3),
            "ingest_lag_hours_median": round(statistics.median(lags), 3),
            "ingest_lag_hours_p95": round(_percentile(sorted(lags), 0.95), 3),
            "ingest_lag_hours_max": round(max(lags), 3),
            "note": (
                "Lag is measured against the pinned batch anchor, not the host clock, so the "
                "figure is reproducible. It is a batch-arrival lag, not a rail settlement latency."
            ),
        }

    # ---- merge detections and score dimensions ---------------------------
    per_record: dict[str, list[str]] = {}
    for record in records:
        codes = set(assessments[record.name].detected) if record.name in assessments else set()
        codes.update(statistical_per_record.get(record.name, ()))
        per_record[record.name] = sorted(codes)
    profile.per_record = per_record

    counts: Counter[str] = Counter()
    for codes in per_record.values():
        counts.update(codes)
    profile.defect_counts = dict(sorted(counts.items()))

    incidence: dict[str, Any] = {}
    for dimension in DIMENSIONS:
        affected = sum(
            1
            for codes in per_record.values()
            if any(DEFECTS[code].dimension == dimension for code in codes if code in DEFECTS)
        )
        incidence[dimension] = {
            "records_affected": affected,
            "incidence_rate": round(affected / total, 6) if total else None,
            "conformance_rate": round(1 - affected / total, 6) if total else None,
        }
    clean_records = sum(1 for codes in per_record.values() if not codes)
    profile.dimension_incidence = {
        "formula": (
            "conformance_rate(d) = 1 - |records with at least one detected defect of dimension d| "
            "/ |records|. Dimensions are reported separately and never averaged into a single "
            "score: a batch that is 100% complete and 60% valid is not '80% good'."
        ),
        "by_dimension": incidence,
        "records_with_no_detected_defect": clean_records,
        "fully_conforming_rate": round(clean_records / total, 6) if total else None,
    }

    profile.summary = {
        "messages_profiled": total,
        "upi_json_messages": len(json_records),
        "iso20022_xml_messages": total - len(json_records),
        "json_parse_failures": len(json_records) - len(parsed_records),
        "distinct_defect_classes_observed": len(counts),
        "defect_instances_observed": sum(counts.values()),
        "profiled_before_cleaning": True,
    }
    return profile


def _hash_of(records: Sequence[RawRecord], name: str) -> str:
    for record in records:
        if record.name == name:
            return record.payload_hash
    return ""


def render_markdown(profile: Profile) -> str:
    """Render the headline profile tables for the documentation."""
    lines: list[str] = ["### Field completeness and format spread", ""]
    lines.append("| Field | Required | Populated | Null | Blank | Absent | Distinct | Format families |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
    for name, entry in profile.fields.items():
        lines.append(
            "| `{name}` | {req} | {pop} | {null} | {blank} | {absent} | {distinct} | {families} |".format(
                name=name,
                req="yes" if entry["required"] else "no",
                pop=entry["populated"],
                null=entry["null"],
                blank=entry["blank"],
                absent=entry["absent"],
                distinct=entry["distinct_populated"],
                families=entry.get("format_family_count", "--"),
            )
        )
    lines += ["", "### Detected defects by class", "", "| Code | Dimension | Records |", "|---|---|---:|"]
    for code, count in sorted(profile.defect_counts.items(), key=lambda item: -item[1]):
        dimension = DEFECTS[code].dimension if code in DEFECTS else "?"
        lines.append(f"| `{code}` | {dimension} | {count} |")
    return "\n".join(lines)


if __name__ == "__main__":  # pragma: no cover - CLI helper
    import argparse
    from pathlib import Path

    from .ingestion import read_raw_batch

    parser = argparse.ArgumentParser(description="Profile a raw batch before cleaning.")
    parser.add_argument("--input", type=Path, default=Path("data/generated"))
    parser.add_argument("--output", type=Path, default=Path("output/profile.json"))
    args = parser.parse_args()
    raw, assessments = read_raw_batch(args.input)
    result = profile_batch(raw, assessments)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result.as_dict(), indent=2), encoding="utf-8")
    print(args.output)
