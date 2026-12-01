# 6. Database justification

> **Mandatory workflow point 6.** Explain why you selected that database.

## The decision in one paragraph

PayTrace stores processed data in a **relational database with exact decimal
arithmetic and enforced constraints**: PostgreSQL 16 as the production target
(`sql/001_bronze_silver_gold.sql`), SQLite as the zero-install execution target
(`sql/sqlite/010_warehouse.sql`). The choice is driven by one property that
dominates every other consideration in a payment system: **a payment total that
is wrong by one minor unit is a failed reconciliation, not a rounding
difference**. That requirement rules out float arithmetic, rules out
"constraints in the application layer", and makes the relational model the
cheapest correct answer rather than the conventional one.

This document explains how that conclusion was reached, what was rejected, and
— the part usually missing — the conditions under which this choice would be
*wrong*.

---

## Step 1: derive the requirements from the workload, not from the catalogue

The requirements below come from the data and the access patterns, which is why
they can discriminate between candidates. A requirements list that every
database satisfies has not done any work.

| # | Requirement | Where it comes from | Consequence if unmet |
|---|---|---|---|
| **R1** | Exact decimal arithmetic on money | Reconciliation compares a computed total against an authoritative total. There is no tolerance band. | Binary floating point makes `0.1 + 0.2 != 0.3`. Summing a million amounts in `float64` drifts, and the drift is data-dependent, so it is not even reproducible. |
| **R2** | Atomic multi-table writes | One message writes bronze, silver payment, silver event, dimensions and fact. | A partial batch makes the gold views disagree with the pipeline report. A reconciliation that disagrees with itself is worse than none. |
| **R3** | Idempotent upsert on a deterministic key | Payment rails redeliver. Replay must be a no-op. | Either duplicated revenue or a bespoke dedupe table that is itself a consistency problem. |
| **R4** | Declarative referential integrity | Every event belongs to a payment; every fact row references real dimension members. | An orphan event is an amount with no payment. The dashboard would show money nobody can trace. |
| **R5** | Domain constraints at the storage boundary | `amount > 0`, `currency` is three characters, `status` is in a closed set, `score` is in `[0, 1]`. | A bug anywhere upstream silently writes `status = 'DEFINITELY_SETTLED'`, and every later report inherits it. |
| **R6** | Ad-hoc multi-dimensional SQL | BI reads slice by rail x currency x date x status x band. Queries are not known in advance. | Analysts cannot answer new questions without an engineering change. |
| **R7** | Server-side aggregation at the read layer | Gold views aggregate on each read so BI and the pipeline cannot diverge. | Metric definitions get re-implemented per tool and drift. This is the single most common cause of "two dashboards, two numbers". |
| **R8** | Modest, bounded data volume | Measured: ~1,000-25,000 messages per batch; the largest realistic scale-up in [point 10](10_DISTRIBUTED_PROCESSING.md) is tens of millions of rows. | Nothing. This requirement is the one that *removes* options rather than adding them. |
| **R9** | Reproducible on an unprivileged machine | The quality scores must be verifiable by a reader with no credentials. | An unverifiable claim. |

R8 deserves emphasis because it is usually skipped. The volume here is small.
That is a finding, not an embarrassment, and it is what makes an engine chosen
for horizontal scale a bad fit: its costs are real and its benefit is zero.

---

## Step 2: evaluate the candidates against those requirements

| Candidate | R1 exact decimal | R2 atomic | R3 idempotent upsert | R4 FK integrity | R5 constraints | R6 ad-hoc SQL | R7 server-side views | Verdict |
|---|---|---|---|---|---|---|---|---|
| **PostgreSQL** | `NUMERIC` — exact, arbitrary precision | Yes, MVCC transactions | `INSERT ... ON CONFLICT` | Yes | `CHECK`, `UNIQUE`, domains | Full | Views, materialised views | **Selected (production)** |
| **SQLite** | No decimal type — mitigated by storing exact `INTEGER` minor units | Yes, serialisable by default | `INSERT ... ON CONFLICT` | Yes, with `PRAGMA foreign_keys=ON` | `CHECK`, `UNIQUE` | Full | Views | **Selected (reproducible target)** |
| **MongoDB** | `Decimal128` exists, but integrity is the application's job | Multi-document transactions since 4.0, with caveats | Upsert by `_id` | No declarative FKs | JSON Schema validation, weaker than `CHECK` | Aggregation pipeline, not SQL | `$lookup` is awkward across five dimensions | Rejected — see below |
| **Cassandra** | `decimal` type, but no multi-partition atomicity | No cross-partition transactions | Upsert is native, last-write-wins | No | Minimal | CQL has no joins; queries must be designed first (R6 fails) | No | Rejected |
| **DuckDB** | `DECIMAL` — exact | Yes | Yes | Yes | Yes | Full, excellent analytics | Yes | **Strong alternative** — see "when this choice is wrong" |
| **Parquet + Iceberg** | Exact decimal logical type | Atomic via snapshot commit | Needs `MERGE` / WAP machinery | No enforcement | No enforcement | Via an engine | No | Rejected at this scale |
| **Spreadsheet / CSV** | No | No | No | No | No | No | No | Rejected |

### Why not MongoDB, specifically

MongoDB is the usual answer when a project says "we have JSON, so we need a
document store", and the reasoning does not survive contact with this workload.

1. **The data stops being document-shaped almost immediately.** The raw message
   is a document and is stored as one — as an opaque `BYTEA`/`BLOB` in bronze,
   because the raw bytes must be preserved for hashing and audit, not queried.
   Everything downstream is a *relation*: a payment has many events, a payment
   has many screening candidates, a fact row references five dimensions. Those
   are joins. Modelling them as embedded sub-documents makes the event history
   unbounded inside a payment document, and modelling them as references means
   doing joins by hand in application code.
2. **It moves integrity from the database into the application.** R4 and R5 are
   then enforced only as long as every writer remembers to enforce them.
   PayTrace has one writer today, and a constraint that exists only in today's
   writer is not a constraint.
3. **The schema is known and stable.** Schema flexibility is MongoDB's central
   advantage, and here it is actively unwanted: the whole point of
   [point 2](02_DATA_PROFILING.md) and [point 3](03_DATA_CLEANING.md) is that an
   unexpected field is a *contract breach* to be reported
   (`UNKNOWN_FIELD`), not a field to absorb silently.

To be fair to the alternative: MongoDB would be the better choice if the message
schema were genuinely unknown or varied per counterparty, if the bronze layer
needed rich queries over heterogeneous raw documents, or if the write volume
demanded horizontal sharding. None of those hold here, and
[point 10](10_DISTRIBUTED_PROCESSING.md) measures the last one rather than
asserting it.

---

## Step 3: handle the one thing the chosen engine cannot do

SQLite has no exact decimal type. Rather than accept floating-point money, every
monetary column is stored **twice**:

| Column | Type | Role |
|---|---|---|
| `amount_text` | `TEXT` | The exact decimal, e.g. `"1250.50"`. For display and audit. Never summed. |
| `amount_minor_units` | `INTEGER` | Exact minor units, e.g. `125050`. All arithmetic happens here. |

Every `SUM()` in `sql/sqlite/010_warehouse.sql` operates on the `INTEGER`
column, and `SqliteWarehouse.reconciliation()` divides back down by the
currency's own minor-unit exponent from `dim_currency`. The exponent is per
currency, not hard-coded to two, because JPY has none and KWD has three — so
"multiply by 100" would be wrong for both.

This is the standard answer to money in a system without a decimal type, and it
is verified rather than assumed:

- `test_minor_units_are_exact` — exact conversion across INR, JPY, KWD, GBP.
- `test_classic_float_error_does_not_occur` — the `0.1 + 0.2` case.
- `test_reconciliation_total_is_exact_over_many_rows` — 1,000 x `0.01` sums to
  exactly `10.00`.
- `test_money_round_trips_through_sqlite_exactly` — every stored row re-derives
  its own minor units.
- `test_sql_reconciliation_matches_the_python_report` — the SQL aggregation and
  an independent in-memory derivation agree to the last digit.

In PostgreSQL the `NUMERIC` column makes the dual representation unnecessary,
and the schema uses `NUMERIC(20, 4)` directly.

---

## Step 4: why two engines rather than one

This is a deliberate trade, not indecision.

- **PostgreSQL is the production target.** It has the right type system, real
  concurrency, and the operational tooling a payment warehouse needs. The schema
  and the idempotent upserts live in `sql/001_bronze_silver_gold.sql` and
  `src/paytrace/storage.py`, and the integration suite in
  `tests/test_postgres_integration.py` exercises them against a real server.
- **SQLite is the reproducibility target.** It ships inside Python, so
  `paytrace run-all` builds a complete, constraint-enforced, view-backed
  warehouse on any machine with no server, no container and no credentials. R9
  is satisfied without asking the reader to trust anything.

The cost is maintaining two dialects. It is paid down by keeping the models
identical in shape and by having `test_sql_reconciliation_matches_the_python_report`
assert that the two derivations agree, so a divergence shows up as a test
failure rather than as a surprise in a report.

**Honest status.** The PostgreSQL path is implemented and safety-gated but is
*not* live-verified in this environment, because
`PAYTRACE_POSTGRES_TEST_URL` is unset and no credentials were guessed. See
[Testing and verification](TESTING_AND_VERIFICATION.md) for exactly what that
means and how to run it.

---

## When this choice would be wrong

A justification that cannot be falsified is not a justification. Each row below
is a condition that would change the decision.

| Condition | What it would break | Better choice |
|---|---|---|
| Analytical scans over 10^8+ fact rows become the dominant workload | Row-store scans and B-tree indexes stop paying; column pruning and vectorised execution start to dominate | **DuckDB** for single-node analytics, or Parquet + a query engine. The bronze/silver write path would stay relational. |
| Writes must be accepted in several regions with local latency | Single-primary PostgreSQL becomes the bottleneck and the availability risk | A multi-region store with explicit conflict resolution, accepting the consistency cost that decision implies |
| The source schema becomes genuinely heterogeneous per counterparty | Closed-world validation would reject legitimate variation | A document store for bronze, keeping the relational model for silver and gold |
| Sub-second streaming freshness becomes a requirement | Batch windows are the limit, not the engine | An append-only log plus a streaming engine; see [point 10](10_DISTRIBUTED_PROCESSING.md) |
| Years of immutable history must be retained cheaply | Storage cost and vacuum pressure grow in the operational database | Table format with object storage for cold partitions |

The most interesting of these is DuckDB. It satisfies R1 through R7 and would
likely beat PostgreSQL on the gold-layer aggregations. It was not selected
because the write path needs durable, concurrent, transactional upserts against
a long-lived shared database, which is PostgreSQL's strength and not DuckDB's
design centre. If this project grew a separate analytical layer fed from silver,
DuckDB is the engine it should use — and the gold views are deliberately
read-only so that substitution stays cheap.

---

## Evidence

| Claim | How to check |
|---|---|
| The warehouse is real and queryable | `paytrace run-all`, then `sqlite3 output/paytrace.sqlite ".tables"` |
| Constraints are enforced, not documented | `tests/test_transform_and_warehouse.py::test_amount_constraint_rejects_non_positive_money`, `::test_status_constraint_rejects_an_invented_lifecycle_state` |
| Replay is idempotent | `::test_persisting_the_same_batch_twice_changes_nothing`, and the `idempotent` field in `output/pipeline_report.json` |
| Money survives the round trip exactly | `::test_money_round_trips_through_sqlite_exactly` |
| SQL and Python agree | `::test_sql_reconciliation_matches_the_python_report` |

See also: [point 5, data storage](05_DATA_STORAGE.md) ·
[point 7, schema design](07_SCHEMA_DESIGN.md) ·
[point 10, distributed processing](10_DISTRIBUTED_PROCESSING.md)
