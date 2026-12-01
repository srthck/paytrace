"""Profiling tests: the statistics have to be right, not just present."""

from __future__ import annotations

import math
import random
from decimal import Decimal

import pytest

from paytrace.generators import GeneratorConfig, generate_batch
from paytrace.pipeline import run_stages
from paytrace.profiling import (
    amount_format_family,
    benford_first_digit,
    currency_format_family,
    modified_z_scores,
    profile_batch,
    render_markdown,
    timestamp_format_family,
)
from paytrace.ingestion import read_raw_batch


# ---------------------------------------------------------------------------
# Format-family classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        ("2026-10-20T06:00:00Z", "iso8601_with_offset"),
        ("2026-10-20T06:00:00+05:30", "iso8601_with_offset"),
        ("2026-10-20 06:00:00", "iso8601_naive"),
        ("1761544800", "epoch_seconds"),
        ("20/10/2026 06:00:00", "dd/mm/yyyy"),
        ("20-10-2026 06:00", "dd-mm-yyyy"),
        ("20 Oct 2026 06:00:00", "dd_mon_yyyy"),
        ("not-a-time", "unrecognised"),
        (None, "null"),
        ("   ", "blank"),
    ],
)
def test_timestamp_format_families(value, expected):
    assert timestamp_format_family(value) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        ("125.50", "plain_decimal"),
        ("-125.50", "plain_decimal_negative"),
        ("1,250.50", "comma_grouped"),
        ("1.250,50", "european_decimal"),
        ("1.2550E+2", "scientific_notation"),
        ("₹125.50", "currency_decorated"),
        ("abc", "unrecognised"),
    ],
)
def test_amount_format_families(value, expected):
    assert amount_format_family(value) == expected


def test_currency_format_families():
    assert currency_format_family("INR") == "iso4217_upper"
    assert currency_format_family("inr") == "iso4217_mixed_case"
    assert currency_format_family(" INR ") == "padded"
    assert currency_format_family("Rs.") == "non_iso_token"


# ---------------------------------------------------------------------------
# Robust outlier statistics
# ---------------------------------------------------------------------------


def test_modified_z_score_finds_the_planted_outlier():
    values = [10.0] * 40 + [11.0] * 40 + [900.0]
    scores, median, mad = modified_z_scores(values)
    assert scores[-1] > 3.5
    assert max(scores[:-1]) < 3.5


def test_modified_z_score_survives_zero_mad():
    """More than half the values identical makes MAD zero.

    Dividing by it would declare every distinct value an infinite outlier, so
    the estimator must fall back to the mean absolute deviation.
    """
    values = [5.0] * 20 + [50.0]
    scores, _, mad = modified_z_scores(values)
    assert mad == 0.0
    assert all(math.isfinite(score) for score in scores)
    assert scores[-1] > 3.5


def test_modified_z_score_is_not_dragged_by_the_tail():
    """The property a mean/stddev z-score lacks.

    With heavy contamination the sample standard deviation inflates so much
    that the outliers stop looking unusual. The median/MAD estimator does not.
    """
    import statistics

    values = [10.0] * 90 + [10000.0] * 10
    scores, _, _ = modified_z_scores(values)
    assert scores[-1] > 3.5

    mean = statistics.fmean(values)
    stdev = statistics.stdev(values)
    classic = (10000.0 - mean) / stdev
    assert classic < 3.5, "the classic z-score misses it, which is why it is not used"


# ---------------------------------------------------------------------------
# Benford
# ---------------------------------------------------------------------------


def test_benford_accepts_a_log_normal_sample():
    rng = random.Random(11)
    values = [
        Decimal(f"{rng.lognormvariate(math.log(300), 1.25):.2f}") for _ in range(4000)
    ]
    result = benford_first_digit(values)
    assert result["sample_size"] == len(values)
    assert result["mean_absolute_deviation"] < 0.012, result
    assert result["mad_verdict"] in {"close conformity", "acceptable conformity"}


def test_benford_rejects_a_uniform_sample():
    """A generator producing uniform amounts should fail conformity.

    This is the test that proves the Benford check can actually discriminate,
    rather than passing everything it is shown.
    """
    rng = random.Random(3)
    values = [Decimal(f"{rng.uniform(1000, 1999):.2f}") for _ in range(3000)]
    result = benford_first_digit(values)
    assert result["mad_verdict"] == "non-conformity", result["mean_absolute_deviation"]


def test_benford_reports_the_chi_square_caveat():
    result = benford_first_digit([Decimal("123.45")] * 50)
    assert "size-dependent" in result["interpretation_note"]


def test_benford_handles_an_empty_sample():
    assert benford_first_digit([])["sample_size"] == 0


# ---------------------------------------------------------------------------
# Whole-batch profile
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def profiled(tmp_path_factory):
    batch_dir = tmp_path_factory.mktemp("profile-batch")
    generate_batch(batch_dir, GeneratorConfig(count=700, seed=515))
    return run_stages(batch_dir)


def test_profile_is_taken_before_cleaning(profiled):
    assert profiled["profile"].summary["profiled_before_cleaning"] is True


def test_profile_counts_every_message(profiled):
    profile = profiled["profile"]
    assert profile.summary["messages_profiled"] == len(profiled["raw_records"])
    assert len(profile.per_record) == len(profiled["raw_records"])


def test_dimension_conformance_is_per_dimension_not_blended(profiled):
    incidence = profiled["profile"].dimension_incidence
    assert set(incidence["by_dimension"]) == {
        "completeness",
        "uniqueness",
        "validity",
        "consistency",
        "accuracy",
        "timeliness",
    }
    assert "never averaged" in incidence["formula"]
    for entry in incidence["by_dimension"].values():
        assert 0.0 <= entry["conformance_rate"] <= 1.0
        assert entry["conformance_rate"] == pytest.approx(1 - entry["incidence_rate"], abs=1e-9)


def test_uniqueness_dimension_reflects_the_planted_duplicates(profiled):
    """Regression test for a real bug.

    Uniqueness is only decidable after canonicalisation, so the first version of
    this profiler reported 100% uniqueness conformance on a batch containing
    dozens of duplicates.
    """
    uniqueness = profiled["profile"].dimension_incidence["by_dimension"]["uniqueness"]
    assert uniqueness["records_affected"] > 0
    assert uniqueness["conformance_rate"] < 1.0


def test_exact_duplicates_and_conflicts_are_separated(profiled):
    uniqueness = profiled["profile"].uniqueness
    assert uniqueness["exact_duplicate_groups"] > 0
    assert uniqueness["conflicting_logical_identities"] > 0
    assert "silently discard" in uniqueness["note"]


def test_format_families_are_enumerated_with_counts(profiled):
    timestamp_field = profiled["profile"].fields["timestamp"]
    families = timestamp_field["format_families"]
    assert families["iso8601_with_offset"] > 0
    assert len(families) > 1, "a dirty batch should show more than one timestamp format"
    assert sum(families.values()) == timestamp_field["present"]


def test_amount_distribution_shows_the_lognormal_signature(profiled):
    distribution = profiled["profile"].fields["amount"]["distribution"]
    assert distribution["mean"] > distribution["median"], "heavy right tail expected"
    assert distribution["p99"] > distribution["p75"]


def test_markdown_rendering_includes_every_observed_class(profiled):
    text = render_markdown(profiled["profile"])
    for code in profiled["profile"].defect_counts:
        assert f"`{code}`" in text


def test_manifest_is_never_ingested_as_a_payment(profiled):
    names = {record.name for record in profiled["raw_records"]}
    assert "_manifest.json" not in names
