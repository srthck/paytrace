"""Sanctions-screening candidate generation with a blocking index.

This is a *candidate generator* feeding a human review queue, not a compliance
decision engine. Nothing here blocks a payment and no output is a legal finding.
What it does claim is that its recall is measured rather than asserted, which is
the part most naive implementations get wrong.

Three design decisions carry the weight.

**Blocking, because the naive comparison does not scale.** Comparing every party
against every list entry is O(parties x entries x aliases) string similarities.
At 24,000 parties against a real list of ~90,000 entries that is over two
billion comparisons per batch. The screener therefore builds an inverted
character-trigram index over the reference list and only scores pairs that share
enough trigrams to have any chance of clearing the similarity threshold. The
reduction ratio is reported on every run, so the saving is a measured number
rather than a claim.

**Folding confusables, but only inside the comparator.** Substituting Cyrillic
"а" for Latin "a" in a party name is a real sanctions-evasion technique, and it
defeats byte comparison completely while being invisible to a human reviewer.
The index and the comparator therefore work on a reduced Unicode TR39 skeleton.
The fold is never written back to the stored record, because merging two
genuinely different parties is its own failure mode -- see
:mod:`paytrace.cleaning`.

**Recall is weighted over precision.** In screening, a false positive costs a
reviewer a few minutes and a false negative can be a sanctions breach. The
default threshold is therefore set below the point that maximises F1, and
:func:`threshold_sweep` publishes the whole trade-off curve so the choice is
visible and arguable rather than buried in a constant.
"""

from __future__ import annotations

import csv
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Iterable, Sequence

from .cleaning import confusable_skeleton, has_confusable
from .models import CanonicalPayment, SanctionsEntry, ScreeningCandidate

#: Similarity at or above which a fuzzy pair becomes a review candidate.
#: Deliberately below the F1-maximising value; see the module docstring.
DEFAULT_THRESHOLD = 0.86

#: Trigrams a candidate pair must share before it is scored at all.
#: Set from the deletion tolerance of the similarity threshold: a single
#: character edit in a 20-character name destroys at most 3 trigrams, so
#: requiring 2 shared trigrams cannot discard a pair that would have matched.
MIN_SHARED_TRIGRAMS = 2

_NON_ALNUM = re.compile(r"[^a-z0-9]+")

#: Evidence strength, strongest first. Used to break score ties deterministically.
_METHOD_RANK = {"exact": 0, "alias": 1, "confusable": 2, "fuzzy": 3}

#: Corporate suffixes stripped before comparison. "Northwind Trading Ltd" and
#: "Northwind Trading" are the same counterparty for screening purposes, and
#: leaving the suffix in place depresses the similarity score of a true match.
LEGAL_SUFFIXES = (
    "ltd", "limited", "llc", "inc", "incorporated", "plc", "gmbh", "sa", "sas",
    "bv", "nv", "ag", "pte", "pty", "co", "company", "corp", "corporation",
    "holdings", "group", "llp", "lp",
)


def _normalise(value: str) -> str:
    """Lower-case, strip punctuation, collapse whitespace."""
    return _NON_ALNUM.sub(" ", value.lower()).strip()


def full_key(value: str) -> str:
    """Confusable-folded, punctuation-stripped key with every token retained."""
    return _normalise(confusable_skeleton(value))


def comparison_key(value: str) -> str:
    """The suffix-stripped key the index and the comparator work on.

    Applies, in order: Unicode confusable folding, lower-casing, punctuation
    stripping, and legal-suffix removal. Every step is justified by a specific
    evasion or false-negative mode rather than being generic tidying.
    """
    tokens = [token for token in full_key(value).split() if token]
    while len(tokens) > 1 and tokens[-1] in LEGAL_SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


def comparison_key_unfolded(value: str) -> str:
    """Suffix-stripped key *without* confusable folding.

    Used to tell a genuine exact match apart from one that only became exact
    after homoglyphs were folded. A reviewer needs to know which of the two
    they are looking at: the second is evidence of deliberate evasion.
    """
    tokens = [token for token in _normalise(value).split() if token]
    while len(tokens) > 1 and tokens[-1] in LEGAL_SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


def key_pair(value: str) -> tuple[str, str]:
    """Both normalised forms of a name: suffix-stripped and full.

    Both are needed because suffix stripping is only safe when the suffix is
    spelled correctly. "Veridian Marine Holdings" reduces to "veridian marine",
    but a corrupted "Veridian Marine Holings" does not reduce at all, so
    comparing the two stripped forms scores 0.79 and misses a true match.
    Scoring the stripped and full forms and taking the better of the two closes
    that hole. This asymmetry was found by measuring recall against labelled
    truth, not by inspection.
    """
    return comparison_key(value), full_key(value)


def trigrams(value: str) -> set[str]:
    """Padded character trigrams of a comparison key."""
    padded = f"  {value} "
    return {padded[index : index + 3] for index in range(len(padded) - 2)}


@dataclass
class ScreeningIndex:
    """Inverted trigram index over a sanctions reference list."""

    entries: list[SanctionsEntry] = field(default_factory=list)
    #: trigram -> set of (entry position, name variant position)
    postings: dict[str, set[tuple[int, int]]] = field(default_factory=lambda: defaultdict(set))
    #: (entry position, variant position) -> (stripped key, full key, display name, is_alias)
    variants: dict[tuple[int, int], tuple[str, str, str, bool]] = field(default_factory=dict)

    @classmethod
    def build(cls, entries: Iterable[SanctionsEntry]) -> "ScreeningIndex":
        index = cls(entries=list(entries))
        for entry_position, entry in enumerate(index.entries):
            names = [(entry.name, False)] + [(alias, True) for alias in entry.aliases]
            for variant_position, (name, is_alias) in enumerate(names):
                stripped, full = key_pair(name)
                if not stripped:
                    continue
                index.variants[(entry_position, variant_position)] = (stripped, full, name, is_alias)
                for gram in trigrams(stripped) | trigrams(full):
                    index.postings[gram].add((entry_position, variant_position))
        return index

    @property
    def variant_count(self) -> int:
        return len(self.variants)

    def candidates(self, *keys: str) -> set[tuple[int, int]]:
        """Reference variants sharing enough trigrams with any query key."""
        populated = [key for key in keys if key]
        if not populated:
            return set()
        query: set[str] = set()
        for key in populated:
            query |= trigrams(key)
        tally: dict[tuple[int, int], int] = defaultdict(int)
        for gram in query:
            for reference in self.postings.get(gram, ()):
                tally[reference] += 1
        required = MIN_SHARED_TRIGRAMS if len(query) >= 5 else 1
        return {reference for reference, shared in tally.items() if shared >= required}


def _bounded_ratio(
    query: str,
    reference: str,
    threshold: float,
    matchers: dict[str, SequenceMatcher],
) -> float:
    """Similarity, skipping the expensive computation when it cannot clear ``threshold``.

    ``real_quick_ratio`` (length-based) and ``quick_ratio`` (multiset-based) are
    both upper bounds on ``ratio``, so a bound below the threshold proves the
    pair cannot match and the quadratic matching-block search is skipped. This
    is exact, not approximate: no pair that would have matched is discarded.

    The matcher is cached **per reference string** and the query is swapped in
    with ``set_seq1``. ``difflib`` caches its ``b``-sequence index and character
    counts on ``set_seq2``, so constructing a fresh ``SequenceMatcher`` for every
    pair rebuilds that index on every comparison. At 12,660 messages that was
    252,818 index builds and the single largest cost in the whole pipeline;
    caching reduces it to one build per distinct reference name variant. All
    three ratio functions are symmetric in their arguments, so swapping which
    side is ``a`` cannot change a score.
    """
    matcher = matchers.get(reference)
    if matcher is None:
        matcher = SequenceMatcher(None, "", reference)
        matchers[reference] = matcher
    matcher.set_seq1(query)
    if matcher.real_quick_ratio() < threshold or matcher.quick_ratio() < threshold:
        return 0.0
    return matcher.ratio()


@dataclass
class ScreeningRun:
    """Candidates plus the measured cost of producing them."""

    candidates: list[ScreeningCandidate] = field(default_factory=list)
    parties_screened: int = 0
    reference_variants: int = 0
    pairs_scored: int = 0
    pairs_without_blocking: int = 0
    threshold: float = DEFAULT_THRESHOLD

    @property
    def reduction_ratio(self) -> float:
        if not self.pairs_without_blocking:
            return 0.0
        return 1 - self.pairs_scored / self.pairs_without_blocking

    def as_dict(self) -> dict[str, object]:
        return {
            "threshold": self.threshold,
            "parties_screened": self.parties_screened,
            "reference_name_variants": self.reference_variants,
            "pairs_scored_with_blocking": self.pairs_scored,
            "pairs_required_without_blocking": self.pairs_without_blocking,
            "candidate_pair_reduction_ratio": round(self.reduction_ratio, 6),
            "candidates_raised": len(self.candidates),
            "reviews_raised": sum(1 for item in self.candidates if item.disposition == "review"),
            "method_mix": {
                method: sum(1 for item in self.candidates if item.method == method)
                for method in ("exact", "alias", "confusable", "fuzzy")
            },
            "blocking": {
                "strategy": "inverted character-trigram index over the reference list",
                "min_shared_trigrams": MIN_SHARED_TRIGRAMS,
                "justification": (
                    "A single character edit destroys at most three trigrams, so requiring two "
                    "shared trigrams cannot discard a pair that would clear the similarity "
                    "threshold. Recall is preserved by construction, not by hope."
                ),
            },
        }


def screen_payments_indexed(
    payments: Iterable[CanonicalPayment],
    index: ScreeningIndex,
    *,
    threshold: float = DEFAULT_THRESHOLD,
) -> ScreeningRun:
    """Screen payments against a prebuilt index, recording the work done."""
    run = ScreeningRun(threshold=threshold, reference_variants=index.variant_count)
    # One matcher per distinct reference string, reused across every query.
    matchers: dict[str, SequenceMatcher] = {}

    for payment in payments:
        for role, token, label in (
            ("debtor", payment.debtor_token, payment.debtor_name or ""),
            ("creditor", payment.creditor_token, payment.creditor_name or ""),
        ):
            if not label.strip():
                continue
            key, query_full = key_pair(label)
            if not key:
                continue
            run.parties_screened += 1
            run.pairs_without_blocking += index.variant_count

            unfolded_key = comparison_key_unfolded(label)
            was_confusable = has_confusable(label)
            best: dict[int, tuple[float, str, str, str]] = {}

            # Sorted, so the candidate order -- and therefore the reported
            # method on a score tie -- is identical on every run. Iterating a
            # set here would make the output non-reproducible.
            for reference in sorted(index.candidates(key, query_full)):
                run.pairs_scored += 1
                entry_position, _ = reference
                reference_key, reference_full, reference_name, is_alias = index.variants[reference]

                if unfolded_key == reference_key and not was_confusable:
                    score, method = 1.0, "alias" if is_alias else "exact"
                elif key == reference_key:
                    # Equal only after folding: the difference was homoglyphs.
                    score, method = 1.0, "confusable" if was_confusable else ("alias" if is_alias else "exact")
                else:
                    # Best of the stripped and full comparisons. See `key_pair`.
                    score = max(
                        _bounded_ratio(key, reference_key, threshold, matchers),
                        _bounded_ratio(query_full, reference_full, threshold, matchers),
                    )
                    if score < threshold:
                        continue
                    method = "fuzzy"

                current = best.get(entry_position)
                # On an equal score, report the strongest evidence. Legal-suffix
                # stripping can make an alias key identical to the primary name
                # key, and "exact" is the more informative label for a reviewer.
                if (
                    current is None
                    or score > current[0]
                    or (score == current[0] and _METHOD_RANK[method] < _METHOD_RANK[current[1]])
                ):
                    best[entry_position] = (score, method, reference_name, key)

            for entry_position, (score, method, reference_name, screened) in best.items():
                entry = index.entries[entry_position]
                run.candidates.append(
                    ScreeningCandidate(
                        business_payment_id=payment.business_payment_id,
                        party_role=role,
                        party_token=token,
                        matched_entry_id=entry.entry_id,
                        matched_name=reference_name,
                        score=1.0 if score >= 1.0 else round(score, 4),
                        method=method,
                        disposition="review",
                        screened_name=screened,
                    )
                )
    return run


def screen_payments(
    payments: Iterable[CanonicalPayment],
    entries: Iterable[SanctionsEntry],
    *,
    threshold: float = DEFAULT_THRESHOLD,
) -> list[ScreeningCandidate]:
    """Convenience wrapper returning candidates only."""
    return screen_payments_indexed(
        payments, ScreeningIndex.build(entries), threshold=threshold
    ).candidates


def threshold_sweep(
    payments: Sequence[CanonicalPayment],
    entries: Sequence[SanctionsEntry],
    truth: dict[str, bool],
    thresholds: Sequence[float] = (0.70, 0.75, 0.80, 0.84, 0.86, 0.88, 0.90, 0.94, 1.00),
) -> list[dict[str, object]]:
    """Precision/recall/F-measure across thresholds against labelled truth.

    ``truth`` maps ``business_payment_id`` to whether the payment genuinely
    involves a listed party. ``F2`` is reported alongside ``F1`` because
    screening weights recall above precision, and F2 is the measure that
    reflects that preference.
    """
    index = ScreeningIndex.build(entries)
    rows: list[dict[str, object]] = []
    for threshold in thresholds:
        run = screen_payments_indexed(payments, index, threshold=threshold)
        flagged = {candidate.business_payment_id for candidate in run.candidates}
        true_positive = sum(1 for key, expected in truth.items() if expected and key in flagged)
        false_positive = sum(1 for key, expected in truth.items() if not expected and key in flagged)
        false_negative = sum(1 for key, expected in truth.items() if expected and key not in flagged)
        precision = true_positive / (true_positive + false_positive) if true_positive + false_positive else None
        recall = true_positive / (true_positive + false_negative) if true_positive + false_negative else None
        rows.append(
            {
                "threshold": threshold,
                "true_positives": true_positive,
                "false_positives": false_positive,
                "false_negatives": false_negative,
                "precision": round(precision, 4) if precision is not None else None,
                "recall": round(recall, 4) if recall is not None else None,
                "f1": _f_measure(precision, recall, 1.0),
                "f2": _f_measure(precision, recall, 2.0),
                "candidates_raised": len(run.candidates),
            }
        )
    return rows


def _f_measure(precision: float | None, recall: float | None, beta: float) -> float | None:
    if not precision or not recall:
        return 0.0 if precision is not None and recall is not None else None
    beta_squared = beta * beta
    denominator = beta_squared * precision + recall
    if denominator == 0:
        return 0.0
    return round((1 + beta_squared) * precision * recall / denominator, 4)


def synthetic_entries() -> list[SanctionsEntry]:
    """Minimal built-in reference used when no CSV snapshot is supplied."""
    return [
        SanctionsEntry(
            entry_id="UKSL-SYN-001",
            name="Example Sanctions Entity",
            aliases=["Example Sanctions"],
            country="GB",
            programme="SYNTHETIC-DEMO",
        ),
        SanctionsEntry(
            entry_id="UKSL-SYN-002",
            name="Northwind Trading",
            aliases=["Northwind Trading Company"],
            country="GB",
            programme="SYNTHETIC-DEMO",
        ),
    ]


def load_sanctions_csv(path: Path) -> list[SanctionsEntry]:
    """Load a versioned reference snapshot.

    The loader records nothing about provenance itself: the snapshot's own
    README carries the source URL, download timestamp and SHA-256. That split
    is deliberate -- provenance belongs with the artefact, not the parser.
    """
    with Path(path).open(newline="", encoding="utf-8") as handle:
        return [
            SanctionsEntry(
                entry_id=row["entry_id"],
                name=row["name"],
                aliases=[alias for alias in row.get("aliases", "").split("|") if alias],
                country=row.get("country") or None,
                programme=row.get("programme") or None,
            )
            for row in csv.DictReader(handle)
        ]


def naive_pair_count(parties: int, entries: Sequence[SanctionsEntry]) -> int:
    """Comparisons a blocking-free screener would perform. Used in the benchmark."""
    variants = sum(1 + len(entry.aliases) for entry in entries)
    return parties * variants
