"""Screening tests: blocking must be exact, and recall must be measurable."""

from __future__ import annotations

from pathlib import Path

import pytest

from paytrace.models import CanonicalPayment, SanctionsEntry
from paytrace.screening import (
    DEFAULT_THRESHOLD,
    ScreeningIndex,
    comparison_key,
    full_key,
    load_sanctions_csv,
    naive_pair_count,
    screen_payments,
    screen_payments_indexed,
    threshold_sweep,
    trigrams,
)
from paytrace.generators import CORPORATE_NAMES, MERCHANT_NAMES

SNAPSHOT = Path("data/reference/uk_sanctions_snapshot.synthetic.csv")
CYRILLIC_A = "а"


def _payment(index: int, creditor_name: str, debtor_name: str = "Payer One") -> CanonicalPayment:
    return CanonicalPayment(
        source_message_id=f"m{index}",
        business_payment_id=f"p{index}",
        event_id=f"e{index}",
        rail="UPI",
        amount="10",
        currency="INR",
        status="SUCCESS",
        debtor_token=f"d{index}",
        creditor_token=f"c{index}",
        debtor_name=debtor_name,
        creditor_name=creditor_name,
        occurred_at="2026-10-20T06:00:00Z",
        payload_hash="a" * 64,
    )


@pytest.fixture(scope="module")
def entries():
    return load_sanctions_csv(SNAPSHOT)


@pytest.fixture(scope="module")
def index(entries):
    return ScreeningIndex.build(entries)


# ---------------------------------------------------------------------------
# Comparison keys
# ---------------------------------------------------------------------------


def test_legal_suffixes_are_stripped_from_the_comparison_key():
    assert comparison_key("Northwind Trading Ltd") == "northwind trading"
    assert comparison_key("Northwind Trading Limited") == "northwind trading"
    assert comparison_key("Northwind Trading Company") == "northwind trading"


def test_full_key_retains_every_token():
    assert full_key("Northwind Trading Ltd") == "northwind trading ltd"


def test_suffix_stripping_never_empties_a_name():
    """A company literally called "Holdings" must still have a key."""
    assert comparison_key("Holdings") == "holdings"


def test_homoglyph_folds_into_the_same_key():
    assert comparison_key(f"Northwind Tr{CYRILLIC_A}ding") == comparison_key("Northwind Trading")


def test_trigrams_are_padded_so_prefixes_are_indexed():
    grams = trigrams("abc")
    assert "  a" in grams and "abc" in grams


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------


def test_screening_creates_review_for_exact_party_name():
    results = screen_payments(
        [_payment(1, "Northwind Trading")],
        [SanctionsEntry(entry_id="x", name="Northwind Trading")],
    )
    assert len(results) == 1
    assert results[0].method == "exact"
    assert results[0].disposition == "review"


def test_screening_ignores_missing_party_names():
    payment = _payment(2, "", debtor_name="")
    results = screen_payments(
        [payment], [SanctionsEntry(entry_id="x", name="Northwind Trading")]
    )
    assert results == []


def test_alias_match_is_labelled_as_such():
    results = screen_payments(
        [_payment(3, "Veridian Maritime")],
        [
            SanctionsEntry(
                entry_id="x", name="Veridian Marine Holdings", aliases=["Veridian Maritime"]
            )
        ],
    )
    assert results and results[0].method in {"exact", "alias"}


def test_homoglyph_match_is_labelled_confusable(index):
    results = screen_payments_indexed(
        [_payment(4, f"Northwind Tr{CYRILLIC_A}ding")], index
    ).candidates
    assert results, "a homoglyph substitution must still be caught"
    assert results[0].method == "confusable", (
        "the reviewer needs to know the match only appeared after folding"
    )


def test_corrupted_legal_suffix_still_matches(index):
    """Regression test for a recall hole found by measurement.

    Suffix stripping is only safe when the suffix is spelled correctly. A
    corrupted "Holings" does not strip, so comparing stripped forms scored 0.79
    and missed the match. Scoring both forms closes the hole.
    """
    results = screen_payments_indexed([_payment(5, "Veridian Marine Holings")], index).candidates
    assert results, "corrupted suffix must not defeat the match"
    assert results[0].matched_entry_id == "UKSL-SYN-005"


def test_single_character_deletion_still_matches(index):
    results = screen_payments_indexed([_payment(6, "Nortwind Trading")], index).candidates
    assert results and results[0].matched_entry_id == "UKSL-SYN-002"


def test_legitimate_names_raise_no_candidates(index):
    """The precision side: no ordinary counterparty may be flagged."""
    payments = [
        _payment(100 + position, name)
        for position, name in enumerate(list(MERCHANT_NAMES) + list(CORPORATE_NAMES))
    ]
    run = screen_payments_indexed(payments, index)
    assert run.candidates == [], [
        (candidate.screened_name, candidate.matched_name, candidate.score)
        for candidate in run.candidates
    ]


# ---------------------------------------------------------------------------
# Blocking
# ---------------------------------------------------------------------------


def test_blocking_reduces_pairs_substantially(index):
    payments = [_payment(index_, name) for index_, name in enumerate(MERCHANT_NAMES)]
    run = screen_payments_indexed(payments, index)
    assert run.pairs_scored < run.pairs_without_blocking
    assert run.reduction_ratio > 0.5


def test_blocking_does_not_change_the_result(index, entries):
    """Blocking is an optimisation, so it must be exactness-preserving.

    If disabling the index changed the candidate set, that would be a recall
    bug rather than a speed difference.
    """

    class NoBlocking(ScreeningIndex):
        def candidates(self, *keys: str):
            return set(self.variants)

    unblocked = NoBlocking(
        entries=index.entries, postings=index.postings, variants=index.variants
    )
    payments = [
        _payment(1, "Northwind Trading"),
        _payment(2, f"Northwind Tr{CYRILLIC_A}ding"),
        _payment(3, "Nortwind Trading"),
        _payment(4, "Veridian Marine Holings"),
        _payment(5, "Harborline Grocers"),
        _payment(6, "Orlov Petrochem"),
    ]
    with_index = screen_payments_indexed(payments, index).candidates
    without_index = screen_payments_indexed(payments, unblocked).candidates
    assert [
        (candidate.business_payment_id, candidate.matched_entry_id, candidate.score)
        for candidate in with_index
    ] == [
        (candidate.business_payment_id, candidate.matched_entry_id, candidate.score)
        for candidate in without_index
    ]


def test_naive_pair_count_matches_the_reported_denominator(index, entries):
    payments = [_payment(index_, name) for index_, name in enumerate(MERCHANT_NAMES)]
    run = screen_payments_indexed(payments, index)
    assert run.pairs_without_blocking == naive_pair_count(run.parties_screened, entries)


# ---------------------------------------------------------------------------
# Determinism and thresholds
# ---------------------------------------------------------------------------


def test_results_are_deterministic_across_runs(index):
    payments = [_payment(index_, name) for index_, name in enumerate(MERCHANT_NAMES)]
    payments.append(_payment(999, "Northwind Trading Company"))
    first = screen_payments_indexed(payments, index).candidates
    second = screen_payments_indexed(payments, index).candidates
    assert [candidate.model_dump() for candidate in first] == [
        candidate.model_dump() for candidate in second
    ]


def test_exact_evidence_wins_a_score_tie(index):
    """Suffix stripping can make an alias key equal the primary name key.

    On that tie the reviewer should be shown the stronger evidence.
    """
    results = screen_payments_indexed([_payment(7, "Northwind Trading")], index).candidates
    assert results[0].method == "exact"


def test_threshold_sweep_reports_the_recall_precision_tradeoff(entries):
    payments = [
        _payment(1, "Northwind Trading"),
        _payment(2, "Nortwind Trading"),
        _payment(3, "Harborline Grocers"),
        _payment(4, "Granite Books"),
    ]
    truth = {"p1": True, "p2": True, "p3": False, "p4": False}
    rows = threshold_sweep(payments, entries, truth, thresholds=(0.80, 0.86, 1.00))
    assert len(rows) == 3
    recalls = [row["recall"] for row in rows]
    assert recalls[0] >= recalls[-1], "a higher threshold cannot increase recall"
    for row in rows:
        assert row["f2"] is not None


def test_default_threshold_favours_recall():
    assert DEFAULT_THRESHOLD < 0.9, (
        "in screening a missed match costs more than a reviewed false positive"
    )
