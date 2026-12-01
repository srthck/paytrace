# 8. BI dashboard

> **Mandatory workflow point 8.** Build a dashboard to communicate results and
> insights.

```powershell
paytrace run-all
start output\dashboard\index.html
```

**Seven pages, one file, ~82 KiB, zero dependencies.** Every chart is inline SVG
generated from the gold views. No CDN, no JavaScript framework, no build step,
no server, no licence. It opens from the filesystem on any machine and will
still work in five years.

The Power BI path is documented below and is the right production answer. This
renderer is the reproducible one, and the distinction matters: a dashboard that
requires Power BI Desktop, a licence and a running PostgreSQL server is not
evidence that a dashboard exists.

---

## The pages

| Page | Answers | Reads |
|---|---|---|
| **Executive overview** | How much went through, how much completed, how much failed quality | `gold_payment_reconciliation`, `gold_payment_daily_volume`, `gold_payment_status_summary`, `gold_data_quality_summary` |
| **Data quality** | What was wrong, by dimension and by class, and what the cleaner fixed | `gold_defect_profile`, `gold_repair_summary`, quarantine reasons, dimension conformance |
| **Quality scorecard** | *How good is the quality reporting itself* | `output/quality_scorecard.json` |
| **Raw profiling** | Completeness, format spread, outliers, Benford conformity, timeliness | `output/profile.json` |
| **Payment analytics** | Daily shape, amount distribution, counterparty concentration, risk signals | `gold_hourly_profile`, amount bands, `gold_party_concentration`, `gold_risk_signals` |
| **Screening review** | The review queue and how it was produced | `gold_screening_review` |
| **Lineage and storage** | Where each column came from, what was written, whether replay is idempotent | `lineage.json`, warehouse row counts |

### The quality scorecard page is the one that matters

Every other page reports *what the data says*. This page reports **how much the
other pages can be trusted**, by scoring detection, dispositions and screening
recall against ground truth the pipeline never sees:

- deterministic defect detection, per class, as precision / recall / F1;
- a 4×4 disposition confusion matrix, with the diagonal in green and
  off-diagonal cells in red;
- statistical detection, reported as recall only, with the reason precision is
  omitted stated on the panel;
- screening recall broken out by evasion variant, so the homoglyph row is
  visible separately.

Most dashboards cannot answer "is this dashboard right". This one can, and the
answer is a measurement rather than an assertion.

---

## Three presentation rules enforced in code

These are implemented in `src/paytrace/dashboard.py` rather than left to the
author's discipline, because the whole point of a metrics layer is that nobody
can quietly break a definition.

### 1. Currencies are never summed together

Every monetary figure is shown per currency. 375.9 million GBP and 65.7 million
INR do not add up to anything. The single cross-currency measure
(`amount_reporting_gbp`) is labelled as a **pinned illustrative** conversion
wherever it appears, with its `rate_as_of` date, and the amount-band chart says
on its subtitle that the banding uses that conversion.

### 2. `RECEIVED` is never counted as settlement

The overview shows "Completed (SUCCESS only)" and "ISO instructions (RECEIVED)"
as **two separate KPI cards**, the second annotated *"not settlement
completion"*. Merging them into one "processed" number would overstate settled
volume by the entire ISO 20022 rail — 91 payments on the measured batch.
`test_dashboard_never_claims_received_is_settlement` asserts the annotation is
present.

### 3. Every percentage carries its denominator

A percentage without its base is the standard way a dashboard misleads. Each KPI
card's detail line states what it is a share of ("88.1% of ingested", "of
events", "of screened"), and each panel subtitle states its population.

---

## Design decisions

**Inline SVG rather than a charting library.** Chart.js or Plotly from a CDN
would be faster to write and would break the moment the page is opened offline
or the CDN version changes. `test_dashboard_has_no_external_resources` asserts
there is not a single external `src` or `href`, so offline operation is a tested
property rather than an intention.

**Robust statistics are shown as such.** The outlier panel names its method —
modified z-score on log10(amount), threshold 3.5 — and carries the rationale, so
a reader can see that the 3.5 is Iglewicz and Hoaglin's recommendation rather
than a number someone liked. The Benford panel prints the chi-square statistic
*and* the caveat that at these sample sizes chi-square rejects almost any real
dataset, so MAD is the headline measure.

**Light and dark themes, with a manual override.** Colours are CSS custom
properties redefined under `prefers-color-scheme: dark` and under an explicit
`[data-theme]` attribute, so the page follows the system and the viewer can
still override it. The selected tab and theme persist in `localStorage`, wrapped
in `try`/`catch` because private-browsing windows throw on access.

**The palette is colour-blind-safe and semantically fixed.** Status and
disposition colours are assigned by meaning, not by position, so `FAILED` is the
same red on every chart. `SUCCESS` green and `FAILED` red are distinguishable
under deuteranopia.

**Untrusted text is escaped.** Party names come from the data. Every
interpolation goes through `html.escape`, and
`test_dashboard_escapes_untrusted_text` asserts the document contains exactly
one `<script>` element — the inline tab controller — so an injected name cannot
add a second.

**Mobile width works.** Single-column grid below 640px, 16px gutters, charts
scale with `viewBox`, tables scroll horizontally inside their own container
rather than forcing the page sideways.

---

## The Power BI path

For a production deployment, connect Power BI Desktop to PostgreSQL by
DirectQuery against the gold views. Nothing needs re-implementing: the views are
the semantic layer.

| Import | Purpose |
|---|---|
| `gold.payment_activity` | Fact-level analysis with date, status and risk flags |
| `gold.payment_reconciliation` | Payment-grain totals by rail and currency |
| `gold.data_quality_summary` | Disposition counts |
| `gold.payment_status_summary` | Status breakdown |
| `gold.payment_daily_volume` | Time series |
| `gold.screening_review` | Review queue |

Relate `silver.payment_event.business_payment_id` to
`silver.payment.business_payment_id`. Use `occurred_at` for time series.

### Measures

```DAX
Total Payments           = DISTINCTCOUNT(payment_activity[business_payment_id])
Total Transaction Value  = SUM(payment_activity[amount])
Completed Payments       = CALCULATE([Total Payments], payment_activity[status] = "SUCCESS")
Failed Payments          = CALCULATE([Total Payments], payment_activity[status] = "FAILED")
Reversed Payments        = CALCULATE([Total Payments], payment_activity[status] = "REVERSED")
ISO Instructions         = CALCULATE([Total Payments], payment_activity[status] = "RECEIVED")
Completion Rate          = DIVIDE([Completed Payments], [Total Payments])

Received Messages        = SUM(data_quality_summary[message_count])
Quarantined Messages     = CALCULATE([Received Messages], data_quality_summary[disposition] = "quarantined")
Duplicate Messages       = CALCULATE([Received Messages], data_quality_summary[disposition] = "duplicate-delivery")
Conflict Messages        = CALCULATE([Received Messages], data_quality_summary[disposition] = "conflicting-delivery")
Quarantine Rate          = DIVIDE([Quarantined Messages], [Received Messages])

Screening Review Count   = CALCULATE(COUNTROWS(screening_review), screening_review[disposition] = "review")
```

Four rules carry over, and breaking any of them produces a confidently wrong
report:

1. **Apply a currency slicer before showing any value measure.** Values in
   different currencies must never aggregate into one business total.
2. **Distinct payments come from `silver.payment`**, never from
   `silver.payment_event` — the event grain over-counts.
3. **Completed means `SUCCESS` only.** `RECEIVED` is an instruction.
4. **Count conflicting deliveries separately** from exact duplicates.

### Measures that cannot honestly be built

The schema has no external ledger, so reconciliation **match rate**,
amount-mismatch, currency-mismatch, status-mismatch and outstanding-exception
measures cannot be calculated. Do not substitute payment counts for a match
rate: the result looks like a reconciliation result and means nothing. Add an
approved ledger dataset first — see
[reconciliation methodology](RECONCILIATION_METHODOLOGY.md#what-is-deliberately-absent).

### Status of the `.pbix`

**Not implemented.** Power BI Desktop is not available in this environment, so
no `.pbix` file or screenshots are claimed. The repository provides the verified
views, the KPI definitions, the measures above and SQL verification queries in
`sql/004_dashboard_verification.sql`; building and saving the report is a manual
step. Label every visual as synthetic demonstration data.

The generated HTML dashboard covers the same seven-page design and **does**
exist, runs, and is tested — which is why it is the primary deliverable for this
point and the `.pbix` is not claimed as one.

## Evidence

| Claim | How to check |
|---|---|
| It works offline | `test_dashboard_has_no_external_resources` |
| All seven pages render | `test_dashboard_renders_every_page` |
| It is a complete, valid document | `test_dashboard_is_a_complete_document` |
| Both themes are supported | `test_dashboard_supports_both_colour_schemes` |
| Synthetic scope is stated | `test_dashboard_states_the_synthetic_scope` |
| `RECEIVED` is not called settlement | `test_dashboard_never_claims_received_is_settlement` |
| Untrusted text is escaped | `test_dashboard_escapes_untrusted_text` |

See also: [point 5, data storage](05_DATA_STORAGE.md) ·
[quality benchmark](QUALITY_BENCHMARK.md) ·
[Power BI notes](powerbi.md)
