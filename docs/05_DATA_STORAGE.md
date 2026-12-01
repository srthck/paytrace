# 5. Data storage

> **Mandatory workflow point 5.** Store processed data in an SQL or NoSQL
> database.

The *choice* of database is argued in [point 6](06_DATABASE_JUSTIFICATION.md).
This document is about the write path: what lands where, why it is idempotent,
and how that is verified rather than claimed.

## Run it

```powershell
paytrace run-all
sqlite3 output\paytrace.sqlite ".tables"
sqlite3 output\paytrace.sqlite "SELECT * FROM gold_payment_reconciliation;"
```

No server, no container, no credentials. The warehouse is a single file at
`output/paytrace.sqlite`, built from `sql/sqlite/010_warehouse.sql`, with
foreign keys enforced and 11 gold views queryable.

PostgreSQL is the production target and is implemented in
`src/paytrace/storage.py`:

```powershell
docker compose up -d
psql $env:DATABASE_URL -f sql\001_bronze_silver_gold.sql
psql $env:DATABASE_URL -f sql\003_migrate_audit_fixes.sql
py -m paytrace.pipeline --input data\generated --database-url $env:DATABASE_URL
```

## What lands where

Measured on the default batch (`--count 1000 --seed 20261101`); the same figures
appear in `output/pipeline_report.json` under `warehouse.row_counts`.

| Table | Rows | Grain |
|---|---:|---|
| `bronze_raw_payment_message` | 1,055 | one received delivery, payload preserved as bytes |
| `bronze_detected_defect` | 315 | one defect class observed on one delivery |
| `bronze_applied_repair` | 176 | one applied repair, with before and after values |
| `silver_payment` | 929 | one business payment |
| `silver_payment_event` | 929 | one lifecycle observation |
| `silver_screening_candidate` | 13 | one party-to-list-entry match |
| `fact_payment_event` | 929 | one lifecycle event, analytical grain |
| `dim_party` | 729 | one conformed party, both roles |
| `dim_date` | 25 | one calendar day |
| `dim_currency` | 2 | one currency, with minor units and pinned rate |
| `dim_rail` | 2 | one rail, with settlement semantics |
| `dim_status` | 5 | one lifecycle state, with `counts_as_completed` |
| **total** | **5,109** | across 12 tables and 11 views |

**Bronze holds 1,055 rows and silver holds 929.** The 126-row gap is the point
of having two layers: 71 quarantined, 40 exact redeliveries and 15 conflicting
redeliveries are retained in full at bronze and produce no payment. A pipeline
that discarded them would have no quality signal and no audit trail, and could
not answer "what happened to message X".

## The three properties that matter

### 1. The whole batch lands, or none of it does

`persist_batch()` writes bronze, silver, the dimensions, the fact table and the
screening candidates in **one transaction**, rolling back on any exception. A
partially written batch would make the gold views disagree with the pipeline
report, and a reconciliation that disagrees with itself is worse than having no
warehouse at all.

### 2. Replay is a no-op

Every statement is an upsert keyed on a deterministic identifier, so persisting
the same batch twice leaves the warehouse byte-identical. This is not asserted —
`verify_idempotency()` runs on **every** `run-all`, persisting the batch a
second time and comparing row counts table by table. The result is written to
`output/pipeline_report.json`:

```json
"idempotency": { "idempotent": true, "tables_that_changed": {} }
```

| Table | Conflict key | Action | Why |
|---|---|---|---|
| bronze | `(source_name, payload_hash)` | update disposition | Physical delivery identity. Replaying a batch is a no-op; two distinct deliveries of identical content are both retained, so redelivery stays observable. |
| `silver_payment` | `business_payment_id` | do nothing | First observation wins. Later events update the event table, not the payment. |
| `silver_payment_event` | `event_id` | do nothing | The event id includes status and timestamp, so a *new* status is a new row while a replay is not. |
| screening | `(payment, role, entry)` | update score and method | A re-screen against an updated list should refresh the match, not duplicate the review item. |
| `dim_party` | `party_token` | update windows | `first_seen_at` takes the minimum, `last_seen_at` the maximum, so the window only ever widens. |
| `fact_payment_event` | `event_id` | do nothing | Append-only by construction. |

The one asymmetry worth noting: bronze **updates** the disposition on conflict
while silver does nothing. That is deliberate. A disposition is a judgement the
current code made about a message and should be refreshed when the code
improves; a canonical payment is a fact about the business and should not be
silently rewritten.

### 3. Money survives the round trip exactly

SQLite has no exact decimal type. Storing money as `REAL` would put
floating-point error into a reconciliation, so every monetary column is stored
twice — the exact decimal as `TEXT`, exact minor units as `INTEGER` — and every
`SUM()` in the gold views operates on the integer column. The minor-unit
exponent comes from `dim_currency` per currency, because JPY has none and KWD
has three, so "multiply by 100" is wrong for both.

The detail is in [point 6](06_DATABASE_JUSTIFICATION.md#step-3-handle-the-one-thing-the-chosen-engine-cannot-do).
The verification is `test_money_round_trips_through_sqlite_exactly` and
`test_sql_reconciliation_matches_the_python_report`, the latter comparing the SQL
aggregation against an independent in-memory derivation from the star schema.

## Constraints do work at runtime

Constraints are only worth having if they fire. Two tests attempt a violation
and require an `IntegrityError`:

```python
test_amount_constraint_rejects_non_positive_money          # amount_minor_units > 0
test_status_constraint_rejects_an_invented_lifecycle_state  # status IN (...)
```

The full constraint table is in [point 7](07_SCHEMA_DESIGN.md#constraints-and-the-fact-they-are-enforced).

One implementation note: `SqliteWarehouse.reset()` suspends
`PRAGMA foreign_keys` while dropping objects and restores it immediately
afterwards. Dropping a parent before its children is a violation however the
drops are ordered in an interdependent schema, so this is necessary rather than
a shortcut — and it is scoped to teardown, never to a write path.

## Honest status of the PostgreSQL path

| Item | Status |
|---|---|
| Schema and migrations | Written: `sql/001`, `sql/003`, verification queries in `sql/004` |
| Idempotent upserts and rollback | Implemented in `src/paytrace/storage.py`; rollback covered by `test_repository_rolls_back_and_reraises_on_failure` |
| Integration suite | Written: `tests/test_postgres_integration.py` — applies the schema, persists twice, compares SQL reconciliation with Python, queries persisted screening rows |
| Live verification in this environment | **SKIPPED.** `PAYTRACE_POSTGRES_TEST_URL` is unset. No credentials were guessed and no server authentication was changed. |

### The two engines are not at parity, and that is worth stating

The PostgreSQL writer persists **4 tables** — `bronze.raw_payment_message`,
`silver.payment`, `silver.payment_event` and `silver.screening_candidate`. The
SQLite warehouse persists **12**, adding the quality-provenance tables
(`bronze_detected_defect`, `bronze_applied_repair`) and the full dimensional
model (`fact_payment_event` plus five dimensions).

So PostgreSQL covers the *canonical payment* model and the reconciliation it
supports; it does not yet carry the quality tables or the star schema. That is
why the HTML dashboard reads SQLite and the Power BI guidance targets the gold
views that do exist in both. Closing the gap is mechanical — the same upsert
pattern against the `NUMERIC` columns, where the dual
`amount_text`/`amount_minor_units` representation is unnecessary — but it is not
done, so no claim of equivalence is made.

Ranked beside the other evidence gaps in
[limitations and future work](LIMITATIONS_AND_FUTURE_WORK.md).

The suite refuses to run unless the target database name ends in `_test` or
`test`, because its teardown drops the three project schemas. That guard is a
safety feature, and a skip is reported as a skip — never as a pass. To run it:

```powershell
$env:PAYTRACE_POSTGRES_TEST_URL = "postgresql://user:password@localhost:5432/paytrace_test"
py -m pytest tests\test_postgres_integration.py -q
```

See [PostgreSQL setup](POSTGRESQL_SETUP.md) and
[testing and verification](TESTING_AND_VERIFICATION.md).

See also: [point 6, database justification](06_DATABASE_JUSTIFICATION.md) ·
[point 7, schema design](07_SCHEMA_DESIGN.md) ·
[point 8, BI dashboard](08_BI_DASHBOARD.md)
