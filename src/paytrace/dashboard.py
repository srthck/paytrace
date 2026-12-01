"""Stage 6: the BI dashboard.

A dashboard that needs Power BI Desktop installed, a licence, and a running
PostgreSQL server is not evidence that a dashboard exists. This module renders
the whole thing to a single self-contained HTML file: every chart is inline SVG
generated from the gold views, there is no CDN dependency, no build step and no
JavaScript framework, so it opens from the filesystem on any machine and still
works in five years.

The Power BI path is kept and documented (`docs/08_BI_DASHBOARD.md`) because
DirectQuery against the gold views is the right production answer. This renderer
is the reproducible one.

Three presentation rules are enforced in code rather than left to the author:

* **Currencies are never summed together.** Every monetary figure is shown per
  currency. The single cross-currency measure is labelled as a pinned
  illustrative conversion wherever it appears.
* **RECEIVED is not settlement.** The completion rate counts only ``SUCCESS``,
  and the ISO 20022 instruction count is shown separately.
* **Charts carry their own denominators.** A percentage without its base is how
  dashboards mislead, so each panel states what it is a share of.
"""

from __future__ import annotations

import html
import json
import math
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping, Sequence

# Brand-neutral, colour-blind-safe sequence that holds up in both themes.
PALETTE = ("#3b6fd4", "#2fa37c", "#d98324", "#9a5bb5", "#c2415e", "#1f8a9e", "#8a8f98")
STATUS_COLOURS = {
    "SUCCESS": "#2fa37c",
    "RECEIVED": "#3b6fd4",
    "PENDING": "#d98324",
    "FAILED": "#c2415e",
    "REVERSED": "#9a5bb5",
}
DISPOSITION_COLOURS = {
    "accepted": "#2fa37c",
    "quarantined": "#c2415e",
    "duplicate-delivery": "#d98324",
    "conflicting-delivery": "#9a5bb5",
}
DIMENSION_COLOURS = {
    "completeness": "#3b6fd4",
    "uniqueness": "#2fa37c",
    "validity": "#c2415e",
    "consistency": "#d98324",
    "accuracy": "#9a5bb5",
    "timeliness": "#1f8a9e",
}


def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _money(minor: Any, minor_units: int) -> str:
    if minor in (None, ""):
        return "--"
    scale = Decimal(10) ** minor_units
    return f"{Decimal(int(minor)) / scale:,.2f}"


def _pct(value: Any, places: int = 2) -> str:
    if value is None:
        return "--"
    return f"{float(value) * 100:.{places}f}%"


def _num(value: Any) -> str:
    if value is None:
        return "--"
    if isinstance(value, float):
        return f"{value:,.4f}".rstrip("0").rstrip(".")
    return f"{value:,}"


# ---------------------------------------------------------------------------
# SVG primitives
# ---------------------------------------------------------------------------


def _bar_chart(
    labels: Sequence[str],
    values: Sequence[float],
    *,
    colours: Sequence[str] | None = None,
    height: int = 230,
    value_formatter=_num,
    rotate_labels: bool = False,
) -> str:
    if not labels:
        return '<p class="empty">No rows.</p>'
    width = max(320, 54 * len(labels))
    pad_left, pad_right, pad_top = 8, 8, 24
    pad_bottom = 56 if rotate_labels else 34
    plot_height = height - pad_top - pad_bottom
    plot_width = width - pad_left - pad_right
    peak = max(values) or 1
    slot = plot_width / len(labels)
    bar_width = min(38.0, slot * 0.62)
    parts = [
        f'<svg viewBox="0 0 {width} {height}" role="img" preserveAspectRatio="xMinYMid meet" class="chart">'
    ]
    for index in range(5):
        y = pad_top + plot_height * index / 4
        parts.append(
            f'<line x1="{pad_left}" y1="{y:.1f}" x2="{width - pad_right}" y2="{y:.1f}" class="grid"/>'
        )
    for index, (label, value) in enumerate(zip(labels, values)):
        bar_height = (value / peak) * plot_height
        x = pad_left + slot * index + (slot - bar_width) / 2
        y = pad_top + plot_height - bar_height
        colour = (colours[index] if colours else PALETTE[index % len(PALETTE)])
        parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_width:.1f}" height="{max(bar_height, 0.8):.1f}" '
            f'rx="3" fill="{colour}"><title>{_esc(label)}: {_esc(value_formatter(value))}</title></rect>'
        )
        parts.append(
            f'<text x="{x + bar_width / 2:.1f}" y="{y - 5:.1f}" class="bar-value">'
            f"{_esc(value_formatter(value))}</text>"
        )
        label_y = pad_top + plot_height + 16
        if rotate_labels:
            parts.append(
                f'<text x="{x + bar_width / 2:.1f}" y="{label_y}" class="axis" '
                f'transform="rotate(-38 {x + bar_width / 2:.1f} {label_y})" text-anchor="end">'
                f"{_esc(label)}</text>"
            )
        else:
            parts.append(
                f'<text x="{x + bar_width / 2:.1f}" y="{label_y}" class="axis" text-anchor="middle">'
                f"{_esc(label)}</text>"
            )
    parts.append("</svg>")
    return "".join(parts)


def _line_chart(
    labels: Sequence[str],
    series: Sequence[tuple[str, Sequence[float]]],
    *,
    height: int = 250,
    value_formatter=_num,
) -> str:
    if not labels or not series:
        return '<p class="empty">No rows.</p>'
    width = max(420, 30 * len(labels) + 80)
    pad_left, pad_right, pad_top, pad_bottom = 52, 12, 20, 46
    plot_height = height - pad_top - pad_bottom
    plot_width = width - pad_left - pad_right
    peak = max((max(values) if values else 0) for _, values in series) or 1
    step = plot_width / max(len(labels) - 1, 1)
    parts = [
        f'<svg viewBox="0 0 {width} {height}" role="img" preserveAspectRatio="xMinYMid meet" class="chart">'
    ]
    for index in range(5):
        y = pad_top + plot_height * index / 4
        value = peak * (4 - index) / 4
        parts.append(
            f'<line x1="{pad_left}" y1="{y:.1f}" x2="{width - pad_right}" y2="{y:.1f}" class="grid"/>'
        )
        parts.append(
            f'<text x="{pad_left - 7}" y="{y + 3.5:.1f}" class="axis" text-anchor="end">'
            f"{_esc(value_formatter(value))}</text>"
        )
    for series_index, (name, values) in enumerate(series):
        colour = PALETTE[series_index % len(PALETTE)]
        points = []
        for index, value in enumerate(values):
            x = pad_left + step * index
            y = pad_top + plot_height - (value / peak) * plot_height
            points.append(f"{x:.1f},{y:.1f}")
        parts.append(
            f'<polyline fill="none" stroke="{colour}" stroke-width="2.1" '
            f'stroke-linejoin="round" points="{" ".join(points)}"/>'
        )
        for index, value in enumerate(values):
            x = pad_left + step * index
            y = pad_top + plot_height - (value / peak) * plot_height
            parts.append(
                f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2.8" fill="{colour}">'
                f"<title>{_esc(name)} {_esc(labels[index])}: {_esc(value_formatter(value))}</title></circle>"
            )
    tick_every = max(1, len(labels) // 9)
    for index, label in enumerate(labels):
        if index % tick_every:
            continue
        x = pad_left + step * index
        parts.append(
            f'<text x="{x:.1f}" y="{pad_top + plot_height + 18}" class="axis" '
            f'transform="rotate(-32 {x:.1f} {pad_top + plot_height + 18})" text-anchor="end">'
            f"{_esc(label)}</text>"
        )
    parts.append("</svg>")
    legend = "".join(
        f'<span class="key"><i style="background:{PALETTE[index % len(PALETTE)]}"></i>{_esc(name)}</span>'
        for index, (name, _) in enumerate(series)
    )
    return f'{"".join(parts)}<div class="legend">{legend}</div>'


def _donut(slices: Sequence[tuple[str, float]], *, colours: Mapping[str, str] | None = None) -> str:
    total = sum(value for _, value in slices)
    if total <= 0:
        return '<p class="empty">No rows.</p>'
    size, radius, stroke = 190, 66, 26
    centre = size / 2
    circumference = 2 * math.pi * radius
    parts = [f'<svg viewBox="0 0 {size} {size}" role="img" class="donut">']
    offset = 0.0
    for index, (label, value) in enumerate(slices):
        fraction = value / total
        colour = (colours or {}).get(label, PALETTE[index % len(PALETTE)])
        parts.append(
            f'<circle cx="{centre}" cy="{centre}" r="{radius}" fill="none" stroke="{colour}" '
            f'stroke-width="{stroke}" stroke-dasharray="{fraction * circumference:.2f} {circumference:.2f}" '
            f'stroke-dashoffset="{-offset * circumference:.2f}" transform="rotate(-90 {centre} {centre})">'
            f"<title>{_esc(label)}: {_esc(_num(value))} ({fraction * 100:.2f}%)</title></circle>"
        )
        offset += fraction
    parts.append(
        f'<text x="{centre}" y="{centre - 2}" class="donut-total" text-anchor="middle">{_esc(_num(total))}</text>'
        f'<text x="{centre}" y="{centre + 15}" class="donut-label" text-anchor="middle">total</text></svg>'
    )
    legend = "".join(
        f'<span class="key"><i style="background:{(colours or {}).get(label, PALETTE[index % len(PALETTE)])}"></i>'
        f"{_esc(label)} <b>{_esc(_num(value))}</b></span>"
        for index, (label, value) in enumerate(slices)
    )
    return f'<div class="donut-wrap">{"".join(parts)}<div class="legend vertical">{legend}</div></div>'


def _hbar(rows: Sequence[tuple[str, float]], *, value_formatter=_num, colour: str = PALETTE[0]) -> str:
    if not rows:
        return '<p class="empty">No rows.</p>'
    peak = max(value for _, value in rows) or 1
    parts = ['<div class="hbars">']
    for label, value in rows:
        parts.append(
            f'<div class="hbar"><span class="hbar-label" title="{_esc(label)}">{_esc(label)}</span>'
            f'<span class="hbar-track"><i style="width:{max(value / peak * 100, 0.7):.2f}%;background:{colour}"></i></span>'
            f'<span class="hbar-value">{_esc(value_formatter(value))}</span></div>'
        )
    parts.append("</div>")
    return "".join(parts)


def _table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    numeric_from: int | None = None,
    caption: str | None = None,
    max_rows: int | None = None,
) -> str:
    if not rows:
        return '<p class="empty">No rows.</p>'
    shown = rows if max_rows is None else rows[:max_rows]
    head = "".join(
        f'<th{" class=\"num\"" if numeric_from is not None and index >= numeric_from else ""}>{_esc(header)}</th>'
        for index, header in enumerate(headers)
    )
    body = []
    for row in shown:
        cells = "".join(
            f'<td{" class=\"num\"" if numeric_from is not None and index >= numeric_from else ""}>{cell}</td>'
            for index, cell in enumerate(row)
        )
        body.append(f"<tr>{cells}</tr>")
    note = ""
    if max_rows is not None and len(rows) > max_rows:
        note = f'<p class="note">Showing {max_rows} of {len(rows):,} rows.</p>'
    cap = f"<caption>{_esc(caption)}</caption>" if caption else ""
    return (
        f'<div class="table-wrap"><table>{cap}<thead><tr>{head}</tr></thead>'
        f"<tbody>{''.join(body)}</tbody></table></div>{note}"
    )


def _kpi(label: str, value: str, *, detail: str = "", tone: str = "") -> str:
    tone_class = f" {tone}" if tone else ""
    detail_html = f'<span class="kpi-detail">{_esc(detail)}</span>' if detail else ""
    return (
        f'<div class="kpi{tone_class}"><span class="kpi-label">{_esc(label)}</span>'
        f'<strong class="kpi-value">{_esc(value)}</strong>{detail_html}</div>'
    )


def _panel(title: str, body: str, *, subtitle: str = "", wide: bool = False) -> str:
    sub = f'<p class="panel-sub">{_esc(subtitle)}</p>' if subtitle else ""
    return (
        f'<section class="panel{" wide" if wide else ""}"><h3>{_esc(title)}</h3>{sub}'
        f'<div class="panel-body">{body}</div></section>'
    )


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------


def _minor_units_lookup(snapshot: Mapping[str, Any]) -> dict[str, int]:
    return {
        row["currency"]: int(row["minor_units"])
        for row in snapshot.get("_dim_currency", [])
    } or {"INR": 2, "GBP": 2}


def _page_overview(snapshot: Mapping[str, Any], report: Mapping[str, Any], meta: Mapping[str, Any]) -> str:
    units = _minor_units_lookup(snapshot)
    received = report["received"]
    accepted = report["accepted"]
    recon = snapshot["reconciliation"]
    status_rows = snapshot["status_summary"]

    completed = sum(row["event_count"] for row in status_rows if row["status"] == "SUCCESS")
    instructions = sum(row["event_count"] for row in status_rows if row["status"] == "RECEIVED")
    total_events = sum(row["event_count"] for row in status_rows) or 1

    kpis = "".join(
        [
            _kpi("Messages ingested", _num(received), detail=f"batch {meta.get('batch_fingerprint', '')[:12]}"),
            _kpi("Accepted payments", _num(accepted), detail=_pct(accepted / received) + " of ingested", tone="good"),
            _kpi(
                "Completed (SUCCESS only)",
                _num(completed),
                detail=_pct(completed / total_events) + " of events",
                tone="good",
            ),
            _kpi(
                "ISO instructions (RECEIVED)",
                _num(instructions),
                detail="not settlement completion",
                tone="warn",
            ),
            _kpi("Quarantined", _num(report["quarantined"]), detail=_pct(report["quarantined"] / received), tone="bad"),
            _kpi("Repairs applied", _num(report["repairs_applied"]), detail=f"{_num(report['records_repaired'])} records"),
        ]
    )

    daily = snapshot["daily_volume"]
    dates = sorted({row["payment_date"] for row in daily})
    series: list[tuple[str, list[float]]] = []
    for rail in sorted({row["rail"] for row in daily}):
        by_date = {row["payment_date"]: row["payment_count"] for row in daily if row["rail"] == rail}
        series.append((rail, [float(by_date.get(date, 0)) for date in dates]))

    # `SqliteWarehouse.reconciliation()` has already divided the integer minor
    # units back down to an exact Decimal string, so this row is formatted, not
    # re-scaled.
    value_rows = [
        [
            _esc(row["rail"]),
            _esc(row["currency"]),
            _num(row["payment_count"]),
            f'{Decimal(row["total_amount"]):,.2f}',
            _num(row["success_count"]),
            _pct(row["success_count"] / row["payment_count"]) if row["payment_count"] else "--",
        ]
        for row in recon
    ]

    return f"""
<div class="kpi-grid">{kpis}</div>
<div class="grid">
  {_panel("Daily payment volume by rail", _line_chart(dates, series), subtitle="Distinct business payments per calendar day, UTC.", wide=True)}
  {_panel("Event status mix", _donut([(row["status"], float(sum(r["event_count"] for r in status_rows if r["status"] == row["status"]))) for row in {r["status"]: r for r in status_rows}.values()], colours=STATUS_COLOURS), subtitle="Share of all lifecycle events.")}
  {_panel("Message disposition", _donut([(row["disposition"], float(row["message_count"])) for row in snapshot["data_quality_summary"]], colours=DISPOSITION_COLOURS), subtitle="Every ingested message, exactly once.")}
  {_panel("Reconciliation by rail and currency", _table(["Rail", "Currency", "Payments", "Total amount", "SUCCESS", "Success rate"], value_rows, numeric_from=2), subtitle="Amounts are never summed across currencies.", wide=True)}
</div>
"""


def _page_quality(snapshot: Mapping[str, Any], report: Mapping[str, Any], profile: Mapping[str, Any]) -> str:
    defects = snapshot["defect_profile"]
    by_dimension: dict[str, int] = {}
    for row in defects:
        by_dimension[row["dimension"]] = by_dimension.get(row["dimension"], 0) + row["records_affected"]
    dimension_labels = list(by_dimension)
    dimension_values = [float(by_dimension[key]) for key in dimension_labels]

    incidence = (profile.get("dimension_incidence") or {}).get("by_dimension", {})
    incidence_rows = [
        [
            _esc(dimension),
            _num(entry["records_affected"]),
            _pct(entry["incidence_rate"]),
            _pct(entry["conformance_rate"]),
        ]
        for dimension, entry in incidence.items()
    ]

    defect_rows = [
        [f'<code>{_esc(row["defect_code"])}</code>', _esc(row["dimension"]), _esc(row["detector"]), _num(row["records_affected"])]
        for row in defects
    ]
    repair_rows = [
        [f'<code>{_esc(row["rule_id"])}</code>', f'<code>{_esc(row["defect_code"])}</code>', _esc(row["field_name"]), _num(row["repairs_applied"])]
        for row in snapshot["repair_summary"]
    ]
    quarantine_rows = [
        [f'<code>{_esc(row["quarantine_reason"])}</code>', _num(row["message_count"])]
        for row in snapshot["quarantine_reasons"]
    ]
    fully_conforming = (profile.get("dimension_incidence") or {}).get("fully_conforming_rate")

    return f"""
<div class="kpi-grid">
  {_kpi("Defect classes observed", _num(len(defects)))}
  {_kpi("Defect instances", _num(sum(row["records_affected"] for row in defects)))}
  {_kpi("Records fully conforming", _pct(fully_conforming), tone="good")}
  {_kpi("Repair rules fired", _num(len(snapshot["repair_summary"])))}
</div>
<div class="grid">
  {_panel("Defect instances by DAMA dimension", _bar_chart(dimension_labels, dimension_values, colours=[DIMENSION_COLOURS.get(label, PALETTE[0]) for label in dimension_labels]), subtitle="Dimensions are reported separately and never averaged into one score.", wide=True)}
  {_panel("Dimension conformance", _table(["Dimension", "Records affected", "Incidence", "Conformance"], incidence_rows, numeric_from=1), subtitle="conformance = 1 - affected/total, per dimension.")}
  {_panel("Quarantine reasons", _table(["Reason", "Messages"], quarantine_rows, numeric_from=1, max_rows=14), subtitle="Only unrecoverable records reach quarantine; repairable ones were repaired.")}
  {_panel("Detected defects by class", _table(["Code", "Dimension", "Detector", "Records"], defect_rows, numeric_from=3, max_rows=40), subtitle="Measured on the raw batch, before cleaning.", wide=True)}
  {_panel("Repairs applied by rule", _table(["Rule", "Defect", "Field", "Repairs"], repair_rows, numeric_from=3, max_rows=24), subtitle="Every repair is information-preserving and carries before/after provenance.", wide=True)}
</div>
"""


def _page_scorecard(evaluation: Mapping[str, Any]) -> str:
    deterministic = evaluation["detection"]["deterministic"]
    statistical = evaluation["detection"]["statistical"]
    dispositions = evaluation["dispositions"]
    screening = evaluation["screening"]

    det_rows = [
        [
            f'<code>{_esc(row["code"])}</code>',
            _esc(row["dimension"]),
            _num(row["injected"]),
            _num(row["true_positives"]),
            _num(row["false_positives"]),
            _num(row["false_negatives"]),
            _num(row["precision"]),
            _num(row["recall"]),
            _num(row["f1"]),
        ]
        for row in deterministic["per_class"]
    ]
    stat_rows = [
        [
            f'<code>{_esc(row["code"])}</code>',
            _num(row["injected"]),
            _num(row["recalled"]),
            _num(row["recall"]),
            _num(row["additional_records_flagged"]),
        ]
        for row in statistical["per_class"]
    ]
    order = ["accepted", "quarantined", "duplicate-delivery", "conflicting-delivery"]
    matrix = dispositions["confusion_matrix"]
    matrix_rows = []
    for expected in order:
        cells = [f"<b>{_esc(expected)}</b>"]
        for actual in order:
            count = matrix.get(expected, {}).get(actual, 0)
            css = "diag" if expected == actual else ("miss" if count else "zero")
            cells.append(f'<span class="cell {css}">{_num(count)}</span>')
        matrix_rows.append(cells)
    screening_rows = [
        [_esc(variant), _num(entry["expected"]), _num(entry["recalled"]), _num(entry["recall"])]
        for variant, entry in screening["by_variant"].items()
    ]

    return f"""
<div class="callout">
  <h3>This page is the point of the project</h3>
  <p>The generator injected a known defect set and wrote a ground-truth manifest. The profiler,
  cleaner, pipeline and screener never read it. Everything below is a blind score against that
  truth, so these are measurements, not claims.</p>
</div>
<div class="kpi-grid">
  {_kpi("Deterministic detection", "exact" if deterministic["exact_agreement"] else "inexact", detail=f"P {_num(deterministic['micro_precision'])} / R {_num(deterministic['micro_recall'])}", tone="good" if deterministic["exact_agreement"] else "warn")}
  {_kpi("Disposition accuracy", _pct(dispositions["accuracy"]), detail=f"{_num(dispositions['correct'])} of {_num(dispositions['messages_scored'])} messages", tone="good")}
  {_kpi("Screening recall", _pct(screening["recall"]), detail=f"{_num(screening['recalled'])} of {_num(screening['expected_matches_reaching_screening'])} planted", tone="good")}
  {_kpi("Screening false positives", _num(screening["payments_flagged_without_a_planted_match"]), detail=_pct(screening["false_positive_rate"]) + " of screened")}
</div>
<div class="grid">
  {_panel("Defect detection, per class (deterministic)", _table(["Code", "Dimension", "Injected", "TP", "FP", "FN", "Precision", "Recall", "F1"], det_rows, numeric_from=2, max_rows=45), subtitle="Rule-decidable classes. The target is exact agreement; anything below 1.0 is a bug in our rules, not an acceptable error rate.", wide=True)}
  {_panel("Disposition confusion matrix", _table(["Expected \\ Assigned", *order], matrix_rows, numeric_from=1), subtitle="Rows: what the generator expected. Columns: what the pipeline assigned.", wide=True)}
  {_panel("Statistical detection", _table(["Code", "Injected", "Recalled", "Recall", "Also flagged"], stat_rows, numeric_from=1), subtitle=statistical["note"])}
  {_panel("Screening recall by evasion variant", _table(["Variant", "Planted", "Recalled", "Recall"], screening_rows, numeric_from=1), subtitle="The homoglyph row is the one that matters: byte comparison scores zero on it.")}
</div>
"""


def _page_profiling(profile: Mapping[str, Any]) -> str:
    fields = profile.get("fields", {})
    field_rows = []
    for name, entry in fields.items():
        families = entry.get("format_families") or {}
        family_text = ", ".join(f"{key} {value}" for key, value in list(families.items())[:4]) or "--"
        field_rows.append(
            [
                f"<code>{_esc(name)}</code>",
                "yes" if entry["required"] else "no",
                _num(entry["populated"]),
                _num(entry["null"]),
                _num(entry["blank"]),
                _num(entry["absent"]),
                _num(entry["distinct_populated"]),
                _pct(entry["completeness_rate"]),
                _esc(family_text),
            ]
        )

    benford = profile.get("benford", {})
    benford_chart = '<p class="empty">Not assessed.</p>'
    if benford.get("sample_size"):
        digits = [str(d) for d in range(1, 10)]
        observed = [float(benford["observed_proportion"][d]) * 100 for d in digits]
        expected = [float(benford["expected_proportion"][d]) * 100 for d in digits]
        benford_chart = _line_chart(
            digits,
            [("observed %", observed), ("Benford expected %", expected)],
            value_formatter=lambda value: f"{value:.1f}",
        )

    outliers = profile.get("outliers", {})
    outlier_rows = [
        [f'<code>{_esc(row["record"])}</code>', _esc(row["amount"]), _num(row["modified_z"])]
        for row in outliers.get("highest_scoring_examples", [])
    ]
    distribution = (fields.get("amount") or {}).get("distribution", {})
    dist_rows = [
        [key, _num(value)]
        for key, value in distribution.items()
        if key not in {"note"}
    ]
    timeliness = profile.get("timeliness", {})
    time_rows = [[key.replace("_", " "), _esc(value)] for key, value in timeliness.items() if key != "note"]
    uniqueness = profile.get("uniqueness", {})
    unique_rows = [
        [key.replace("_", " "), _num(value) if isinstance(value, int) else _esc(value)]
        for key, value in uniqueness.items()
        if key not in {"note", "conflict_examples"}
    ]

    return f"""
<div class="kpi-grid">
  {_kpi("Messages profiled", _num((profile.get("summary") or {}).get("messages_profiled")))}
  {_kpi("Benford MAD", _num(benford.get("mean_absolute_deviation")), detail=_esc(benford.get("mad_verdict", "")), tone="good" if benford.get("mad_verdict") in {"close conformity", "acceptable conformity"} else "warn")}
  {_kpi("Outliers flagged (high)", _num(outliers.get("flagged_high")), detail="modified z > 3.5 on log10(amount)")}
  {_kpi("Exact duplicate groups", _num(uniqueness.get("exact_duplicate_groups")))}
</div>
<div class="grid">
  {_panel("Field completeness and format spread", _table(["Field", "Required", "Populated", "Null", "Blank", "Absent", "Distinct", "Completeness", "Top format families"], field_rows, numeric_from=2), subtitle="Measured on the raw batch. Format families answer the 'inconsistent formats' question with counts, not adjectives.", wide=True)}
  {_panel("Benford first-digit conformity", benford_chart, subtitle=str(benford.get("interpretation_note", "")), wide=True)}
  {_panel("Amount distribution", _table(["Statistic", "Value"], dist_rows, numeric_from=1), subtitle="The mean/median gap is the log-normal tail that makes a mean-based outlier test unusable.")}
  {_panel("Highest-scoring outliers", _table(["Record", "Amount", "Modified z"], outlier_rows, numeric_from=1), subtitle=str(outliers.get("rationale", ""))[:220])}
  {_panel("Uniqueness", _table(["Measure", "Value"], unique_rows, numeric_from=1), subtitle=str(uniqueness.get("note", ""))[:240])}
  {_panel("Timeliness", _table(["Measure", "Value"], time_rows, numeric_from=1), subtitle=str(timeliness.get("note", ""))[:240])}
</div>
"""


def _page_analytics(snapshot: Mapping[str, Any]) -> str:
    units = _minor_units_lookup(snapshot)
    hourly = snapshot["hourly_profile"]
    hours = [f"{h:02d}" for h in range(24)]
    series = []
    for rail in sorted({row["rail"] for row in hourly}):
        by_hour = {int(row["local_hour"]): row["event_count"] for row in hourly if row["rail"] == rail}
        series.append((rail, [float(by_hour.get(h, 0)) for h in range(24)]))

    bands = snapshot["amount_bands"]
    band_labels = [row["amount_band"] for row in bands]
    band_values = [float(row["event_count"]) for row in bands]

    status_rows = [
        [
            _esc(row["rail"]),
            _esc(row["currency"]),
            _esc(row["status"]),
            _num(row["event_count"]),
            _money(row["total_amount_minor_units"], units.get(row["currency"], 2)),
        ]
        for row in snapshot["status_summary"]
    ]
    counterparty_rows = [
        (str(row["display_name"] or row.get("party_token", ""))[:36], float(row["inbound_events"]))
        for row in snapshot["top_counterparties"]
        if row["inbound_events"]
    ]
    risk_rows = [
        [
            _esc(row["rail"]),
            _esc(row["currency"]),
            _num(row["total_events"]),
            _num(row["round_amount_events"]),
            _num(row["near_threshold_events"]),
            _num(row["high_velocity_events"]),
            _num(row["new_counterparty_events"]),
        ]
        for row in snapshot["risk_signals"]
    ]

    return f"""
<div class="grid">
  {_panel("Events by local hour of day", _line_chart(hours, series), subtitle="Local hour uses the pinned source offset (+05:30), so the retail daily shape is visible rather than smeared across UTC.", wide=True)}
  {_panel("Events by amount band", _bar_chart(band_labels, band_values, rotate_labels=True), subtitle="Bands are assigned on the pinned reporting-currency conversion so they are comparable across rails.", wide=True)}
  {_panel("Status breakdown by rail and currency", _table(["Rail", "Currency", "Status", "Events", "Total amount"], status_rows, numeric_from=3), subtitle="Amounts stay within their own currency.", wide=True)}
  {_panel("Busiest inbound counterparties", _hbar(counterparty_rows, colour=PALETTE[1]), subtitle="Inbound event count per conformed party token.")}
  {_panel("Derived risk signals", _table(["Rail", "Currency", "Events", "Round", "Near threshold", "High velocity", "New pair"], risk_rows, numeric_from=2), subtitle="Signals for triage only. None of these is an allegation, and nothing here blocks a payment.")}
</div>
"""


def _page_screening(snapshot: Mapping[str, Any], report: Mapping[str, Any]) -> str:
    run = report.get("screening_run", {})
    rows = [
        [
            f'<code>{_esc(str(row["source_message_id"])[:28])}</code>',
            _esc(row["rail"]),
            _esc(row["party_role"]),
            _esc(row["screened_name"]),
            _esc(row["matched_name"]),
            f'<code>{_esc(row["matched_entry_id"])}</code>',
            _esc(row["method"]),
            _num(row["score"]),
        ]
        for row in snapshot["screening_review"]
    ]
    method_mix = run.get("method_mix", {})
    return f"""
<div class="callout warn">
  <h3>Candidate generation, not a compliance decision</h3>
  <p>Every row is a suggestion for a human reviewer. Nothing here blocks a payment, and no row is
  a legal finding. The reference list is synthetic and clearly marked as such.</p>
</div>
<div class="kpi-grid">
  {_kpi("Candidates raised", _num(run.get("candidates_raised")))}
  {_kpi("Parties screened", _num(run.get("parties_screened")))}
  {_kpi("Pair reduction from blocking", _pct(run.get("candidate_pair_reduction_ratio")), detail=f"{_num(run.get('pairs_scored_with_blocking'))} of {_num(run.get('pairs_required_without_blocking'))} pairs scored", tone="good")}
  {_kpi("Similarity threshold", _num(run.get("threshold")), detail="set below the F1 optimum, on purpose")}
</div>
<div class="grid">
  {_panel("Match method mix", _donut([(key, float(value)) for key, value in method_mix.items() if value]), subtitle="'confusable' means the match only appeared after folding homoglyphs: that is an evasion signature.")}
  {_panel("Review queue", _table(["Source message", "Rail", "Role", "Screened name", "Matched list name", "Entry", "Method", "Score"], rows, numeric_from=7, max_rows=60), subtitle="Ordered by score. The screened name is the comparison key, not the stored record.", wide=True)}
</div>
"""


def _page_lineage(meta: Mapping[str, Any], snapshot: Mapping[str, Any], report: Mapping[str, Any]) -> str:
    counts = snapshot["table_counts"]
    count_rows = [[f"<code>{_esc(name)}</code>", _num(value)] for name, value in counts.items()]
    view_rows = [[f"<code>{_esc(name)}</code>"] for name in snapshot["views"]]
    star = report.get("star_schema", {})
    transformation_rows = [
        [f'<code>{_esc(row["id"])}</code>', _esc(row["name"]), _esc(row["effect"])]
        for row in star.get("transformations_applied", [])
    ]
    repro_rows = [
        ["Generator version", _esc(meta.get("generator_version"))],
        ["Generator seed", _esc(meta.get("generator_seed"))],
        ["Manifest SHA-256", f'<code>{_esc(str(meta.get("manifest_sha256"))[:32])}...</code>'],
        ["Batch content fingerprint", f'<code>{_esc(str(meta.get("batch_fingerprint"))[:32])}...</code>'],
        ["Batch anchor (pinned clock)", _esc(meta.get("batch_anchor"))],
        ["FX rates as of", _esc(star.get("fx_rate_as_of"))],
        ["FX source class", _esc(star.get("fx_source_class"))],
        ["Replay idempotent", _esc(meta.get("idempotent"))],
        ["Python", _esc(meta.get("python"))],
        ["Platform", _esc(meta.get("platform"))],
        ["Rendered at", _esc(meta.get("rendered_at"))],
    ]
    return f"""
<div class="grid">
  {_panel("Transformations applied", _table(["ID", "Name", "Effect"], transformation_rows), subtitle=str(star.get("fact_grain_rationale", "")), wide=True)}
  {_panel("Warehouse row counts", _table(["Table", "Rows"], count_rows, numeric_from=1), subtitle="Written in one transaction; a second identical write changes nothing.")}
  {_panel("Gold views", _table(["View"], view_rows), subtitle="The only intended read surface for BI.")}
  {_panel("Reproducibility record", _table(["Property", "Value"], repro_rows), subtitle="Same seed, same bytes, same scores, on any machine.", wide=True)}
</div>
"""


# ---------------------------------------------------------------------------
# Shell
# ---------------------------------------------------------------------------

_CSS = """
:root{--bg:#f6f7f9;--panel:#ffffff;--ink:#16191f;--muted:#5c6470;--line:#e2e5ea;
--good:#2fa37c;--warn:#d98324;--bad:#c2415e;--accent:#3b6fd4;--grid:#edeff3;--code:#f0f2f5;}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#111317;--panel:#191c22;
--ink:#e8eaee;--muted:#9aa3b0;--line:#2a2f38;--grid:#23272f;--code:#22262e;}}
:root[data-theme="dark"]{--bg:#111317;--panel:#191c22;--ink:#e8eaee;--muted:#9aa3b0;
--line:#2a2f38;--grid:#23272f;--code:#22262e;}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.55 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;}
header.top{padding:26px 16px 18px;border-bottom:1px solid var(--line);background:var(--panel)}
.shell{max-width:1320px;margin:0 auto;padding:0 16px}
h1{margin:0 0 4px;font-size:1.5rem;letter-spacing:-.01em}
h1 span{color:var(--accent)}
.tagline{margin:0;color:var(--muted);max-width:76ch}
.meta-line{margin:12px 0 0;color:var(--muted);font-size:.82rem}
.meta-line code{background:var(--code);padding:1px 5px;border-radius:4px;font-size:.95em}
nav{display:flex;gap:4px;overflow-x:auto;padding:14px 16px 0;max-width:1320px;margin:0 auto;
scrollbar-width:thin}
nav button{appearance:none;border:1px solid transparent;background:transparent;color:var(--muted);
padding:9px 14px;border-radius:9px 9px 0 0;font:inherit;font-size:.9rem;cursor:pointer;white-space:nowrap}
nav button:hover{color:var(--ink);background:var(--panel)}
nav button[aria-selected="true"]{background:var(--panel);color:var(--ink);font-weight:600;
border-color:var(--line);border-bottom-color:var(--panel);margin-bottom:-1px}
main{max-width:1320px;margin:0 auto;padding:20px 16px 60px}
.page[hidden]{display:none}
.kpi-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(176px,1fr));gap:12px;margin-bottom:18px}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px 16px;
display:flex;flex-direction:column;gap:3px;border-left:3px solid var(--accent)}
.kpi.good{border-left-color:var(--good)}.kpi.warn{border-left-color:var(--warn)}
.kpi.bad{border-left-color:var(--bad)}
.kpi-label{color:var(--muted);font-size:.76rem;text-transform:uppercase;letter-spacing:.05em}
.kpi-value{font-size:1.5rem;font-variant-numeric:tabular-nums;letter-spacing:-.02em}
.kpi-detail{color:var(--muted);font-size:.78rem}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:14px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px;min-width:0}
.panel.wide{grid-column:1/-1}
.panel h3{margin:0 0 3px;font-size:1rem}
.panel-sub{margin:0 0 12px;color:var(--muted);font-size:.82rem}
.panel-body{overflow-x:auto}
.callout{background:var(--panel);border:1px solid var(--line);border-left:3px solid var(--accent);
border-radius:12px;padding:14px 16px;margin-bottom:16px}
.callout.warn{border-left-color:var(--warn)}
.callout h3{margin:0 0 5px;font-size:.98rem}
.callout p{margin:0;color:var(--muted);max-width:92ch;font-size:.9rem}
svg.chart{width:100%;height:auto;max-width:100%;display:block}
svg.donut{width:190px;height:190px;flex:0 0 auto}
.donut-wrap{display:flex;gap:18px;align-items:center;flex-wrap:wrap}
.grid line{stroke:var(--grid);stroke-width:1}
text{fill:var(--muted);font-size:10.5px;font-family:inherit}
text.bar-value{fill:var(--ink);font-size:10px;text-anchor:middle;font-variant-numeric:tabular-nums}
text.donut-total{fill:var(--ink);font-size:19px;font-weight:600}
text.donut-label{fill:var(--muted);font-size:10px}
.legend{display:flex;gap:12px;flex-wrap:wrap;margin-top:10px;font-size:.8rem;color:var(--muted)}
.legend.vertical{flex-direction:column;gap:6px;margin-top:0}
.key{display:inline-flex;align-items:center;gap:6px}
.key i{width:10px;height:10px;border-radius:3px;display:inline-block;flex:0 0 auto}
.key b{color:var(--ink);font-variant-numeric:tabular-nums}
.table-wrap{overflow-x:auto;-webkit-overflow-scrolling:touch}
table{border-collapse:collapse;width:100%;font-size:.85rem}
caption{text-align:left;color:var(--muted);padding-bottom:6px;font-size:.82rem}
th,td{padding:7px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{color:var(--muted);font-weight:600;font-size:.76rem;text-transform:uppercase;letter-spacing:.04em;
position:sticky;top:0;background:var(--panel)}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
tbody tr:hover{background:var(--grid)}
code{background:var(--code);padding:1px 5px;border-radius:4px;font-size:.88em;
font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.cell{display:inline-block;min-width:3ch;text-align:right;font-variant-numeric:tabular-nums}
.cell.diag{color:var(--good);font-weight:700}
.cell.miss{color:var(--bad);font-weight:700}
.cell.zero{color:var(--muted)}
.hbars{display:flex;flex-direction:column;gap:7px}
.hbar{display:grid;grid-template-columns:minmax(90px,1.4fr) 3fr auto;gap:10px;align-items:center;font-size:.83rem}
.hbar-label{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--muted)}
.hbar-track{background:var(--grid);border-radius:4px;height:11px;overflow:hidden}
.hbar-track i{display:block;height:100%;border-radius:4px}
.hbar-value{font-variant-numeric:tabular-nums}
.empty,.note{color:var(--muted);font-size:.83rem;margin:6px 0 0}
footer{max-width:1320px;margin:0 auto;padding:0 16px 48px;color:var(--muted);font-size:.8rem}
footer p{max-width:96ch}
.theme-toggle{position:absolute;top:22px;right:16px;background:var(--panel);color:var(--muted);
border:1px solid var(--line);border-radius:8px;padding:6px 11px;font:inherit;font-size:.8rem;cursor:pointer}
header.top{position:relative}
@media (max-width:640px){
 .shell,nav,main,footer{padding-left:16px;padding-right:16px}
 h1{font-size:1.25rem}.kpi-value{font-size:1.3rem}
 .grid{grid-template-columns:1fr}
 .donut-wrap{justify-content:center}
}
"""

_JS = """
(function(){
 var tabs=[].slice.call(document.querySelectorAll('nav button'));
 var pages=[].slice.call(document.querySelectorAll('.page'));
 function show(id){
  tabs.forEach(function(t){t.setAttribute('aria-selected', String(t.dataset.target===id));});
  pages.forEach(function(p){p.hidden = (p.id!==id);});
  try{localStorage.setItem('paytrace.tab', id);}catch(e){}
 }
 tabs.forEach(function(t){t.addEventListener('click',function(){show(t.dataset.target);});});
 var saved=null;
 try{saved=localStorage.getItem('paytrace.tab');}catch(e){}
 show(saved && document.getElementById(saved) ? saved : pages[0].id);

 var btn=document.querySelector('.theme-toggle');
 function applyTheme(mode){
  if(mode){document.documentElement.setAttribute('data-theme',mode);}
  else{document.documentElement.removeAttribute('data-theme');}
  btn.textContent = mode==='dark' ? 'Light' : (mode==='light' ? 'Dark' : 'Theme');
 }
 var stored=null;
 try{stored=localStorage.getItem('paytrace.theme');}catch(e){}
 if(stored){applyTheme(stored);}
 btn.addEventListener('click',function(){
  var current=document.documentElement.getAttribute('data-theme');
  var next = current==='dark' ? 'light' : 'dark';
  applyTheme(next);
  try{localStorage.setItem('paytrace.theme',next);}catch(e){}
 });
})();
"""


PAGES = (
    ("overview", "Executive overview"),
    ("quality", "Data quality"),
    ("scorecard", "Quality scorecard"),
    ("profiling", "Raw profiling"),
    ("analytics", "Payment analytics"),
    ("screening", "Screening review"),
    ("lineage", "Lineage and storage"),
)


def render_dashboard(
    snapshot: Mapping[str, Any],
    report: Mapping[str, Any],
    profile: Mapping[str, Any],
    evaluation: Mapping[str, Any] | None,
    meta: Mapping[str, Any],
) -> str:
    """Render the whole dashboard to one self-contained HTML document."""
    bodies = {
        "overview": _page_overview(snapshot, report, meta),
        "quality": _page_quality(snapshot, report, profile),
        "scorecard": (
            _page_scorecard(evaluation)
            if evaluation
            else '<p class="empty">No ground-truth manifest for this batch, so no scorecard. '
            "Generate a batch with <code>paytrace generate</code> to produce one.</p>"
        ),
        "profiling": _page_profiling(profile),
        "analytics": _page_analytics(snapshot),
        "screening": _page_screening(snapshot, report),
        "lineage": _page_lineage(meta, snapshot, report),
    }
    nav = "".join(
        f'<button type="button" data-target="{key}" role="tab" aria-selected="false">{_esc(title)}</button>'
        for key, title in PAGES
    )
    pages_html = "".join(
        f'<div class="page" id="{key}" role="tabpanel" hidden>{bodies[key]}</div>'
        for key, _ in PAGES
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PayTrace Global</title>
<meta name="description" content="Measured data-quality and payment analytics for a reproducible synthetic payment pipeline.">
<style>{_CSS}</style>
</head>
<body>
<header class="top">
  <div class="shell">
    <h1>PayTrace <span>Global</span></h1>
    <p class="tagline">A payment data pipeline whose quality claims are measured against injected
    ground truth rather than asserted. All data is synthetic.</p>
    <p class="meta-line">
      batch <code>{_esc(str(meta.get("batch_fingerprint", ""))[:12])}</code> &middot;
      seed <code>{_esc(meta.get("generator_seed"))}</code> &middot;
      {_num(report.get("received"))} messages &middot;
      {_num(len(snapshot.get("views", [])))} gold views &middot;
      rendered {_esc(meta.get("rendered_at"))}
    </p>
  </div>
  <button class="theme-toggle" type="button">Theme</button>
</header>
<nav role="tablist">{nav}</nav>
<main>{pages_html}</main>
<footer>
  <p><strong>Scope.</strong> Every payment, party and sanctions record here is synthetic. The ISO 20022
  profile is a constrained demonstration schema, not a CHAPS or CBPR+ conformance artefact. Screening
  output is candidate generation for human review, never an automated compliance decision. The
  cross-currency measure uses pinned illustrative rates for reproducibility and is not a valuation.</p>
</footer>
<script>{_JS}</script>
</body>
</html>
"""


def write_dashboard(
    output_path: Path,
    snapshot: Mapping[str, Any],
    report: Mapping[str, Any],
    profile: Mapping[str, Any],
    evaluation: Mapping[str, Any] | None,
    meta: Mapping[str, Any],
) -> Path:
    html_text = render_dashboard(snapshot, report, profile, evaluation, meta)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(html_text, encoding="utf-8")
    return output_path
