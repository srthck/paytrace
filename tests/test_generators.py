"""Tests for the measurement instrument itself.

If the generator is not deterministic, or if its manifest claims defects that
are not there, every score in the project is worthless. These tests guard that
foundation.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from paytrace.cleaning import assess_upi_payload
from paytrace.defects import DEFECTS
from paytrace.generators import (
    EXCLUSIVE_GROUPS,
    ISO_FAULTS,
    UPI_FAULTS,
    GeneratorConfig,
    generate_batch,
    load_manifest,
)
from paytrace.ingestion import discover


def test_same_seed_produces_byte_identical_output(tmp_path):
    first = generate_batch(tmp_path / "a", GeneratorConfig(count=200, seed=424242))
    second = generate_batch(tmp_path / "b", GeneratorConfig(count=200, seed=424242))
    assert first["manifest_sha256"] == second["manifest_sha256"]

    names_a = sorted(path.name for path in discover(tmp_path / "a"))
    names_b = sorted(path.name for path in discover(tmp_path / "b"))
    assert names_a == names_b
    for name in names_a:
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes()


def test_different_seeds_produce_different_batches(tmp_path):
    first = generate_batch(tmp_path / "a", GeneratorConfig(count=200, seed=1))
    second = generate_batch(tmp_path / "b", GeneratorConfig(count=200, seed=2))
    assert first["manifest_sha256"] != second["manifest_sha256"]


def test_clean_mode_injects_nothing(tmp_path):
    manifest = generate_batch(tmp_path / "clean", GeneratorConfig(count=150, seed=9, clean=True))
    assert manifest["totals"]["files_with_injected_defects"] == 0
    assert manifest["totals"]["redeliveries"] == 0
    assert manifest["expected_dispositions"] == {"accepted": 150}


def test_every_injected_code_is_in_the_registry(tmp_path):
    manifest = generate_batch(tmp_path / "batch", GeneratorConfig(count=900, seed=77))
    for code in manifest["injected_defect_counts"]:
        assert code in DEFECTS, f"{code} is injected but not registered in the taxonomy"


def test_manifest_hash_covers_the_record_labels(tmp_path):
    import hashlib

    manifest = generate_batch(tmp_path / "batch", GeneratorConfig(count=120, seed=5))
    recomputed = hashlib.sha256(
        json.dumps(manifest["records"], sort_keys=True).encode("utf-8")
    ).hexdigest()
    assert recomputed == manifest["manifest_sha256"]


def test_manifest_is_loadable_from_disk(tmp_path):
    generate_batch(tmp_path / "batch", GeneratorConfig(count=50, seed=5))
    loaded = load_manifest(tmp_path / "batch")
    assert loaded is not None and loaded["manifest_version"] == 2
    assert load_manifest(tmp_path / "nothing-here") is None


def test_multi_defect_records_never_combine_the_same_field_group(tmp_path):
    """The property that makes per-class scoring sound.

    If two injections could target the same field, one would overwrite the
    other and the manifest would assert a defect that is not present.
    """
    groups = {code: group for code, _, group in UPI_FAULTS}
    groups_iso = {code: group for code, _, group in ISO_FAULTS}
    manifest = generate_batch(tmp_path / "batch", GeneratorConfig(count=1500, seed=606))

    for name, label in manifest["records"].items():
        if label["duplicate_of"]:
            continue
        lookup = groups_iso if label["rail"] == "ISO20022" else groups
        injected = [
            defect["code"]
            for defect in label["defects"]
            if defect["code"] in lookup
        ]
        # Implied codes share a group with their primary, so collapse to the set.
        observed_groups = {lookup[code] for code in injected}
        if len(observed_groups) > 1:
            assert not (observed_groups & EXCLUSIVE_GROUPS), (
                f"{name} combines an exclusive group with another: {observed_groups}"
            )


def test_every_labelled_defect_is_actually_present(tmp_path):
    """Ground truth must never claim a defect the data does not exhibit.

    This is the strongest guarantee in the project: it is what makes a false
    negative in the scorecard a real detector bug rather than a labelling
    artefact.
    """
    manifest = generate_batch(tmp_path / "batch", GeneratorConfig(count=1200, seed=818))
    statistical_or_batch = {
        "AMOUNT_OUTLIER_HIGH",
        "AMOUNT_OUTLIER_LOW",
        "AMOUNT_ROUND_SUSPICIOUS",
        "DUPLICATE_EXACT",
        "DUPLICATE_CONFLICT",
    }
    missing: list[tuple[str, str]] = []
    for name, label in manifest["records"].items():
        if not name.endswith(".json"):
            continue
        detected = assess_upi_payload((tmp_path / "batch" / name).read_bytes()).detected
        for code in label["defect_codes"]:
            if code in statistical_or_batch:
                continue
            if code not in detected:
                missing.append((name, code))
    assert not missing, f"manifest claims absent defects: {missing[:10]}"


def test_no_defect_is_present_without_being_labelled(tmp_path):
    """And the converse: the detector must not find anything unlabelled."""
    manifest = generate_batch(tmp_path / "batch", GeneratorConfig(count=1200, seed=818))
    statistical = {"AMOUNT_OUTLIER_HIGH", "AMOUNT_OUTLIER_LOW", "AMOUNT_ROUND_SUSPICIOUS"}
    unexpected: list[tuple[str, str]] = []
    for name, label in manifest["records"].items():
        if not name.endswith(".json"):
            continue
        detected = assess_upi_payload((tmp_path / "batch" / name).read_bytes()).detected
        for code in detected - set(label["defect_codes"]) - statistical:
            unexpected.append((name, code))
    assert not unexpected, f"unlabelled defects present in data: {unexpected[:10]}"


def test_redeliveries_sort_after_their_originals(tmp_path):
    """Lexicographic read order stands in for arrival order.

    A redelivery that sorted before its original would be accepted first and
    the original would be classified as the duplicate, inverting the result.
    """
    manifest = generate_batch(tmp_path / "batch", GeneratorConfig(count=600, seed=31))
    names = sorted(path.name for path in discover(tmp_path / "batch"))
    position = {name: index for index, name in enumerate(names)}
    checked = 0
    for name, label in manifest["records"].items():
        origin = label["duplicate_of"]
        if not origin:
            continue
        checked += 1
        assert position[name] > position[origin], f"{name} sorts before its origin {origin}"
    assert checked > 0, "no redeliveries were generated, so nothing was verified"


def test_redeliveries_are_drawn_only_from_defect_free_records(tmp_path):
    manifest = generate_batch(tmp_path / "batch", GeneratorConfig(count=600, seed=31))
    for label in manifest["records"].values():
        origin = label["duplicate_of"]
        if not origin:
            continue
        origin_codes = set(manifest["records"][origin]["defect_codes"])
        assert not origin_codes, f"{origin} carries defects and should not have been replayed"


def test_exact_duplicate_bytes_are_identical_and_conflicts_are_not(tmp_path):
    manifest = generate_batch(tmp_path / "batch", GeneratorConfig(count=600, seed=31))
    for name, label in manifest["records"].items():
        origin = label["duplicate_of"]
        if not origin:
            continue
        copy_bytes = (tmp_path / "batch" / name).read_bytes()
        origin_bytes = (tmp_path / "batch" / origin).read_bytes()
        if label["duplicate_kind"] == "exact":
            assert copy_bytes == origin_bytes
        else:
            assert copy_bytes != origin_bytes


def test_screening_plants_are_labelled_with_their_variant(tmp_path):
    manifest = generate_batch(
        tmp_path / "batch", GeneratorConfig(count=1200, seed=991, screening_hit_rate=0.08)
    )
    variants = {
        (label["screening_truth"] or {}).get("variant")
        for label in manifest["records"].values()
        if (label["screening_truth"] or {}).get("expected_match")
    }
    assert variants, "no screening plants generated"
    assert variants <= {"exact", "alias", "typo", "homoglyph"}
    assert manifest["expected_screening_matches"] > 0


def test_config_is_recorded_in_the_manifest(tmp_path):
    manifest = generate_batch(tmp_path / "batch", GeneratorConfig(count=100, seed=4321, fault_rate=0.3))
    assert manifest["config"]["seed"] == 4321
    assert manifest["config"]["fault_rate"] == 0.3
    assert manifest["generator_version"]
