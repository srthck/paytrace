# 9. Architecture and data flow

> **Mandatory workflow point 9.** Include a system architecture or data-flow
> diagram.

## System architecture

```mermaid
flowchart TB
  subgraph GEN["Measurement instrument (not part of the pipeline)"]
    G1["generators.py<br/>seeded fault injection"]
    G2["_manifest.json<br/><b>ground truth</b>"]
    G1 --> G2
  end

  subgraph SOURCE["Defined source"]
    S1["UPI JSON"]
    S2["ISO 20022 XML"]
    S3["sanctions snapshot<br/>(versioned CSV)"]
    S4["FX rates<br/>(pinned CSV)"]
  end
  G1 --> S1
  G1 --> S2

  subgraph PIPE["Batch pipeline — one process, no services"]
    direction TB
    P1["<b>1. ingest</b><br/>read bytes, SHA-256 on arrival,<br/>lenient parse"]
    P2["<b>2. profile</b><br/>completeness · uniqueness · validity<br/>consistency · accuracy · timeliness<br/>Benford · robust outliers"]
    P3["<b>3. clean</b><br/>16 repair rules, full provenance"]
    P4["<b>4a. validate</b><br/>closed-world contract + XSD<br/>+ business rules"]
    P5["<b>4b. canonicalise</b><br/>deterministic keys, both rails"]
    P6["<b>deduplicate</b><br/>exact replay vs conflict"]
    P7["<b>4c. transform</b><br/>T01-T10, star schema"]
    P8["<b>screen</b><br/>trigram blocking +<br/>confusable folding"]
    P1 --> P2 --> P3 --> P4 --> P5 --> P6 --> P7 --> P8
  end
  S1 --> P1
  S2 --> P1
  S3 --> P8
  S4 --> P7

  subgraph STORE["5. Storage"]
    W1["SQLite warehouse<br/><i>zero install, always runs</i>"]
    W2["PostgreSQL 16<br/><i>production target</i>"]
  end
  P6 --> W1
  P7 --> W1
  P8 --> W1
  P6 -. "--database-url" .-> W2

  subgraph SERVE["6. Serve"]
    V1["11 gold views<br/><i>the only read surface</i>"]
    V2["self-contained HTML dashboard<br/>7 pages, no CDN"]
    V3["Power BI / DirectQuery<br/><i>documented path</i>"]
    V1 --> V2
    V1 --> V3
  end
  W1 --> V1
  W2 -.-> V3

  subgraph EVAL["Blind evaluation"]
    E1["evaluation.py<br/>precision · recall · F1<br/>confusion matrix<br/>screening recall by variant"]
    E2["quality_scorecard.json/.md"]
    E1 --> E2
  end
  G2 --> E1
  P2 --> E1
  P6 --> E1
  P8 --> E1
  E2 --> V2

  subgraph PROV["Provenance"]
    L1["lineage.json<br/>OpenLineage RunEvent<br/>+ column-level map"]
  end
  P7 --> L1
  W1 --> L1
```

The dashed arrows are optional paths. Everything solid runs from one command,
`paytrace run-all`, with no server, container or credential.

**The important structural feature is the `G2 --> E1` edge, and the edges that
do not exist.** The ground-truth manifest reaches the evaluator and nothing
else. No stage inside `PIPE` can read it. That is what makes the scorecard in
[the quality benchmark](QUALITY_BENCHMARK.md) a blind measurement rather than a
tautology, and it is enforced structurally: `ingestion.RESERVED_NAMES` excludes
`_manifest.json` from the batch, and
`test_manifest_is_never_ingested_as_a_payment` asserts it.

---

## Data flow, by grain

```mermaid
flowchart LR
  A["<b>raw message</b><br/>one received delivery,<br/>including redeliveries<br/><i>1,055</i>"]
  B["<b>quarantine</b><br/>unrecoverable, with reason<br/><i>71</i>"]
  C["<b>redelivery</b><br/>exact 40 · conflicting 15"]
  D["<b>payment</b><br/>one business payment<br/><i>929</i>"]
  E["<b>lifecycle event</b><br/>one observation<br/><i>929</i>"]
  F["<b>screening candidate</b><br/>one party-to-entry match<br/><i>13</i>"]
  A -->|"rule-decidable defect,<br/>no safe repair"| B
  A -->|"identity already seen"| C
  A -->|"accepted"| D
  D --> E
  D --> F
```

Counts are the measured default batch (`--count 1000 --seed 20261101`). The four
dispositions **partition** the batch: every received message gets exactly one,
and `71 + 40 + 15 + 929 = 1,055`. `build_report` asserts this rather than
trusting it, because a quality report whose own arithmetic does not close cannot
be trusted about anything else.

### Why the stage order is what it is

| Order | Reason it is not the other way round |
|---|---|
| profile **before** clean | A profile taken after cleaning measures the cleaner, not the source. The "before" column in [point 3](03_DATA_CLEANING.md) would otherwise be meaningless. |
| clean **before** validate | Validating first reports formatting variance as schema failure. On the measured batch that would inflate the quarantine rate from 6.7% to roughly 18%, by rejecting 121 records that are entirely recoverable. |
| canonicalise **before** deduplicate | Duplicate identity is a property of the business event, not the bytes. Two messages differing only in JSON key order are the same delivery; two sharing an identity but differing in amount are not a duplicate at all. |
| transform **after** deduplicate | Velocity windows must not count a redelivery as a second payment. |
| screen **after** canonicalise | Screening needs the cleaned party name; screening raw bytes would miss every padded or case-shifted name. |

---

## Column-level lineage

`src/paytrace/lineage.py` holds the lineage as **data**, not prose, so a test
can check it (`test_column_lineage_references_real_tables`). A lineage document
that nothing verifies drifts from the code within one change.

```mermaid
flowchart LR
  subgraph IN["Source fields"]
    I1["upi.amount"]
    I2["iso.IntrBkSttlmAmt"]
    I3["upi.timestamp"]
    I4["upi.status"]
    I5["upi.payer_vpa"]
    I6["reference.fx_rates_pinned"]
  end
  subgraph RULES["Repairs / transformations"]
    R1["R20 R21 R22 R23<br/>numeric repair"]
    R2["T04<br/>integer minor units"]
    R3["R40 R41 R42<br/>temporal parse"]
    R4["T03<br/>UTC + local hour"]
    R5["R12<br/>status synonym"]
    R6["R01 R50 + T02<br/>pseudonymise"]
    R7["T05<br/>pinned conversion"]
    R8["T08<br/>past-only window"]
  end
  subgraph OUT["Stored columns"]
    O1["silver_payment.amount_minor_units"]
    O2["silver_payment_event.occurred_at"]
    O3["silver_payment_event.status"]
    O4["silver_payment.debtor_token"]
    O5["fact.amount_reporting_gbp"]
    O6["fact.payer_events_prior_24h"]
    O7["gold_payment_reconciliation<br/>.total_amount_minor_units"]
  end
  I1 --> R1 --> R2 --> O1 --> O7
  I2 --> R1
  I3 --> R3 --> R4 --> O2
  I4 --> R5 --> O3
  I5 --> R6 --> O4
  O1 --> R7
  I6 --> R7 --> O5
  O2 --> R8 --> O6
  O4 --> R8
```

The full map covers 12 columns and 24 dataset edges, emitted on every run to
`output/lineage.json` inside an OpenLineage-shaped `RunEvent`
(`eventType`, `run`, `job`, `inputs`, `outputs`, with facets), so it can be
posted to a compatible backend such as Marquez without translation. It is
written to a file rather than over HTTP because a coursework pipeline should not
need a running collector to produce its own provenance.

`downstream_of()` answers impact questions by walking the edges forward.
`test_impact_analysis_from_the_fx_table_is_bounded` asserts that changing the FX
table affects `fact_payment_event` but **not** `bronze_raw_payment_message` — a
lineage graph that reports everything as affected by everything is no more
useful than none.

---

## Reproducibility as an architectural property

Four things are pinned so that a published number can be re-derived later:

| Pinned | Where | Without it |
|---|---|---|
| Batch clock | `clock.BATCH_ANCHOR` | Timeliness verdicts would change with the wall clock, so `TIMESTAMP_FUTURE` would be unreproducible |
| Source timezone offset | `clock.SOURCE_UTC_OFFSET` (+05:30, fixed) | A named zone needs `tzdata`, which is absent on Windows by default |
| FX rates | `data/reference/fx_rates.pinned.csv` with `rate_as_of` | Cross-currency figures would move for reasons unrelated to the data |
| Generator seed | `--seed`, recorded in the manifest and lineage | The scores would not be re-derivable |

India observes no daylight saving, so a fixed offset is *exactly* correct for
this rail. It would not be for a UK rail, and the code says so where the
constant is defined.

---

## Security posture

Payment messages are attacker-controlled input, so the parsers are configured
defensively and the configuration is tested rather than assumed.

| Control | Implementation | Test |
|---|---|---|
| XXE via entity substitution | `resolve_entities=False` | `test_external_entity_expansion_is_refused` |
| External entity fetch | `no_network=True` | same |
| DTD-declared entities | `load_dtd=False` | same |
| Billion laughs | `huge_tree=False` | `test_billion_laughs_is_refused` |
| Unbounded parse | 5 MiB ceiling checked **before** parsing | `test_oversized_payload_is_quarantined` |
| Hostile document crashing the batch | `XMLSchemaValidateError` caught and mapped to `MALFORMED_PAYLOAD` | both XML attack tests |
| Unmodelled field absorbed silently | `extra="forbid"` on the contract | `test_unknown_field_is_a_contract_breach_not_something_to_drop` |
| Party identifiers in the clear | Keyed pseudonyms in the analytical model | `test_valid_upi_is_normalized` |
| Untrusted text in the dashboard | Every interpolation HTML-escaped | `test_dashboard_escapes_untrusted_text` |

The four lxml switches are set **explicitly** rather than relying on library
defaults, which have changed between releases.

The last control is worth singling out: the XSD-crash case was found *by* the
XXE test. With entity resolution disabled, a document carrying unresolved entity
references makes libxml2 raise `XMLSchemaValidateError` instead of returning
`False`. Uncaught, one hostile message would abort an entire batch — an
availability bug reachable from untrusted input. It is now caught and classified.

### What is explicitly **not** implemented

No encryption at rest, no key management, no HSM, no bank connectivity, no
payment holds, no authentication or authorisation, no audit log retention
policy. The pseudonym is not production cryptography. See
[limitations](LIMITATIONS_AND_FUTURE_WORK.md).

---

## Deliberately deferred

| Technology | Why it is not here |
|---|---|
| Kafka / Redpanda | No streaming requirement; the batch path is not yet the bottleneck. A future adapter must reuse the same validation and canonicalisation functions and preserve the stable keys. |
| Flink / Spark | Measured as unnecessary, not assumed — see [point 10](10_DISTRIBUTED_PROCESSING.md) |
| Iceberg / Delta | No time-travel or multi-engine requirement at this volume. The write-audit-publish pattern it enables is approximated here by quarantining rather than branching. |
| dbt | 11 views in one file. dbt's value is dependency management across hundreds of models. |
| Airflow / Dagster | One job, one schedule. An orchestrator would be more moving parts than pipeline. |
| ML models, embeddings, GNNs | The risk features here are explainable rules. An unexplainable model in a compliance review queue is a liability, not a feature. |

Each of these is a reasonable next step under a stated condition rather than a
permanent exclusion. The relevant conditions are in
[limitations and future work](LIMITATIONS_AND_FUTURE_WORK.md).

See also: [point 10, distributed processing](10_DISTRIBUTED_PROCESSING.md) ·
[point 7, schema design](07_SCHEMA_DESIGN.md) ·
[performance](PERFORMANCE_BENCHMARK.md)
