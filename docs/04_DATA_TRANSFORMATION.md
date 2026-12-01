# 4. Data transformation

> **Mandatory workflow point 4.** Apply appropriate transformations using your
> selected tools.

A validated payment is correct but not analysable. You cannot ask "what did
Tuesday evening look like, in one currency, for counterparties we had never seen
before" of a flat list of validated messages. Ten named transformations turn the
canonical model into a dimensional one.

Tools: Python 3.11+ with `decimal.Decimal` for exact money, `pydantic` for
contract enforcement, `lxml` for secure XML, `pandas` for tabular work, and SQL
views for the serving layer. The transformation core is deliberately plain
Python over typed models rather than a dataframe pipeline, because every step
here is a per-record rule with provenance to record, and that is awkward to
express as vectorised column operations.

Implementation: `src/paytrace/transform.py`. Catalogue emitted on every run to
`output/pipeline_report.json` under `star_schema.transformations_applied`.

---

## The ten transformations

| ID | Name | Input → Output | Why it exists |
|---|---|---|---|
| `T01` | Structural canonicalisation | UPI JSON + ISO 20022 XML → one payment/event model | Two rails, one set of analytics. Without it every query needs a rail-specific branch. |
| `T02` | Party pseudonymisation | `payer_vpa`, `Dbtr/Nm` → `party_token` | Joinable identity without carrying raw identifiers through the analytical layer |
| `T03` | Temporal derivation | UTC instant → `date_key`, `local_hour`, `day_of_week`, `is_weekend` | Retail payments have a daily shape that UTC smears across two calendar days |
| `T04` | Monetary integerisation | `Decimal` → exact `INTEGER` minor units | Exact arithmetic in an engine with no decimal type |
| `T05` | Reporting-currency conversion | amount + pinned rate → `amount_reporting_gbp` | One labelled cross-currency measure, reproducible because the rate is pinned |
| `T06` | Amount banding | continuous amount → ordered ordinal band | Distribution shape survives aggregation; a mean amount over a log-normal tail does not |
| `T07` | Party dimension conformance | debtor and creditor roles → one `dim_party` | A merchant that also pays suppliers is one party, not two |
| `T08` | Velocity windowing | event stream → past-only 1h / 24h counts and sums | Behavioural context. A payer's tenth payment this hour is different from their first. |
| `T09` | Risk signal derivation | amount + thresholds + history → round / near-threshold / new-counterparty flags | Explainable triage signals |
| `T10` | Star-schema assembly | facts + five conformed dimensions | The model the dashboard and BI tools read |

---

## The four decisions worth defending

### T04/T05: money is never a float, and the cross-currency measure is always labelled

`amount` is `Decimal` from parse to storage and is never converted to `float`.
`0.1 + 0.2 != 0.3` in binary floating point, and a reconciliation that disagrees
with the ledger by a thousandth of a unit is a failed reconciliation.
`amount_minor_units` is the exact integer representation, computed with the
currency's own exponent from `CURRENCY_MINOR_UNITS` — 2 for INR and GBP, **0 for
JPY, 3 for KWD** — so "multiply by 100" would be wrong for two of the fourteen
currencies in the allowlist.

Summing INR and GBP is meaningless, so the fact carries `amount` in its own
currency *and* `amount_reporting_gbp` converted at an explicitly pinned rate.
Three properties travel with that column:

- `rate_as_of` — the date the rate is pinned to;
- `rate_source_class` — literally `pinned-illustrative`;
- a caveat in the provenance block stating it is comparable within a batch and
  **is not a valuation**.

The dashboard shows native currency by default. Pinning the rate is what makes a
published cross-currency figure re-derivable a year later; using live FX would
make the same batch produce different numbers on different days.

Verified by `test_minor_units_are_exact`,
`test_classic_float_error_does_not_occur`,
`test_reconciliation_total_is_exact_over_many_rows` (1,000 × `0.01` = exactly
`10.00`) and `test_fx_conversion_is_labelled_and_pinned`.

### T08: velocity windows cannot see the future

This is the most common defect in hand-rolled feature engineering, and it is
silent. A feature computed over "all events for this payer" includes the event
being described, so a model trained on it learns from its own label. Slightly
subtler: a window that includes *later* events leaks information that would not
exist at decision time, and the resulting accuracy is unreproducible in
production.

The implementation measures **before** appending the current event, and evicts
expired entries before measuring:

```python
while window and occurred - window[0][0] > timedelta(hours=24):
    window.popleft()
count_1h = sum(1 for moment, _ in window if occurred - moment <= timedelta(hours=1))
...
window.append((occurred, payment.amount))   # only now
```

`test_velocity_window_is_strictly_past_exclusive` asserts the counts are exactly
`[0, 1, 2, 3, 4, 5]` over six events by one payer —
not `[1, 2, 3, 4, 5, 6]`, which is what a naive implementation produces and
which looks entirely reasonable in a dashboard.
`test_velocity_window_expires_old_events` asserts the 1-hour window empties
while the 24-hour window does not.

The policy is stated in the emitted provenance:

> Windows are strictly past-exclusive: a feature is computed before its own
> event is appended, so no row can observe itself or any later row.

### T09: risk signals are explainable rules, not a score

Three signals, each a rule a reviewer can argue with:

| Signal | Rule | Rationale |
|---|---|---|
| `is_round_amount` | Exact multiple of 1,000 with no fractional part | Round figures cluster around manual entry and test transactions |
| `is_near_threshold` | In `[0.95 × ceiling, ceiling)` for the currency | Structuring: amounts parked just beneath a transfer or reporting ceiling. INR 100,000 reflects the NPCI retail UPI limit for most person-to-person transfers; GBP 10,000 is illustrative. |
| `is_new_counterparty_pair` | First time this debtor-creditor pair is seen | A first payment to a new counterparty carries different risk from the hundredth |

Deliberately **not** a machine-learned score. In a compliance review queue an
unexplainable score is a liability: a reviewer cannot act on "0.73" and an
auditor cannot accept it. These rules are each one sentence, and the thresholds
are configuration rather than constants buried in code
(`STRUCTURING_THRESHOLDS`).

The boundary case matters and is tested: at or *above* the ceiling is not "just
beneath" it, so `100000.00` is **not** flagged while `96000.00` is
(`test_near_threshold_flag_targets_the_structuring_band`).

Nothing here is an allegation and nothing blocks a payment. The dashboard panel
says so.

### T07: one conformed party dimension, two roles

Debtor and creditor are *roles*, not entities. Modelling them as separate
dimensions would make a merchant that also pays suppliers two rows that never
join, so "who are our busiest counterparties" would have two different answers.
`dim_party` is keyed on `party_token` with `roles_observed` accumulating as
`debtor|creditor`, `first_seen_at` taking the minimum and `last_seen_at` the
maximum, so the observation window only widens on replay.
`test_party_dimension_conforms_both_roles` asserts a party seen in both roles is
one row with both roles recorded.

---

## Why the fact grain is the lifecycle event

A payment can be observed several times — initiated, pending, then settled or
reversed. A fact table at payment grain would have to overwrite history or
invent a "current status" column that is wrong the moment a late event arrives.
At event grain the fact table is append-only, which is what makes re-running a
batch a no-op, and every historical state stays queryable.

The trap this creates: counting rows in `fact_payment_event` over-counts
payments. Every payment-level measure therefore uses
`COUNT(DISTINCT business_payment_id)`, and `gold_payment_reconciliation` is built
from `silver_payment` rather than from the fact table. See
[point 7](07_SCHEMA_DESIGN.md#the-trap-this-grain-creates-and-the-guard-against-it)
and the [reconciliation methodology](RECONCILIATION_METHODOLOGY.md).

`test_fact_grain_is_the_event_not_the_payment` asserts two events of one payment
produce two fact rows and one `dim_payment` row with both statuses recorded.

---

## Measured output

Default batch, `--count 1000 --seed 20261101`, 929 accepted payments:

| Table | Rows |
|---|---:|
| `fact_payment_event` | 929 |
| `dim_payment` | 929 |
| `dim_party` | 729 |
| `dim_date` | 25 |
| `dim_currency` | 2 |
| `dim_rail` | 2 |
| `dim_status` | 5 |

`dim_party` holding 729 rows for 929 payments is the conformance working: payers
are drawn from a pool and merchants repeat, so parties are shared across
payments rather than being one-per-transaction.

Reconciliation after transformation, from `gold_payment_reconciliation`:

| Rail | Currency | Payments | Total amount | SUCCESS |
|---|---|---:|---:|---:|
| ISO20022 | GBP | 91 | 375,925,501.96 | **0** |
| UPI | INR | 838 | 65,670,948.12 | 737 |

The ISO 20022 `SUCCESS` count of zero is **correct, not missing data**. A
`pacs.008` is an instruction, so the only lifecycle state it evidences is
`RECEIVED`, and `dim_status.counts_as_completed` is `0` for that state. Counting
those 91 instructions as completed payments would overstate settled volume by
the entire ISO rail. `test_received_is_never_counted_as_completed` asserts it.

Note also that the two totals are never added together. 375.9 million GBP and
65.7 million INR do not sum to anything.

See also: [point 5, data storage](05_DATA_STORAGE.md) ·
[point 7, schema design](07_SCHEMA_DESIGN.md) ·
[reconciliation methodology](RECONCILIATION_METHODOLOGY.md)
