# 7. Schema design

> **Mandatory workflow point 7.** Include an ER diagram or database schema
> diagram.

Three diagrams, because they answer different questions: the **layered model**
shows where data lives and why, the **entity-relationship diagram** shows the
operational entities and their cardinalities, and the **star schema** shows the
analytical model the dashboard reads.

DDL: `sql/sqlite/010_warehouse.sql` (executable, zero-install) and
`sql/001_bronze_silver_gold.sql` (PostgreSQL production target).

---

## Layered model

```mermaid
flowchart TB
  subgraph SRC["Source"]
    A1["UPI JSON"]
    A2["ISO 20022 XML"]
    A3["sanctions snapshot (CSV)"]
    A4["FX rates, pinned (CSV)"]
  end
  subgraph BRONZE["Bronze — every message as received"]
    B1["bronze_raw_payment_message<br/>payload BLOB + SHA-256 + disposition"]
    B2["bronze_detected_defect"]
    B3["bronze_applied_repair"]
  end
  subgraph SILVER["Silver — validated business entities"]
    C1["silver_payment"]
    C2["silver_payment_event"]
    C3["silver_screening_candidate"]
  end
  subgraph STAR["Dimensional — analytical model"]
    D1["fact_payment_event"]
    D2["dim_date"]
    D3["dim_party"]
    D4["dim_currency"]
    D5["dim_rail"]
    D6["dim_status"]
  end
  subgraph GOLD["Gold — the only read surface (views)"]
    E1["gold_payment_reconciliation"]
    E2["gold_data_quality_summary"]
    E3["gold_defect_profile"]
    E4["gold_repair_summary"]
    E5["gold_payment_activity"]
    E6["gold_screening_review"]
    E7["gold_risk_signals"]
    E8["gold_hourly_profile · gold_payment_daily_volume<br/>gold_payment_status_summary · gold_party_concentration"]
  end
  A1 --> B1
  A2 --> B1
  B1 --> B2
  B1 --> B3
  B1 --> C1
  C1 --> C2
  C1 --> C3
  A3 --> C3
  C2 --> D1
  A4 --> D1
  D2 --- D1
  D3 --- D1
  D4 --- D1
  D5 --- D1
  D6 --- D1
  B1 --> E2
  B2 --> E3
  B3 --> E4
  C1 --> E1
  C3 --> E6
  D1 --> E5
  D1 --> E7
  D1 --> E8
```

**Why the quality tables sit in bronze.** `bronze_detected_defect` and
`bronze_applied_repair` describe the *arriving message*, not the business
payment, and they exist for records that never became payments at all. Putting
them in silver would make quarantined messages unrepresentable in the quality
reporting — which is the only reporting they appear in.

**Why gold is views and not tables.** Metric definitions live in exactly one
place. If "completed payment" were computed in the pipeline *and* in the
dashboard *and* in a BI tool, the three would drift, which is the standard cause
of "two dashboards, two numbers". A view cannot drift from itself.

---

## Entity-relationship diagram

```mermaid
erDiagram
  BRONZE_RAW_PAYMENT_MESSAGE {
    integer ingestion_id PK
    text    source_name "physical delivery identity"
    text    source_message_id
    text    rail
    blob    payload "bytes exactly as received"
    text    payload_hash "SHA-256, 64 chars"
    text    received_at
    text    disposition "accepted|quarantined|duplicate-delivery|conflicting-delivery"
    text    quarantine_reason "null unless quarantined"
  }
  BRONZE_DETECTED_DEFECT {
    text source_name PK
    text defect_code PK
    text dimension "DAMA dimension"
    text detector "deterministic|statistical"
  }
  BRONZE_APPLIED_REPAIR {
    text source_name PK
    text rule_id PK
    text field_name PK
    text value_before PK
    text defect_code
    text value_after
    text note
  }
  SILVER_PAYMENT {
    text    business_payment_id PK
    text    source_message_id
    text    rail
    text    amount_text "exact decimal, never summed"
    integer amount_minor_units "exact integer, all arithmetic"
    text    currency
    text    debtor_token FK
    text    creditor_token FK
    text    debtor_name
    text    creditor_name
    text    first_seen_at
  }
  SILVER_PAYMENT_EVENT {
    text    event_id PK
    text    business_payment_id FK
    text    status "SUCCESS|FAILED|PENDING|REVERSED|RECEIVED"
    text    occurred_at
    text    amount_text
    integer amount_minor_units
    text    currency
    text    payload_hash
  }
  SILVER_SCREENING_CANDIDATE {
    text business_payment_id PK, FK
    text party_role PK "debtor|creditor"
    text matched_entry_id PK
    text party_token
    text matched_name
    text screened_name "comparison key, not the stored record"
    real score "0..1"
    text method "exact|alias|confusable|fuzzy"
    text disposition "review|cleared"
  }
  DIM_PARTY {
    text    party_token PK
    text    first_handle
    text    display_name
    text    roles_observed "debtor|creditor, conformed"
    text    rails_observed
    text    first_seen_at
    text    last_seen_at
    integer event_count
    integer has_confusable_name
  }
  DIM_DATE {
    integer date_key PK
    text    calendar_date
    integer year
    integer quarter
    integer month
    text    month_name
    integer day_of_week
    text    day_name
    integer iso_week
    integer is_weekend
  }
  DIM_CURRENCY {
    text    currency PK
    integer minor_units "2 INR/GBP, 0 JPY, 3 KWD"
    text    rate_to_reporting_currency
    text    reporting_currency
    text    rate_as_of
    text    rate_source_class "pinned-illustrative"
  }
  DIM_RAIL {
    text rail PK
    text message_standard
    text settlement_model
    text terminal_status_evidenced
    text notes
  }
  DIM_STATUS {
    text    status PK
    integer is_terminal
    integer is_settled
    integer counts_as_completed "RECEIVED = 0"
  }
  FACT_PAYMENT_EVENT {
    text    event_id PK
    text    business_payment_id
    integer date_key FK
    text    rail FK
    text    status FK
    text    currency FK
    text    debtor_token FK
    text    creditor_token FK
    text    occurred_at
    text    amount_text
    integer amount_minor_units
    text    amount_reporting_gbp "pinned rate, labelled"
    text    amount_band
    integer local_hour
    integer is_weekend
    integer is_round_amount
    integer is_near_threshold
    integer payer_events_prior_1h "past-only window"
    integer payer_events_prior_24h
    text    payer_amount_prior_24h
    integer is_new_counterparty_pair
    text    payload_hash
  }

  BRONZE_RAW_PAYMENT_MESSAGE ||--o{ BRONZE_DETECTED_DEFECT  : "exhibits"
  BRONZE_RAW_PAYMENT_MESSAGE ||--o{ BRONZE_APPLIED_REPAIR   : "was repaired by"
  BRONZE_RAW_PAYMENT_MESSAGE |o--o| SILVER_PAYMENT          : "becomes, if accepted"
  SILVER_PAYMENT             ||--|{ SILVER_PAYMENT_EVENT    : "is observed by"
  SILVER_PAYMENT             ||--o{ SILVER_SCREENING_CANDIDATE : "raises"
  DIM_PARTY                  ||--o{ SILVER_PAYMENT          : "pays / is paid"
  SILVER_PAYMENT_EVENT       ||--|| FACT_PAYMENT_EVENT      : "is loaded as"
  DIM_DATE                   ||--o{ FACT_PAYMENT_EVENT      : "dates"
  DIM_PARTY                  ||--o{ FACT_PAYMENT_EVENT      : "participates in"
  DIM_CURRENCY               ||--o{ FACT_PAYMENT_EVENT      : "denominates"
  DIM_RAIL                   ||--o{ FACT_PAYMENT_EVENT      : "carries"
  DIM_STATUS                 ||--o{ FACT_PAYMENT_EVENT      : "classifies"
```

### Cardinalities that carry a decision

| Relationship | Cardinality | Why |
|---|---|---|
| `BRONZE_RAW_PAYMENT_MESSAGE` to `SILVER_PAYMENT` | zero-or-one to zero-or-one | A quarantined, duplicate or conflicting message produces **no** payment. Bronze is not a subset of silver, and the difference is the quality signal. |
| `SILVER_PAYMENT` to `SILVER_PAYMENT_EVENT` | one to one-or-more | A payment exists because something was observed about it. There is no payment with zero events, and a payment may have many as its lifecycle progresses. |
| `SILVER_PAYMENT_EVENT` to `FACT_PAYMENT_EVENT` | one to one | The fact grain *is* the event grain. See below. |
| `DIM_PARTY` to `SILVER_PAYMENT` | one to many, twice | Debtor and creditor are two roles over **one conformed** party dimension, so a merchant that also pays suppliers is one row, not two. |

### Keys, and why they are deterministic

| Key | Derivation | Property it buys |
|---|---|---|
| `payload_hash` | SHA-256 of arrival bytes | Byte-identical redelivery detection |
| `business_payment_id` | `sha256(rail, source identifiers)[:32]` | Replay produces the same key, so upserts are idempotent |
| `event_id` | `sha256(rail, ids, status, timestamp)[:32]` | A status change is a new event; a replay of the same status is not |
| `party_token` | `sha256("token-v1", lower(identifier))[:32]` | Joinable pseudonym, stable across batches |
| `date_key` | `YYYYMMDD` as integer | Readable surrogate; a human can read a fact row without a join |

No surrogate sequence is used for business entities. A sequence would make the
key depend on insertion order, which would break idempotent replay — the same
message loaded twice would get two different keys.

**On `party_token`.** It is a keyed pseudonym for analytics, not production
cryptography: there is no secret key, so it resists casual inspection but not a
dictionary attack over a known identifier space. The
[data dictionary](data_dictionary.md) states this limitation beside the field.

### Deliberate denormalisations

| Choice | Cost | Benefit |
|---|---|---|
| `amount_text` and `amount_minor_units` both stored | Two columns, one invariant to maintain | Exact arithmetic in an engine with no decimal type; the invariant is asserted by `test_money_round_trips_through_sqlite_exactly` |
| `rail`, `status`, `currency` stored as natural keys in the fact | Wider rows than integer surrogates | A fact row is readable without five joins; the dimensions are tiny so the storage cost is negligible |
| `amount_reporting_gbp` precomputed | Must be recomputed if the rate changes | Cross-currency comparison without a per-query join to a rate table; `rate_as_of` and `rate_source_class` travel with it so nobody mistakes it for live FX |
| Velocity features precomputed on the fact | Cannot be recomputed by changing a query | Window functions over a growing fact table are expensive, and these are "as at event time" by definition, so freezing them is correct |

---

## Star schema

```mermaid
flowchart LR
  DD["dim_date<br/><i>25 rows</i>"] --> F
  DP["dim_party<br/><i>729 rows</i><br/>conformed, both roles"] --> F
  DC["dim_currency<br/><i>2 rows</i><br/>minor units + pinned FX"] --> F
  DR["dim_rail<br/><i>2 rows</i><br/>settlement semantics"] --> F
  DS["dim_status<br/><i>5 rows</i><br/>counts_as_completed"] --> F
  F["<b>fact_payment_event</b><br/><i>929 rows</i><br/>grain: one lifecycle event<br/>of one business payment"]
```

Row counts are from the default batch (`--count 1000 --seed 20261101`) and are
reproduced in `output/pipeline_report.json` under `warehouse.row_counts`.

### Why the fact grain is the event, not the payment

A payment can be observed several times — initiated, pending, then settled or
reversed. A fact table at *payment* grain would have to either overwrite history
or invent a "current status" column that is wrong the moment a late event
arrives. At event grain:

- the fact table is **append-only**, so re-running a batch inserts rows with
  identical primary keys and changes nothing — which is what makes the whole
  warehouse idempotent;
- every historical state stays queryable, so "how many payments were pending at
  noon" is answerable;
- `dim_payment` carries the payment-grain attributes and the set of observed
  statuses, so payment-level questions do not need a `GROUP BY` over the fact.

`test_fact_grain_is_the_event_not_the_payment` asserts that two events of one
payment produce two fact rows and one `dim_payment` row.

### The trap this grain creates, and the guard against it

Counting rows in `fact_payment_event` **over-counts payments**, because a
payment with three events contributes three rows. Every payment-level measure
therefore uses `COUNT(DISTINCT business_payment_id)`, and
`gold_payment_reconciliation` is deliberately built from `silver_payment` rather
than from the fact table. The [reconciliation methodology](RECONCILIATION_METHODOLOGY.md)
states the rule; `test_sql_reconciliation_matches_the_python_report` enforces it.

### `counts_as_completed` is the most important column in the model

`dim_status.counts_as_completed` is `0` for `RECEIVED`. A `pacs.008` is an
*instruction*, not a settlement confirmation, so counting it as a completed
payment would overstate settled volume — on the default batch, by all 91 ISO
payments. In the measured reconciliation the ISO 20022 rail shows
`success_count = 0`, and that is the correct answer rather than missing data.
`test_received_is_never_counted_as_completed` asserts it in both the dimension
and the reconciliation.

---

## Constraints, and the fact they are enforced

| Constraint | Table | Catches |
|---|---|---|
| `UNIQUE (source_name, payload_hash)` | bronze | Replay of the same physical delivery, while keeping two distinct deliveries of identical content |
| `CHECK (amount_minor_units > 0)` | silver_payment | Zero and negative amounts reaching storage |
| `CHECK (length(currency) = 3)` | silver_payment | Malformed currency codes |
| `CHECK (status IN (...))` | silver_payment_event | An invented lifecycle state |
| `CHECK (score >= 0 AND score <= 1)` | screening | A similarity score outside its range |
| `CHECK (disposition IN (...))` | bronze | A disposition outside the four-way partition |
| `REFERENCES` + `PRAGMA foreign_keys = ON` | events, facts, screening | Orphan events and facts pointing at absent dimension members |

Two tests prove these are live rather than decorative, by attempting the
violation and requiring an `IntegrityError`:
`test_amount_constraint_rejects_non_positive_money` and
`test_status_constraint_rejects_an_invented_lifecycle_state`.

## Evidence

| Claim | How to check |
|---|---|
| The schema applies cleanly and creates the expected surface | `test_schema_creates_the_expected_surface` |
| Every gold view is queryable | `test_gold_views_are_all_queryable` |
| Row counts match the report | `output/pipeline_report.json` → `warehouse.row_counts` |
| Lineage names only real tables | `test_column_lineage_references_real_tables` |

See also: [point 6, database justification](06_DATABASE_JUSTIFICATION.md) ·
[data dictionary](data_dictionary.md) ·
[reconciliation methodology](RECONCILIATION_METHODOLOGY.md)
