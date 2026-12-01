"""The dashboard must be genuinely self-contained, and lineage must stay true.

A dashboard that silently depends on a CDN stops working offline and stops
working when the CDN changes. A lineage document that nothing checks drifts from
the code. Both are asserted here rather than trusted.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from paytrace.clock import BATCH_ANCHOR
from paytrace.dashboard import PAGES, render_dashboard
from paytrace.defects import DEFECTS, DIMENSIONS, markdown_table, summary
from paytrace.evaluation import evaluate
from paytrace.generators import GeneratorConfig, generate_batch
from paytrace.lineage import (
    COLUMN_LINEAGE,
    DATASET_EDGES,
    build_run_event,
    downstream_of,
    mermaid_flow,
    run_id_for,
)
from paytrace.models import ScreeningCandidate
from paytrace.pipeline import build_report, run_stages
from paytrace.screening import load_sanctions_csv
from paytrace.warehouse import SqliteWarehouse


@pytest.fixture(scope="module")
def rendered(tmp_path_factory):
    root = tmp_path_factory.mktemp("dash")
    batch_dir = root / "batch"
    manifest = generate_batch(batch_dir, GeneratorConfig(count=400, seed=2027))
    stages = run_stages(batch_dir)
    entries = load_sanctions_csv("data/reference/uk_sanctions_snapshot.synthetic.csv")
    report = build_report(stages["records"], entries)
    star = report.pop("_star")
    candidates = [ScreeningCandidate.model_validate(item) for item in report["screening"]]

    warehouse = SqliteWarehouse(root / "wh.sqlite")
    warehouse.apply_schema()
    warehouse.persist_batch(
        stages["records"], candidates, star, received_at=BATCH_ANCHOR.isoformat()
    )
    snapshot = warehouse.gold_snapshot()
    snapshot["_dim_currency"] = warehouse.query("SELECT currency, minor_units FROM dim_currency")

    evaluation = evaluate(manifest, stages["records"], stages["profile"].per_record, candidates)
    meta = {
        "generator_seed": 2027,
        "generator_version": manifest["generator_version"],
        "manifest_sha256": manifest["manifest_sha256"],
        "batch_fingerprint": stages["batch_fingerprint"],
        "batch_anchor": BATCH_ANCHOR.isoformat(),
        "idempotent": True,
        "python": "3.13",
        "platform": "test",
        "rendered_at": "2026-11-09 00:00 UTC",
    }
    html = render_dashboard(
        snapshot, report, stages["profile"].as_dict(), evaluation.as_dict(), meta
    )
    yield html, snapshot, report, warehouse
    warehouse.close()


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------


def test_dashboard_has_no_external_resources(rendered):
    html, *_ = rendered
    references = re.findall(r'(?:src|href)\s*=\s*"([^"]+)"', html)
    external = [ref for ref in references if not ref.startswith("#")]
    assert external == [], f"dashboard must work offline, found {external}"
    assert "cdn" not in html.lower().replace("cdn-", "")


def test_dashboard_renders_every_page(rendered):
    html, *_ = rendered
    for key, title in PAGES:
        assert f'id="{key}"' in html
        assert title in html


def test_dashboard_is_a_complete_document(rendered):
    html, *_ = rendered
    assert html.startswith("<!doctype html>")
    assert "<title>PayTrace Global</title>" in html
    assert 'name="viewport"' in html
    assert html.rstrip().endswith("</html>")


def test_dashboard_supports_both_colour_schemes(rendered):
    html, *_ = rendered
    assert "prefers-color-scheme:dark" in html.replace(" ", "")
    assert '[data-theme="dark"]' in html
    assert "--bg:" in html


def test_dashboard_states_the_synthetic_scope(rendered):
    html, *_ = rendered
    assert "synthetic" in html.lower()
    assert "not a valuation" in html or "pinned illustrative" in html


def test_dashboard_never_claims_received_is_settlement(rendered):
    html, *_ = rendered
    assert "not settlement completion" in html


def test_dashboard_includes_the_measured_scorecard(rendered):
    html, *_ = rendered
    assert "Quality scorecard" in html
    assert "blind score" in html or "blind evaluation" in html


def test_dashboard_escapes_untrusted_text(rendered):
    """Party names come from the data, so they must be escaped."""
    html, *_ = rendered
    assert "<script>alert" not in html
    # The only script element is the inline tab controller.
    assert html.count("<script") == 1


def test_dashboard_size_is_reasonable(rendered):
    html, *_ = rendered
    assert len(html.encode("utf-8")) < 2_000_000, "a single page should not be megabytes"


# ---------------------------------------------------------------------------
# Lineage
# ---------------------------------------------------------------------------


def test_run_id_is_deterministic():
    assert run_id_for("abc", 1) == run_id_for("abc", 1)
    assert run_id_for("abc", 1) != run_id_for("abc", 2)
    assert re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", run_id_for("abc", 1))


def test_column_lineage_covers_the_monetary_columns():
    for column in (
        "silver_payment.amount_minor_units",
        "fact_payment_event.amount_reporting_gbp",
        "gold_payment_reconciliation.total_amount_minor_units",
    ):
        assert column in COLUMN_LINEAGE
        assert COLUMN_LINEAGE[column]["inputs"]
        assert COLUMN_LINEAGE[column]["note"]


def test_column_lineage_references_real_tables(rendered):
    _, _, _, warehouse = rendered
    known = set(warehouse.table_counts()) | set(warehouse.view_names())
    for column in COLUMN_LINEAGE:
        table = column.split(".")[0]
        assert table in known, f"lineage names {table}, which is not in the warehouse"


def test_dataset_edges_reach_the_gold_layer():
    downstream = downstream_of("source.upi_json")
    assert "gold_payment_reconciliation" in downstream
    assert "gold_payment_activity" in downstream
    assert "silver_payment" in downstream


def test_impact_analysis_from_the_fx_table_is_bounded():
    """Changing the FX table must not be reported as affecting everything."""
    downstream = downstream_of("reference.fx_rates_pinned")
    assert "fact_payment_event" in downstream
    assert "bronze_raw_payment_message" not in downstream


def test_run_event_has_the_openlineage_shape(rendered):
    _, snapshot, report, warehouse = rendered
    event = build_run_event(
        run_id=run_id_for("abc", 1),
        started_at="2026-11-09T00:00:00+00:00",
        completed_at="2026-11-09T00:00:05+00:00",
        inventory={"files_discovered": 1},
        batch_fingerprint="abc",
        report=report,
        warehouse_counts=warehouse.table_counts(),
        manifest=None,
        duration_seconds=5.0,
    )
    for key in ("eventType", "eventTime", "producer", "run", "job", "inputs", "outputs"):
        assert key in event
    assert event["eventType"] == "COMPLETE"
    assert event["job"]["facets"]["jobType"]["processingType"] == "BATCH"
    assert all("namespace" in item and "name" in item for item in event["outputs"])


def test_mermaid_flow_is_syntactically_plausible():
    text = mermaid_flow()
    assert text.startswith("flowchart LR")
    assert "-->" in text
    assert text.count("-->") == len(DATASET_EDGES)


# ---------------------------------------------------------------------------
# Defect registry
# ---------------------------------------------------------------------------


def test_registry_is_internally_consistent():
    for code, defect in DEFECTS.items():
        assert defect.code == code
        assert defect.dimension in DIMENSIONS
        assert defect.description
        if defect.repairable:
            assert defect.repair_rule, f"{code} is repairable but names no rule"
        else:
            assert defect.rationale or defect.detector == "statistical", (
                f"{code} is not repairable and should say why"
            )


def test_registry_summary_adds_up():
    stats = summary()
    assert stats["total_classes"] == len(DEFECTS)
    assert sum(stats["by_dimension"].values()) == len(DEFECTS)
    assert stats["deterministic"] + stats["statistical"] == len(DEFECTS)


def test_registry_renders_a_documentation_table():
    table = markdown_table()
    assert table.startswith("| Code |")
    for code in DEFECTS:
        assert f"`{code}`" in table
