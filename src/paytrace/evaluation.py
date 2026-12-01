"""Scoring the pipeline against ground truth.

This module is what separates PayTrace from a pipeline that merely *claims*
data quality. The generator injected a known set of defects and recorded them in
a manifest the pipeline never reads. Here that manifest is opened and used to
score three independent things:

1. **Defect detection**, per class, as precision / recall / F1.
2. **Disposition accuracy** -- did every message end up in the bucket it should
   have, as a confusion matrix over the four dispositions.
3. **Screening recall**, by evasion variant, so the homoglyph case is scored
   separately from the plain exact match.

The distinction between deterministic and statistical classes is enforced here
rather than glossed over:

* For **deterministic** classes the detector is a rule, so the target is exact
  agreement. Precision and recall are both meaningful, and anything below 1.0
  is a bug in our rules rather than an acceptable error rate.
* For **statistical** classes precision is *not* well defined against this
  truth set. A record the generator did not touch can still be a legitimate
  extreme value of a heavy-tailed distribution, so counting it as a false
  positive would penalise the detector for being right. These classes are
  therefore reported as recall against injected extremes plus an overall flag
  rate, with the limitation stated in the output itself.

Reporting a single blended accuracy number across both groups would hide
exactly the thing a reader needs to know, so this module refuses to compute one.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .defects import DEFECTS, DETERMINISTIC_CODES, STATISTICAL_CODES
from .models import PipelineRecord, ScreeningCandidate

DISPOSITIONS = ("accepted", "quarantined", "duplicate-delivery", "conflicting-delivery")


@dataclass
class ClassScore:
    code: str
    true_positives: int = 0
    false_positives: int = 0
    false_negatives: int = 0

    @property
    def support(self) -> int:
        return self.true_positives + self.false_negatives

    @property
    def precision(self) -> float | None:
        denominator = self.true_positives + self.false_positives
        return self.true_positives / denominator if denominator else None

    @property
    def recall(self) -> float | None:
        return self.true_positives / self.support if self.support else None

    @property
    def f1(self) -> float | None:
        precision, recall = self.precision, self.recall
        if precision is None or recall is None or precision + recall == 0:
            return None
        return 2 * precision * recall / (precision + recall)

    def as_dict(self) -> dict[str, Any]:
        defect = DEFECTS.get(self.code)
        return {
            "code": self.code,
            "dimension": defect.dimension if defect else "unknown",
            "detector": defect.detector if defect else "unknown",
            "injected": self.support,
            "detected": self.true_positives + self.false_positives,
            "true_positives": self.true_positives,
            "false_positives": self.false_positives,
            "false_negatives": self.false_negatives,
            "precision": _round(self.precision),
            "recall": _round(self.recall),
            "f1": _round(self.f1),
        }


def _round(value: float | None, places: int = 4) -> float | None:
    return None if value is None else round(value, places)


@dataclass
class Evaluation:
    detection: dict[str, Any] = field(default_factory=dict)
    dispositions: dict[str, Any] = field(default_factory=dict)
    screening: dict[str, Any] = field(default_factory=dict)
    repairs: dict[str, Any] = field(default_factory=dict)
    verdict: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "method": {
                "basis": (
                    "A seeded generator injected a labelled defect set and wrote a ground-truth "
                    "manifest. The profiler, cleaner, pipeline and screener never read that "
                    "manifest, so this is a blind evaluation."
                ),
                "deterministic_vs_statistical": (
                    "Deterministic classes are rule-decidable and are scored on precision, recall "
                    "and F1, where the target is exact agreement. Statistical classes are scored "
                    "on recall and flag rate only, because a non-injected record can legitimately "
                    "be an extreme value and counting it as a false positive would be wrong."
                ),
                "no_blended_score": (
                    "No single accuracy figure is published across both groups: it would average "
                    "a correctness measure with an estimation measure and mean nothing."
                ),
            },
            "detection": self.detection,
            "dispositions": self.dispositions,
            "screening": self.screening,
            "repairs": self.repairs,
            "verdict": self.verdict,
        }


def evaluate(
    manifest: Mapping[str, Any],
    records: Sequence[PipelineRecord],
    per_record_detected: Mapping[str, Sequence[str]],
    candidates: Iterable[ScreeningCandidate],
) -> Evaluation:
    """Score detection, dispositions and screening against the manifest."""
    truth_records: Mapping[str, Any] = manifest["records"]
    evaluation = Evaluation()

    # ---- 1. defect detection -------------------------------------------
    scores: dict[str, ClassScore] = {}
    for name, label in truth_records.items():
        expected = set(label.get("defect_codes") or ())
        observed = set(per_record_detected.get(name, ()))
        for code in expected | observed:
            score = scores.setdefault(code, ClassScore(code=code))
            if code in expected and code in observed:
                score.true_positives += 1
            elif code in observed:
                score.false_positives += 1
            else:
                score.false_negatives += 1

    deterministic = [score for code, score in scores.items() if code in DETERMINISTIC_CODES]
    statistical = [score for code, score in scores.items() if code in STATISTICAL_CODES]
    unknown = sorted(code for code in scores if code not in DEFECTS)

    det_tp = sum(score.true_positives for score in deterministic)
    det_fp = sum(score.false_positives for score in deterministic)
    det_fn = sum(score.false_negatives for score in deterministic)

    evaluation.detection = {
        "deterministic": {
            "classes_evaluated": len(deterministic),
            "true_positives": det_tp,
            "false_positives": det_fp,
            "false_negatives": det_fn,
            "micro_precision": _round(det_tp / (det_tp + det_fp) if det_tp + det_fp else None),
            "micro_recall": _round(det_tp / (det_tp + det_fn) if det_tp + det_fn else None),
            "micro_f1": _round(
                2 * det_tp / (2 * det_tp + det_fp + det_fn) if 2 * det_tp + det_fp + det_fn else None
            ),
            "exact_agreement": det_fp == 0 and det_fn == 0,
            "per_class": [
                score.as_dict()
                for score in sorted(deterministic, key=lambda item: (-item.support, item.code))
            ],
        },
        "statistical": {
            "classes_evaluated": len(statistical),
            "note": (
                "Precision is omitted by design. These detectors flag records that are extreme "
                "relative to the batch distribution; a flagged record the generator did not touch "
                "is usually a genuine tail value, not an error."
            ),
            "per_class": [
                {
                    "code": score.code,
                    "injected": score.support,
                    "recalled": score.true_positives,
                    "recall": _round(score.recall),
                    "additional_records_flagged": score.false_positives,
                }
                for score in sorted(statistical, key=lambda item: (-item.support, item.code))
            ],
        },
        "codes_outside_registry": unknown,
    }

    # ---- 2. disposition accuracy ---------------------------------------
    by_name = {record.source_name or record.source_message_id: record for record in records}
    matrix = {expected: {actual: 0 for actual in DISPOSITIONS} for expected in DISPOSITIONS}
    missing: list[str] = []
    for name, label in truth_records.items():
        record = by_name.get(name)
        if record is None:
            missing.append(name)
            continue
        expected = label["expected_disposition"]
        if expected in matrix and record.disposition in matrix[expected]:
            matrix[expected][record.disposition] += 1

    scored = sum(sum(row.values()) for row in matrix.values())
    correct = sum(matrix[key][key] for key in DISPOSITIONS)
    per_disposition = {}
    for expected in DISPOSITIONS:
        support = sum(matrix[expected].values())
        predicted = sum(matrix[other][expected] for other in DISPOSITIONS)
        hits = matrix[expected][expected]
        per_disposition[expected] = {
            "expected": support,
            "predicted": predicted,
            "correct": hits,
            "recall": _round(hits / support if support else None),
            "precision": _round(hits / predicted if predicted else None),
        }
    evaluation.dispositions = {
        "messages_scored": scored,
        "correct": correct,
        "accuracy": _round(correct / scored if scored else None),
        "confusion_matrix": matrix,
        "per_disposition": per_disposition,
        "messages_in_manifest_not_in_run": missing,
        "note": (
            "Rows are the disposition the generator expected; columns are what the pipeline "
            "assigned. Off-diagonal cells are the interesting ones."
        ),
    }

    # ---- 3. screening recall by evasion variant ------------------------
    flagged = {candidate.business_payment_id for candidate in candidates}
    by_variant: dict[str, dict[str, int]] = {}
    expected_total = 0
    recalled_total = 0
    for name, label in truth_records.items():
        truth = label.get("screening_truth") or {}
        if not truth.get("expected_match"):
            continue
        record = by_name.get(name)
        if record is None or record.payment is None:
            # Quarantined or deduplicated before screening: not a screening miss.
            continue
        variant = truth.get("variant", "unknown")
        bucket = by_variant.setdefault(variant, {"expected": 0, "recalled": 0})
        bucket["expected"] += 1
        expected_total += 1
        if record.payment.business_payment_id in flagged:
            bucket["recalled"] += 1
            recalled_total += 1

    false_positive_payments = 0
    screened_payments = 0
    for name, label in truth_records.items():
        record = by_name.get(name)
        if record is None or record.payment is None:
            continue
        screened_payments += 1
        truth = label.get("screening_truth") or {}
        if not truth.get("expected_match") and record.payment.business_payment_id in flagged:
            false_positive_payments += 1

    evaluation.screening = {
        "payments_screened": screened_payments,
        "expected_matches_reaching_screening": expected_total,
        "recalled": recalled_total,
        "recall": _round(recalled_total / expected_total if expected_total else None),
        "by_variant": {
            variant: {**bucket, "recall": _round(bucket["recalled"] / bucket["expected"])}
            for variant, bucket in sorted(by_variant.items())
        },
        "payments_flagged_without_a_planted_match": false_positive_payments,
        "false_positive_rate": _round(
            false_positive_payments / screened_payments if screened_payments else None
        ),
        "note": (
            "Recall is reported per evasion variant because the variants are not equally hard. "
            "The homoglyph row is the one that matters: byte comparison scores zero on it."
        ),
    }

    # ---- 4. repair safety ----------------------------------------------
    repairs_by_rule: dict[str, int] = {}
    for record in records:
        for repair in record.repairs:
            repairs_by_rule[repair["rule_id"]] = repairs_by_rule.get(repair["rule_id"], 0) + 1
    repaired_then_quarantined = sum(
        1 for record in records if record.repairs and record.disposition == "quarantined"
    )
    evaluation.repairs = {
        "records_repaired": sum(1 for record in records if record.repairs),
        "repairs_applied": sum(len(record.repairs) for record in records),
        "by_rule": dict(sorted(repairs_by_rule.items())),
        "records_repaired_but_still_quarantined": repaired_then_quarantined,
        "note": (
            "A record can be repaired on one field and quarantined on another. That is the "
            "intended behaviour: partial repair never promotes an invalid record."
        ),
    }

    evaluation.verdict = {
        "deterministic_detection_exact": evaluation.detection["deterministic"]["exact_agreement"],
        "disposition_accuracy": evaluation.dispositions["accuracy"],
        "screening_recall": evaluation.screening["recall"],
        "manifest_sha256": manifest.get("manifest_sha256"),
        "generator_version": manifest.get("generator_version"),
        "generator_seed": (manifest.get("config") or {}).get("seed"),
    }
    return evaluation


def render_markdown(evaluation: Evaluation) -> str:
    """Render the detection scorecard as the Markdown table used in the docs."""
    detection = evaluation.detection["deterministic"]
    lines = [
        "| Defect class | Dimension | Injected | Detected | TP | FP | FN | Precision | Recall | F1 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in detection["per_class"]:
        lines.append(
            "| `{code}` | {dim} | {inj} | {det} | {tp} | {fp} | {fn} | {p} | {r} | {f} |".format(
                code=row["code"],
                dim=row["dimension"],
                inj=row["injected"],
                det=row["detected"],
                tp=row["true_positives"],
                fp=row["false_positives"],
                fn=row["false_negatives"],
                p=_fmt(row["precision"]),
                r=_fmt(row["recall"]),
                f=_fmt(row["f1"]),
            )
        )
    lines.append(
        "| **micro total** | -- | {inj} | {det} | {tp} | {fp} | {fn} | **{p}** | **{r}** | **{f}** |".format(
            inj=detection["true_positives"] + detection["false_negatives"],
            det=detection["true_positives"] + detection["false_positives"],
            tp=detection["true_positives"],
            fp=detection["false_positives"],
            fn=detection["false_negatives"],
            p=_fmt(detection["micro_precision"]),
            r=_fmt(detection["micro_recall"]),
            f=_fmt(detection["micro_f1"]),
        )
    )
    return "\n".join(lines)


def _fmt(value: float | None) -> str:
    return "--" if value is None else f"{value:.4f}"


def load_and_evaluate(
    manifest_path: Path,
    records: Sequence[PipelineRecord],
    per_record_detected: Mapping[str, Sequence[str]],
    candidates: Iterable[ScreeningCandidate],
) -> Evaluation:
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    return evaluate(manifest, records, per_record_detected, candidates)
