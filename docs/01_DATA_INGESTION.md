# 1. Data ingestion

> **Mandatory workflow point 1.** Ingest data from a scripted or defined source.

## What the source is

Two message formats arrive in one directory, because a payment data platform
that only handles one format has avoided the actual problem:

| Rail | Format | Shape | Source file |
|---|---|---|---|
| `UPI` | JSON, one message per file | UPI-shaped retail push payment with a terminal status | `data/generated/upi-*.json` |
| `ISO20022` | XML, one message per file | `pacs.008`-shaped interbank credit transfer **instruction** | `data/generated/iso-*.xml` |
| redeliveries | either | byte-identical replays and same-identity-different-payload conflicts | `data/generated/zz-redelivery-*` |

The source is **scripted**: `src/paytrace/generators.py` emits it from a seed,
so the same input can be reproduced on any machine
(`paytrace generate --count 1000 --seed 20261101`). A small hand-written
fixture batch lives in `data/samples/` for the fast tests.

Everything is synthetic. No real payment, party or sanctions data appears
anywhere in this repository.

### Why ISO 20022 and why now

The ISO 20022 rail is not decoration. Swift's CBPR+ coexistence period for
cross-border payments **ended on 22 November 2025**, with Swift reporting
roughly 97% adoption of ISO 20022 for payment instructions after the migration
weekend; several legacy MT message types are now rejected outright and others
run through chargeable contingency processing. A payment data pipeline written
after that date that cannot read a `pacs.008` is modelling a world that no
longer exists. The next CBPR+ release in November 2026 tightens structured
address requirements further.

The other rail is sized by the opposite kind of pressure: UPI processed about
**24.07 billion transactions in September 2026** (roughly 24.5 billion at
August's peak), with average daily volume crossing 800 million for the first
time. That is the volume regime the retail side of this model is shaped by, and
it is why [point 10](10_DISTRIBUTED_PROCESSING.md) treats the scaling question
as a measurement rather than a formality.

Both of those are *context* for the design. They are not claims about this
repository: the XSD here is a deliberately constrained demonstration profile,
not a CBPR+ conformance artefact, and nothing in this project has been near a
real rail.

## What ingestion does, and what it refuses to do

`src/paytrace/ingestion.py` does exactly three things:

1. Reads the bytes **exactly as they arrived**.
2. Fingerprints them with SHA-256 **before anything can mutate them**.
3. Attempts a *lenient* parse, so a malformed record becomes data the profiler
   can count rather than an exception that stops the batch.

It performs no validation, no cleaning and no rejection. That separation is what
makes the raw layer replayable: every later stage is a pure function of these
bytes, so a bug fixed in the cleaner can be re-run over the original batch
without re-fetching anything.

### Three decisions worth defending

**The hash is taken on arrival, not after parsing.** The payload hash is the
identity used for duplicate detection and for the bronze uniqueness constraint.
Hashing a re-serialised record would make two byte-different messages collide,
which would hide a genuine source disagreement — exactly the
`DUPLICATE_CONFLICT` case the pipeline exists to surface. Re-serialisation also
normalises key order, so it would silently merge messages the sender considered
distinct.

**Read order is lexicographic, and that is a semantic choice.** For a
file-based source, filename order stands in for arrival order, and a redelivery
arrives *after* its original. The generator therefore names replays with a
`zz-redelivery-` prefix so they always sort last. This is not cosmetic: an
earlier version named them `upi-0000156-r0000.json`, which sorts *before*
`upi-0000156.json` because `-` precedes `.` in ASCII. The pipeline then accepted
the replay and classified the original as the duplicate — correct first-seen
logic, inverted result. `test_redeliveries_sort_after_their_originals` now
guards it.

**The ground-truth manifest is never ingested.** `_manifest.json` sits beside
the batch and is in `RESERVED_NAMES`, so it cannot be read as a payment message.
`test_manifest_is_never_ingested_as_a_payment` asserts this. If it leaked into
the batch it would both corrupt the counts and let the pipeline see its own
answer key.

## The batch fingerprint

```python
batch_fingerprint = sha256("".join(sorted(per_message_hashes)))
```

Hashing the *sorted* per-message hashes makes the fingerprint identify the
**content** of a batch independently of the order it was read in. Two runs that
agree on this value provably ingested identical bytes. It is recorded in
`output/lineage.json` and shown on the dashboard, and it is what turns
"reproducible" from a claim into something a reader can check.

## Bounded work per message

`MAX_PAYLOAD_BYTES` is 5 MiB, checked **before** parsing, and oversized
payloads are rejected as `PAYLOAD_TOO_LARGE`. This is a denial-of-service
control rather than a quality rule: an unbounded parse on attacker-controlled
input is an availability bug. The XML parser additionally disables entity
resolution, DTD loading, network access and huge-tree expansion — see
[architecture](09_ARCHITECTURE.md) for the full security posture and the tests
that exercise it.

## Measured inventory

`source_inventory()` describes what actually arrived, and the figures below come
from `output/pipeline_report.json` for the default batch
(`--count 1000 --seed 20261101`):

| Property | Value |
|---|---|
| Files discovered | 1,055 |
| UPI JSON messages | 942 |
| ISO 20022 XML messages | 113 |
| Total bytes | 305,421 |
| Mean message size | ~290 bytes |
| Ingestion order | lexicographic by filename, for reproducibility |
| Hash algorithm | SHA-256 over the arrival bytes, before any parsing |

The file count exceeds `--count 1000` because redeliveries are additional
physical deliveries of existing logical payments: 40 exact replays and 15
conflicting replays on top of the 1,000 primary messages.

## Evidence

| Claim | How to check |
|---|---|
| The source is reproducible from a seed | `test_same_seed_produces_byte_identical_output` |
| Different seeds give different batches | `test_different_seeds_produce_different_batches` |
| The fingerprint is stable across runs | `test_batch_fingerprint_is_stable_across_runs` |
| The manifest is never ingested | `test_manifest_is_never_ingested_as_a_payment` |
| Replays sort after their originals | `test_redeliveries_sort_after_their_originals` |
| Oversized payloads are refused pre-parse | `test_oversized_payload_is_quarantined` |

## Sources for the context figures

- Swift, [end of the ISO 20022 coexistence period](https://www.swift.com/standards/iso-20022/iso-20022-faqs/implementation) and [ISO 20022 for financial institutions: navigating the end of coexistence](https://www.swift.com/sites/default/files/files/swift-iso-20022-end-of-coexistence-guide.pdf)
- [SWIFT CBPR+ coexistence ends: 97% of payment instructions now ISO 20022](https://clearingpost.com/insights/swift-iso20022-coexistence-ends-november-2025/) (secondary coverage)
- [UPI transaction volume, September 2026](https://startuptalky.com/upi-transactions-september-2026/) and [August 2026 record](https://www.business-standard.com/finance/news/upi-transactions-august-2026-record-volume-npci-126090100506_1.html) (secondary coverage of NPCI releases; verify against NPCI's own statistics before citing exact figures)

See also: [point 2, data profiling](02_DATA_PROFILING.md) ·
[architecture](09_ARCHITECTURE.md)
