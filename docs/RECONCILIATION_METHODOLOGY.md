# Reconciliation methodology

Reconciliation here means **internal** reconciliation: the pipeline's own
account of what it processed, computed two independent ways and required to
agree. It is not reconciliation against an external ledger, because no external
ledger exists in this model — see [what is deliberately absent](#what-is-deliberately-absent).

## The grain and the grouping

Reconciliation is performed at **payment grain**, grouped by **rail and
currency**.

```sql
SELECT rail, currency,
       COUNT(*)                  AS payment_count,
       SUM(amount_minor_units)   AS total_amount_minor_units,
       -- distinct payments with a SUCCESS event, not a count of SUCCESS events
       (SELECT COUNT(DISTINCT e.business_payment_id) ...) AS success_count
FROM silver_payment
GROUP BY rail, currency;
```

Four rules, each preventing a specific wrong number:

| Rule | What it prevents |
|---|---|
| Count payments from `silver_payment`, never from `silver_payment_event` or `fact_payment_event` | Over-counting. A payment with three lifecycle events contributes three event rows. |
| `COUNT(DISTINCT business_payment_id)` for success | A payment observed as `SUCCESS` twice counting twice |
| Never sum across currencies | A meaningless total. 375.9 million GBP and 65.7 million INR do not add up to anything. |
| Sum the `INTEGER` minor-unit column, never the `TEXT` decimal | Floating-point drift in a figure that must be exact |

## Dispositions partition the batch

Every received message gets exactly one disposition, and the four are mutually
exclusive:

| Disposition | In canonical totals? | Retained in bronze? |
|---|---|---|
| `accepted` | yes | yes |
| `quarantined` | no | yes, with a reason |
| `duplicate-delivery` | no | yes |
| `conflicting-delivery` | no | yes, flagged |

`build_report()` **asserts** that the four counts sum to the number of messages
ingested rather than trusting it:

```python
assert accepted + quarantined + duplicates + conflicts == received
```

A quality report whose own arithmetic does not close cannot be trusted about
anything else. `test_report_arithmetic_closes` covers it.

## Status semantics

| Status | Meaning | Counts as completed? |
|---|---|---|
| `SUCCESS` | The transfer completed | **yes** |
| `FAILED` | The transfer did not complete | no |
| `REVERSED` | Completed then reversed | no |
| `PENDING` | In flight | no |
| `RECEIVED` | An ISO 20022 **instruction** was accepted | **no** |

`RECEIVED` is the one that trips people up. A `pacs.008` is an instruction to
make a payment, not a confirmation that one settled, so the only lifecycle state
it evidences is `RECEIVED`. `dim_status.counts_as_completed` is `0` for that
state, and in the measured reconciliation the ISO 20022 rail shows
`success_count = 0`:

| Rail | Currency | Payments | Total amount | SUCCESS |
|---|---|---:|---:|---:|
| ISO20022 | GBP | 91 | 375,925,501.96 | **0** |
| UPI | INR | 838 | 65,670,948.12 | 737 |

That zero is **correct, not missing data**. Treating those 91 instructions as
completed payments would overstate settled volume by the whole ISO rail.
`test_received_is_never_counted_as_completed` asserts it in both the dimension
and the reconciliation output.

## Two independent derivations, required to agree

The same figures are computed twice, by different code over different
representations:

| Derivation | Path | Representation |
|---|---|---|
| Python | `transform.reconciliation_from_star()` over the in-memory star schema | `Decimal` summed in Python |
| SQL | `gold_payment_reconciliation` read through `SqliteWarehouse.reconciliation()` | `INTEGER` minor units summed by the database, divided back down by `dim_currency.minor_units` |

`test_sql_reconciliation_matches_the_python_report` requires them to be equal —
not approximately, exactly, including the string form of every total. Both sides
quantise to the currency's own minor unit so that `250` and `250.00` cannot
compare unequal as text while being the same amount. That formatting detail was
a real test failure, and quantising at both ends is the fix.

The PostgreSQL integration suite performs the same cross-check against a real
server (`tests/test_postgres_integration.py`), so a third derivation is
available when a test database is configured.

## Duplicate versus conflict

These are different phenomena and collapsing them is the most common
reconciliation error in a redelivering system.

| | Same identity | Payload hash | Treatment |
|---|---|---|---|
| **Exact redelivery** | yes | identical | Deduplicated. Idempotent redelivery is normal on payment rails. |
| **Conflicting redelivery** | yes | different | Quarantined separately and flagged. Two sources disagree about the same payment. |

Deduplicating a conflict would silently discard one party's version of a
payment. On the measured batch: 40 exact redeliveries deduplicated, 15 conflicts
isolated. `test_conflicting_payload_is_not_counted_as_duplicate` and
`test_exact_redelivery_is_deduplicated` cover both directions.

Duplicate identity is assessed **after** canonicalisation, because it is a
property of the business event rather than of the bytes: two messages differing
only in JSON key order are the same delivery
(`test_identifiers_do_not_depend_on_field_order`).

## What is deliberately absent

There is no independent ledger or settlement extract in this model. Therefore
the following metrics are **not** reported, because any value would be
fabricated:

- matched versus unmatched payment rate against an authoritative ledger
- amount-mismatch, currency-mismatch and status-mismatch counts
- outstanding exception ageing
- settlement-window breach rate

These are future integration fields, not dashboard results. Substituting payment
counts for a match rate would produce a number that looks like a reconciliation
result and means nothing. The [BI dashboard](08_BI_DASHBOARD.md) and
[Power BI guidance](powerbi.md) both state this where the measures would
otherwise go.

To add them, bring in an approved ledger dataset, define the match key and
tolerance explicitly, and then report match rate with its denominator.

## For context: why this matters beyond the project

The G20 roadmap for enhancing cross-border payments, endorsed in 2021, sets
end-2027 targets including 75% of cross-border wholesale payments credited
within one hour of initiation. The FSB's October 2025 progress report found cost
and end-user transparency had barely moved, making the 2027 timetable look out
of reach. Hitting speed targets depends on breaks being detected and resolved
quickly, which depends on reconciliation being exact rather than approximately
right — which is why this project refuses tolerance bands on money.

Sources: [G20 Roadmap for Enhancing Cross-border Payments](https://www.fsb.org/uploads/P091025-1.pdf) ·
[FSB G20 targets](https://www.fsb.org/work-of-the-fsb/financial-innovation-and-structural-change/cross-border-payments/g20-targets-for-enhancing-cross-border-payments-2/) ·
[Understanding the G20 cross-border payments targets](https://thepaypers.com/payments/explainers/understanding-the-g20-cross-border-payments-targets)

See also: [point 4, transformation](04_DATA_TRANSFORMATION.md) ·
[point 7, schema design](07_SCHEMA_DESIGN.md) ·
[data quality report](DATA_QUALITY_REPORT.md)
