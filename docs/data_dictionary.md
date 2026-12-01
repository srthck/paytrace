# Data dictionary

Grains, in order of refinement. Every field below belongs to exactly one.

| Grain | Meaning | Table |
|---|---|---|
| **Raw message** | One received delivery, including redeliveries | `bronze_raw_payment_message` |
| **Defect** | One defect class observed on one delivery | `bronze_detected_defect` |
| **Repair** | One applied transformation, with before and after | `bronze_applied_repair` |
| **Payment** | One business payment, identified by a stable source/rail key | `silver_payment` |
| **Lifecycle event** | One distinct observation of a payment | `silver_payment_event`, `fact_payment_event` |
| **Screening candidate** | One party-to-list-entry match | `silver_screening_candidate` |
| **Party** | One conformed counterparty, across both roles | `dim_party` |

---

## Identifiers

| Field | Grain | Derivation | Meaning and limits |
|---|---|---|---|
| `source_name` | message | filename | The **physical delivery** identity. Two files with identical content are two deliveries. |
| `source_message_id` | message | `txn_id` / `MsgId` | The rail's own identifier. Not unique across deliveries. |
| `payload_hash` | message | SHA-256 of arrival bytes | Integrity fingerprint, taken **before** parsing. Supports comparison and duplicate detection; it is **not** a non-repudiation mechanism — there is no signature and no key. |
| `business_payment_id` | payment | `sha256(rail, source identifiers)[:32]` | Deterministic canonical key. Replay reproduces it, which is what makes upserts idempotent. |
| `event_id` | event | `sha256(rail, ids, status, timestamp)[:32]` | Deterministic key for one status occurrence. A new status is a new event; a replay of the same status is not. |
| `debtor_token`, `creditor_token`, `party_token` | payment, party | `sha256("token-v1", lower(identifier))[:32]` | Keyed pseudonym, joinable across batches. **Demonstration only:** there is no secret key, so it resists casual inspection but not a dictionary attack over a known identifier space. Not production cryptography. |
| `date_key` | event | `YYYYMMDD` as integer | Readable surrogate, so a fact row can be read without a join. |

---

## Money

| Field | Grain | Type | Meaning |
|---|---|---|---|
| `amount_text` | payment, event | `TEXT` | The exact decimal, e.g. `"1250.50"`. For display and audit. **Never summed.** |
| `amount_minor_units` | payment, event | `INTEGER` | Exact minor units, e.g. `125050`. **All arithmetic happens here.** |
| `currency` | payment, event | `CHAR(3)` | ISO 4217 code, checked against a pinned allowlist. `ZZZ` is well-formed and invalid. |
| `minor_units` | currency | `INTEGER` | Decimal places for the currency: 2 for INR and GBP, **0 for JPY, 3 for KWD**. Why "multiply by 100" is wrong. |
| `amount_reporting_gbp` | event | `TEXT` | Converted at a **pinned illustrative** rate. Comparable within a batch; **not a valuation**. |
| `rate_as_of`, `rate_source_class` | currency | `TEXT` | Provenance travelling with the conversion, so nobody mistakes it for live FX. |
| `amount_band` | event | `TEXT` | Ordered ordinal band (`A: under 1` … `H: 1m and above`) on the reporting-currency value. |

Money is `Decimal` from parse to storage and is never converted to `float`.
`0.1 + 0.2 != 0.3` in binary floating point, and a reconciliation that
disagrees by a thousandth of a unit is a failed reconciliation.

---

## Time

| Field | Grain | Meaning |
|---|---|---|
| `occurred_at` | event | Event instant, normalised to UTC. |
| `received_at` | message | Batch ingestion instant, from the **pinned** batch anchor rather than the host clock, so timeliness verdicts are reproducible. |
| `first_seen_at`, `last_seen_at` | payment, party | Observation window. Only ever widens on replay. |
| `local_hour` | event | Hour at the pinned +05:30 source offset. Retail payments have a daily shape that UTC smears across two calendar days. |
| `day_of_week`, `is_weekend`, `iso_week` | event, date | Calendar attributes derived in `T03`. |

Timestamps with no offset are interpreted at `SOURCE_UTC_OFFSET` (+05:30) and
the assumption is recorded in the repair provenance. India observes no daylight
saving, so a fixed offset is exactly correct for this rail and would **not** be
for a UK rail. This is the highest-risk assumption in the cleaner.

---

## Status and disposition

| Value | Field | Meaning |
|---|---|---|
| `SUCCESS` | `status` | Transfer completed. The only state counted as completed. |
| `FAILED` | `status` | Transfer did not complete. |
| `REVERSED` | `status` | Completed, then reversed. Never encoded as a negative amount. |
| `PENDING` | `status` | In flight. |
| `RECEIVED` | `status` | An ISO 20022 **instruction** was accepted. **Not settlement completion.** |
| `counts_as_completed` | `dim_status` | `0` for `RECEIVED`. The guard that stops instructions being counted as settled volume. |
| `accepted` | `disposition` | Became a canonical payment. |
| `quarantined` | `disposition` | Rejected with a specific reason; retained in full at bronze. |
| `duplicate-delivery` | `disposition` | Byte-identical redelivery of an already-seen event. Deduplicated. |
| `conflicting-delivery` | `disposition` | Same event identity, **different** payload hash. Two sources disagree; isolated rather than deduplicated. |

The four dispositions partition the batch: every message gets exactly one, and
the counts are asserted to sum to the number ingested.

---

## Quality provenance

| Field | Grain | Meaning |
|---|---|---|
| `defect_code` | defect | A class from the [taxonomy](02_DATA_PROFILING.md#the-defect-taxonomy) (`paytrace defects`). 40 classes: 37 rule-decidable, 3 statistical, 16 repairable. |
| `dimension` | defect | One of the six DAMA dimensions: completeness, uniqueness, validity, consistency, accuracy, timeliness. |
| `detector` | defect | `deterministic` (rule-decidable, scored on precision and recall) or `statistical` (batch-relative, scored on recall only). |
| `rule_id` | repair | `R01`–`R51`. See the [cleaning rule catalogue](03_DATA_CLEANING.md#what-the-repairs-actually-did). |
| `value_before`, `value_after` | repair | The exact strings, so any cleaned cell traces to its source. |
| `quarantine_reason` | message | Field-scoped reason, e.g. `timestamp:unparseable_timestamp`, not a generic "schema error". |

---

## Screening

| Field | Grain | Meaning |
|---|---|---|
| `screened_name` | candidate | The **comparison key** used, after normalisation and confusable folding. Not the stored record. |
| `matched_name`, `matched_entry_id` | candidate | The reference list name and its entry identifier. |
| `score` | candidate | `0`–`1`. `1.0` for exact, alias or folded equality; otherwise the similarity ratio. |
| `method` | candidate | `exact`, `alias`, `confusable` or `fuzzy`. `confusable` means the match appeared **only** after folding homoglyphs — an evasion signature. |
| `disposition` | candidate | Always `review`. Nothing is auto-cleared or auto-blocked. |
| `party_role` | candidate | `debtor` or `creditor`. |

---

## Risk and behavioural features

| Field | Grain | Rule |
|---|---|---|
| `payer_events_prior_1h`, `payer_events_prior_24h` | event | Count of the payer's **earlier** events in the window. Strictly past-exclusive: computed before the row is appended, so no row observes itself or any later row. |
| `payer_amount_prior_1h`, `payer_amount_prior_24h` | event | Same windows, summed amount. |
| `is_new_counterparty_pair` | event | First sighting of this debtor-creditor pair. |
| `is_round_amount` | event | Exact multiple of 1,000 with no fractional part. |
| `is_near_threshold` | event | In `[0.95 × ceiling, ceiling)`. Structuring signal. At or above the ceiling is **not** flagged. |
| `has_confusable_name` | party | The party's name mixes scripts using homoglyphs. |

None of these is an allegation, and none blocks a payment. They are triage
signals for human review, chosen to be explainable: a reviewer can argue with
"this amount is 4% below the transfer ceiling" and cannot act on "0.73".

See also: [point 7, schema design](07_SCHEMA_DESIGN.md) ·
[point 3, data cleaning](03_DATA_CLEANING.md) ·
[reconciliation methodology](RECONCILIATION_METHODOLOGY.md)
