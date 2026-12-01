"""The headline tests: quality is measured against ground truth, not asserted.

These are the tests that would fail if the project's central claim stopped being
true. They generate a labelled batch, run the real pipeline over it, and assert
that detection, disposition and screening scores hold. They run over several
seeds because a quality claim that only holds on one fixture is not a claim.
"""

from __future__ import annotations

import pytest

from paytrace.evaluation import evaluate, render_markdown
from paytrace.generators import GeneratorConfig, generate_batch
from paytrace.models import ScreeningCandidate
from paytrace.pipeline import build_report, run_stages
from paytrace.screening import load_sanctions_csv

SEEDS = (20261101, 7, 4242)


def _score(tmp_path, seed: int, count: int = 600):
    batch_dir = tmp_path / f"batch-{seed}"
    manifest = generate_batch(batch_dir, GeneratorConfig(count=count, seed=seed))
    stages = run_stages(batch_dir)
    entries = load_sanctions_csv("data/reference/uk_sanctions_snapshot.synthetic.csv")
    report = build_report(stages["records"], entries)
    candidates = [ScreeningCandidate.model_validate(item) for item in report["screening"]]
    evaluation = evaluate(manifest, stages["records"], stages["profile"].per_record, candidates)
    return manifest, stages, report, evaluation


@pytest.mark.parametrize("seed", SEEDS)
def test_deterministic_detection_is_exact(tmp_path, seed):
    """Rule-decidable defects must be detected with no error at all.

    This is stricter than a precision/recall threshold on purpose. These
    detectors are rules, not estimators, so a single false positive or negative
    is a bug in the rules and should break the build.
    """
    _, _, _, evaluation = _score(tmp_path, seed)
    deterministic = evaluation.detection["deterministic"]
    assert deterministic["false_positives"] == 0, deterministic["per_class"]
    assert deterministic["false_negatives"] == 0, deterministic["per_class"]
    assert deterministic["micro_precision"] == 1.0
    assert deterministic["micro_recall"] == 1.0
    assert deterministic["exact_agreement"] is True


@pytest.mark.parametrize("seed", SEEDS)
def test_every_message_reaches_its_expected_disposition(tmp_path, seed):
    _, _, _, evaluation = _score(tmp_path, seed)
    assert evaluation.dispositions["accuracy"] == 1.0, evaluation.dispositions["confusion_matrix"]
    assert evaluation.dispositions["messages_in_manifest_not_in_run"] == []


@pytest.mark.parametrize("seed", SEEDS)
def test_screening_recalls_every_planted_party(tmp_path, seed):
    _, _, _, evaluation = _score(tmp_path, seed)
    screening = evaluation.screening
    if not screening["expected_matches_reaching_screening"]:
        pytest.skip("no planted screening matches survived to the screening stage in this batch")
    assert screening["recall"] == 1.0, screening["by_variant"]


def test_homoglyph_evasion_is_recalled(tmp_path):
    """The case plain byte comparison cannot catch.

    A Cyrillic character substituted into a Latin party name is invisible to a
    reviewer and scores zero on byte equality. It must still be recalled.
    """
    manifest = generate_batch(
        tmp_path / "homoglyph",
        GeneratorConfig(count=1200, seed=991, screening_hit_rate=0.08, fault_rate=0.05),
    )
    stages = run_stages(tmp_path / "homoglyph")
    entries = load_sanctions_csv("data/reference/uk_sanctions_snapshot.synthetic.csv")
    report = build_report(stages["records"], entries)
    candidates = [ScreeningCandidate.model_validate(item) for item in report["screening"]]
    evaluation = evaluate(manifest, stages["records"], stages["profile"].per_record, candidates)

    variants = evaluation.screening["by_variant"]
    assert "homoglyph" in variants, f"no homoglyph variants planted: {variants}"
    assert variants["homoglyph"]["recall"] == 1.0
    assert any(candidate.method == "confusable" for candidate in candidates), (
        "a homoglyph match must be reported with method='confusable' so a reviewer "
        "can see the match only appeared after folding"
    )


def test_disposition_counts_partition_the_batch(tmp_path):
    _, _, report, _ = _score(tmp_path, 20261101)
    total = report["accepted"] + report["quarantined"] + report["duplicates"] + report["conflicts"]
    assert total == report["received"]


def test_repaired_records_are_never_promoted_over_a_real_defect(tmp_path):
    _, stages, _, evaluation = _score(tmp_path, 20261101)
    # Some records are repaired on one field and still quarantined on another.
    # That must stay possible: partial repair is not acceptance.
    for record in stages["records"]:
        if record.disposition == "accepted":
            assert record.reason is None
        if record.disposition == "quarantined":
            assert record.reason, "a quarantined record must carry a reason"
    assert evaluation.repairs["repairs_applied"] >= evaluation.repairs["records_repaired"]


def test_scorecard_renders_as_markdown(tmp_path):
    _, _, _, evaluation = _score(tmp_path, 7, count=300)
    table = render_markdown(evaluation)
    assert table.startswith("| Defect class |")
    assert "micro total" in table


def test_evaluation_separates_deterministic_from_statistical(tmp_path):
    _, _, _, evaluation = _score(tmp_path, 20261101)
    payload = evaluation.as_dict()
    assert "no_blended_score" in payload["method"]
    # Statistical classes must not be given a precision figure.
    for row in payload["detection"]["statistical"]["per_class"]:
        assert "precision" not in row
        assert "recall" in row
