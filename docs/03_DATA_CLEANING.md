# 3. Data cleaning

> **Mandatory workflow point 3.** Show what was wrong with the original data and
> what improved after cleaning.

The machine-readable answer is regenerated on every run into
`output/cleaning_report.json`, with before, repaired and after sections plus a
worked example per rule. This document explains the principle, shows the
measured before/after, and defends the rules that are deliberately *not*
applied.

---

## The principle

> **A repair is applied only when it is information-preserving. Everything else
> is quarantined with a reason.**

Stripping a thousands separator from `1,250.50` cannot change the value.
Imputing a missing amount can. The first is a rule; the second is a
fabrication. In payments a wrong value is more expensive than a missing one,
because a missing value stops a process and a wrong value silently completes
it.

Every repair records its rule id, field, defect code, before value, after value
and a note, so any cell in the cleaned output traces back to its source. The
provenance is persisted to `bronze_applied_repair` and surfaced in
`gold_repair_summary`.

Cleaning runs **before** validation. That ordering is load-bearing: validating
first reports formatting variance as schema failure. On the measured batch that
would have inflated the quarantine rate from 6.7% to roughly 18%, by rejecting
121 recoverable records.

---

## Measured before and after

Default batch, `--count 1000 --seed 20261101`, 1,055 messages. Regenerate with
`paytrace run-all`.

| | Before cleaning | After cleaning |
|---|---:|---:|
| Messages ingested | 1,055 | 1,055 |
| Records with at least one detected defect | 246 | — |
| Defect instances detected | 315 | — |
| Records repaired | — | **121** |
| Repairs applied | — | **176** |
| Records accepted as canonical payments | — | **929** (88.1%) |
| Records quarantined as unrecoverable | — | **71** (6.7%) |
| Exact redeliveries deduplicated | — | **40** |
| Conflicting redeliveries isolated | — | **15** |

Reading that honestly: of the 246 records carrying a defect, **121 were fully
recovered** by deterministic repair and became payments. 71 could not be
recovered and were quarantined with a specific reason. The remaining difference
is redeliveries, which carry a uniqueness defect rather than a field defect.

### What the repairs actually did

| Rule | Defect repaired | Repairs | What changed |
|---|---|---:|---|
| `R41` | `TIMESTAMP_NAIVE_LOCAL` | 34 | Naive timestamp interpreted at the pinned +05:30 source offset and converted to UTC |
| `R40` | `TIMESTAMP_ALT_FORMAT` | 27 | `dd/mm/yyyy`, `dd-mm-yyyy`, `dd Mon yyyy` and epoch seconds parsed |
| `R10` | `CURRENCY_CASE` | 20 | `inr` / `Inr` upper-cased to `INR` |
| `R12` | `STATUS_SYNONYM` | 20 | `success`, `SUCCESSFUL`, `COMPLETED`, `settled`, `FAILURE`, `REFUNDED` mapped to the four canonical states |
| `R42` | `TIMESTAMP_AMBIGUOUS_ORDER` | 12 | Day-first resolution applied and flagged for review |
| `R51` | `NAME_CASE_ANOMALY` | 11 | All-caps party names title-cased |
| `R50` | `VPA_MIXED_CASE` | 9 | Virtual payment addresses lower-cased |
| `R21` | `AMOUNT_CURRENCY_SYMBOL` | 7 | `₹125.50`, `INR 125.50`, `125.50 INR` reduced to the number |
| `R20` | `AMOUNT_THOUSANDS_SEPARATOR` | 7 | `1,250.50` → `1250.50` |
| `R03` | `UNICODE_NON_NFC` | 7 | Decomposed Unicode composed to NFC |
| `R11` | `CURRENCY_ALIAS` | 6 | `Rs`, `Rs.`, `INR.`, `₹` mapped to `INR` |
| `R01` | `WHITESPACE_PADDING` | 5 | Leading and trailing whitespace trimmed |
| `R22` | `AMOUNT_EUROPEAN_DECIMAL` | 5 | `1.250,50` → `1250.50`, only where the grouping is unambiguous |
| `R02` | `INTERNAL_WHITESPACE_RUN` | 4 | Repeated internal spaces collapsed |
| `R23` | `AMOUNT_SCIENTIFIC_NOTATION` | 2 | `1.2550E+2` expanded to `125.50` |

Counts vary a little with the seed; the generated report always carries the
current run's figures.

### What remained unrecoverable, and why

| Residual defect | Records | Why no repair exists |
|---|---:|---|
| `MISSING_REQUIRED_FIELD` | 10 | No defensible default for amount, currency, party or timestamp |
| `AMOUNT_NON_NUMERIC` | 8 | Every supported numeric format was already tried |
| `TIMESTAMP_UNPARSEABLE` | 6 | Substituting ingest time would move the payment into the wrong reporting period and the wrong velocity window |
| `AMOUNT_NEGATIVE` | 5 | Reversals are a `REVERSED` status, never a sign flip; sign-encoded reversals corrupt every `SUM()` downstream |
| `AMOUNT_ZERO` | 5 | A zero-value transfer is an upstream default-value bug, and accepting it adds a payment that never happened |
| `CURRENCY_UNKNOWN` | 5 | `ZZZ` is well-formed and still invalid. Guessing which real currency was meant attaches a wrong unit to a real amount |
| `NULL_VALUE` | 5 | An explicit null is an assertion of absence and is preserved as one |
| `AMOUNT_SUBUNIT_OVERFLOW` | 4 | Rounding money during ingest changes the obligation; the scheme must resolve it |
| `CURRENCY_MALFORMED` | 4 | Case and alias rules already ran |
| `EMPTY_STRING` | 4 | Blank is indistinguishable from unknown |
| `VPA_MALFORMED` | 4 | A repaired account identifier may address a **different person** — the one field where a plausible guess is the most dangerous outcome |
| `MALFORMED_PAYLOAD` | 3 | Parse failure leaves no trustworthy field to repair from |
| `UNKNOWN_FIELD` | 3 | See below |
| `STATUS_UNKNOWN` | 2 | Guessing a lifecycle state misstates settlement |
| `TIMESTAMP_STALE` | 2 | Usually a replay of an archived file or an epoch-zero default |
| `TRUNCATED_PAYLOAD` | 1 | Reconstruction would invent a payment |
| `TIMESTAMP_FUTURE` | 1 | A future-dated payment cannot have occurred |

A record can be repaired on one field and quarantined on another. That is
intended: partial repair never promotes an invalid record.
`test_repaired_records_are_never_promoted_over_a_real_defect` asserts it, and
`output/cleaning_report.json` reports
`records_repaired_but_still_quarantined` explicitly.

---

## Four decisions that are easy to get wrong

### 1. An unmodelled field is a contract breach, not noise

`UNKNOWN_FIELD` quarantines the record rather than dropping the field. The
contract is closed-world (`extra="forbid"` on `UpiEvent`). Dropping an
unmodelled field in a payment message can discard a mandate reference or a fee,
and the sender is the thing that needs fixing — not the data. The permissive
alternative is one line of code and makes the error class invisible forever.

### 2. Unicode confusables are detected and **not** folded

Substituting Cyrillic `а` (U+0430) for Latin `a` in a party name is a real
sanctions-evasion technique. It defeats byte comparison completely and is
invisible to a human reviewer.

The temptation is to fold it during cleaning. That would be wrong: folding
homoglyphs inside an identifier merges two genuinely distinct parties, which is
its own failure mode. So the cleaner **detects** it, raises
`UNICODE_CONFUSABLE`, sets a `confusable_party_name` flag, and leaves the
stored value exactly as it arrived. The fold is applied only inside the
screening comparator, where a false merge costs a reviewer's time and a missed
merge is a sanctions breach — an asymmetry that justifies different behaviour
in the two places.

`test_confusable_is_detected_but_not_repaired` asserts that the homoglyph is
still present in the cleaned record, and
`test_homoglyph_evasion_is_recalled` asserts screening still catches it.

### 3. The naive-timestamp assumption is the highest risk in the cleaner, so it is labelled as such

`R41` interprets a timestamp with no UTC offset at +05:30. That is an
*assumption*, not a derivation. It is:

- declared once in `clock.SOURCE_UTC_OFFSET` rather than scattered;
- recorded in every affected repair's note, so a reviewer sees which rows depend
  on it;
- correct for this rail specifically — India observes no daylight saving, so a
  fixed offset is exactly right here and would **not** be for a UK rail.

34 records on the measured batch depend on it. If the assumption is wrong, those
34 rows are wrong by 5.5 hours, and the provenance says precisely which ones.

### 4. Ambiguous dates are resolved *and* flagged

`05/06/2026` is 5 June under day-first and 6 May under month-first. The cleaner
pins day-first to the source locale, records `R42`, and raises
`TIMESTAMP_AMBIGUOUS_ORDER` so the row is reviewable. A silent month-first
reading moves a payment by up to eleven months, and the failure would be
invisible because both readings produce a valid date.

Only slash and dash dates whose first two components are *both* ≤ 12 are
ambiguous; `20/10/2026` is not, and is not flagged.

---

## Repairs that look safe and are not

| Tempting repair | Why it is refused |
|---|---|
| Impute a missing amount from the payer's average | Invents a payment value. Every downstream total becomes fiction. |
| Default a missing timestamp to ingest time | Moves the event into the wrong day, the wrong reporting period and the wrong velocity window — and looks perfectly plausible. |
| Coerce an unknown status to `PENDING` | Misstates settlement. `PENDING` is a claim about the rail, not a placeholder. |
| Round `125.5001` to `125.50` | Changes the obligation by a fraction of a unit, a million times. |
| Fix `payer1@@okaxis` to `payer1@okaxis` | May address a different account holder. |
| Treat `-50.00` as a reversal | Conflates sign with lifecycle state and breaks every aggregate. |
| Map `ZZZ` to the batch's dominant currency | Attaches a wrong unit to a real amount. |
| Drop an unmodelled field | Discards a possible mandate or fee silently. |

Each of these is a one-line change that would raise the acceptance rate and
lower the quality of the warehouse. The acceptance rate is not the objective.

---

## How the cleaning claims are verified

Three independent layers, because "the cleaner works" is otherwise unfalsifiable.

1. **Rule-level unit tests** — `tests/test_cleaning.py` covers every repair rule
   (fires, produces the right value, records provenance) and every
   non-repairable class (quarantines rather than guessing). The sub-unit rule is
   tested against JPY (0 places) and KWD (3 places) to prove it follows the
   currency rather than a hard-coded two.
2. **Order-of-operations test** — `test_cleaning_runs_before_validation` feeds a
   record that is messy on five fields at once and requires acceptance with the
   exact expected values.
3. **Blind scoring against ground truth** — the generator injected a labelled
   defect set the cleaner never sees. On the measured batch, deterministic
   detection scores **precision 1.0, recall 1.0, F1 1.0** with zero false
   positives and zero false negatives, and every message reaches its expected
   disposition. See [the quality benchmark](QUALITY_BENCHMARK.md).

The third is the one that matters. The first two prove the rules do what their
author intended; only the third proves the author did not miss a case.

See also: [point 2, data profiling](02_DATA_PROFILING.md) ·
[quality benchmark](QUALITY_BENCHMARK.md) ·
[data quality report](DATA_QUALITY_REPORT.md)
