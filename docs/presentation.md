# Presentation and viva guide

Written for: the person presenting this project and answering questions on it.

## The one-sentence version

> Most data pipelines *assert* their data quality. PayTrace *measures* it — a
> seeded fault injector writes a ground-truth manifest the pipeline never sees,
> so every quality number is a blind score rather than a claim.

If you only get one sentence, use that one. Everything else is support.

## Ten-minute structure

| Min | Section | The point to land |
|---:|---|---|
| 0-1 | **The problem with quality claims** | Every student pipeline says "data cleaned successfully". None of them can tell you what they missed. That is the gap. |
| 1-2 | **Live run** | `paytrace run-all` — all ten mandatory stages, one command, no services. Let it finish on screen; it takes seconds. |
| 2-4 | **The scorecard page** | Open the dashboard on *Quality scorecard* first, not the overview. Precision 1.0, recall 1.0, zero false positives, zero false negatives across every rule-decidable defect class present, disposition accuracy 1.0 — all scored against truth the pipeline cannot read. |
| 4-5 | **How the measurement works** | One diagram: the manifest reaches the evaluator and nothing else. Show `RESERVED_NAMES` and the test that asserts it. |
| 5-6 | **Cleaning, with the refusals** | 176 repairs on 121 records. Then the more interesting half: the repairs deliberately *not* implemented, and why imputing a missing amount is worse than quarantining. |
| 6-7 | **The homoglyph case** | Cyrillic "а" in a party name. Byte comparison scores zero; measured recall is 1.00. Detected but never folded in the stored record, and why those are different decisions. |
| 7-8 | **Storage and schema** | Money stored twice — exact `TEXT` and exact `INTEGER` minor units — because SQLite has no decimal type. Show the constraint test that fires. |
| 8-9 | **The COST answer** | Point 10 is answered with a measurement: no process-pool configuration beat a single thread. Quote the HotOS paper. |
| 9-10 | **Limits** | Volunteer the shared-blind-spot limitation before anyone asks. It is the strongest thing you can say. |

Rehearse the ending. "Here is what this measurement cannot tell you" is the
line that distinguishes a good project from a defensive one.

## Slide-ready outline

Use this as the content for a 10–12 minute presentation; keep the dashboard
open for the live demonstration rather than filling slides with screenshots.

1. **PayTrace Global — measured data quality**  
   End-to-end data engineering for synthetic UPI-shaped JSON and ISO 20022
   `pacs.008`-shaped payment messages.
2. **The problem**  
   Inconsistent, incomplete, duplicate, or invalid payment messages make
   operational reporting unreliable. The business needs to know what to repair,
   quarantine, review, and trust.
3. **Dataset and scope**  
   1,000 seeded primary messages plus 55 replay/conflict deliveries; synthetic
   data, generated defects, and an isolated ground-truth manifest. No real
   customer data or certified ISO profile.
4. **Architecture and flow**  
   Source → ingest/profile → clean/validate → transform → SQLite warehouse →
   gold views → seven-page HTML dashboard. The evaluator alone reads ground
   truth. Use [09_ARCHITECTURE.md](09_ARCHITECTURE.md) for the diagram.
5. **Quality assessment**  
   Show missingness, duplicates, outliers, and format families; report the six
   quality dimensions separately. Emphasise that profiling happens before
   cleaning.
6. **Cleaning and disposition**  
   176 repairs across 121 records; 71 quarantined, 40 exact replays, and 15
   conflicts. Repairs are traceable; unsafe guesses are refused.
7. **Transformation and storage**  
   Explain canonical payments, event/fact tables, idempotent replay, and exact
   minor-unit money storage. SQLite makes the demonstration easy to reproduce.
8. **Dashboard and measured result**  
   Demo the executive page and quality scorecard. Detection is exact against
   the specified injected taxonomy; outlier recall is 0.857. These are not
   real-world quality guarantees.
9. **Why no Spark?**  
   The measured process-pool configurations were slower than one thread and
   throughput remained roughly linear over the tested batch sizes. Name the
   volume/freshness conditions that would change this decision.
10. **Limits and conclusion**  
    Synthetic data, authored taxonomy, partial screening variants, no live
    PostgreSQL verification, and no `.pbix`. Confirm instructor acceptance of
    synthetic data; close with the next evidence to collect.

## Claims you can defend completely

Each of these is backed by a named test or a generated artefact.

| Claim | Evidence |
|---|---|
| Deterministic defect detection is exact | `test_deterministic_detection_is_exact`, three seeds |
| Every message reaches its expected disposition | `test_every_message_reaches_its_expected_disposition` |
| Homoglyph evasion is recalled | `test_homoglyph_evasion_is_recalled` |
| Ground truth never claims an absent defect | `test_every_labelled_defect_is_actually_present` |
| Replay changes nothing | `verify_idempotency()` runs on every `run-all` |
| Money is exact through SQLite | `test_money_round_trips_through_sqlite_exactly` |
| SQL and Python agree on reconciliation | `test_sql_reconciliation_matches_the_python_report` |
| Features cannot see the future | `test_velocity_window_is_strictly_past_exclusive` |
| Blocking does not change results | `test_blocking_does_not_change_the_result` |
| The dashboard works offline | `test_dashboard_has_no_external_resources` |
| The XML parser resists XXE and billion-laughs | `test_external_entity_expansion_is_refused`, `test_billion_laughs_is_refused` |

## Claims you must *not* make

Saying any of these turns a strong project into an overclaim:

- "ISO 20022 compliant" — the XSD is a demonstration profile, not a certified one
- "Production-ready" — no encryption, key management, auth or connectivity
- "Sanctions screening" without "candidate generation for human review"
- "100% data quality" — the score is against 44 *known* classes
- Any throughput figure as a capacity claim — single machine, batch, synthetic
- "The dashboard shows total transaction value" without naming the currency

## Likely questions, and honest answers

**"Isn't 100% precision and recall suspicious?"**
Yes, and it should be read narrowly. These are *rule-decidable* classes — the
detector is a rule, not an estimator, so exact agreement is the correct target
and anything less is a bug. The statistical classes tell a different story:
outlier recall was 0.857. And the deeper limit is that both the injector and the
detector were written by the same person, so a defect neither models is absent
from both. Two tests rule out mislabelling; nothing rules out a shared blind
spot. That is why [limitations](LIMITATIONS_AND_FUTURE_WORK.md) lists "profile a
real feed" as future work item 5.

**"Why not Kafka and Spark?"**
Because the measurement says no. Point 10 runs the COST experiment from
McSherry et al. (HotOS XV, 2015): no process-pool configuration beat a single
thread on this workload. A cluster adds serialisation, network transfer and
scheduling on top of that, so its crossover is strictly worse. The doc also
states the conditions under which the answer flips.

**"Why two databases?"**
PostgreSQL is the production target — right type system, real concurrency.
SQLite is the reproducibility target, so a reader with no credentials can verify
the quality scores themselves. The cost is two dialects, paid down by a test
that requires both derivations of the reconciliation to agree.

**"Your quarantine rate is 6.7%. Isn't that high?"**
It is the correct rate for a batch with an 18% injected fault rate, and it is
*low* relative to the naive alternative: validating before cleaning would have
rejected those 121 recoverable records too, giving roughly 18%. The acceptance
rate is not the objective — a wrong value is more expensive than a missing one.

**"Why is the ISO success count zero?"**
Because a `pacs.008` is an instruction, not a settlement confirmation. The only
lifecycle state it evidences is `RECEIVED`, and `counts_as_completed` is `0` for
that state. Counting those 91 as completed would overstate settled volume by the
entire ISO rail. It is the single most important column in the model.

**"Isn't the synthetic data a weakness?"**
It is a limitation and also what makes the project work. Ground truth is only
available because the defects were injected deliberately. With real data you get
realism and lose the ability to measure recall at all. The honest position is
that this measures detector behaviour against a specified taxonomy, and
extending the taxonomy from a real feed is the top-ranked piece of future work.

**"What would you do differently?"**
Build the ground-truth harness first. Several bugs — the duplicate/original
inversion, the uniqueness dimension reading 100% on a batch full of duplicates,
the XSD crash reachable from untrusted input — were found *by* the measurement
and would have shipped silently without it.

## Things worth showing on screen

1. The disposition confusion matrix — a 4×4 grid with a clean diagonal is
   instantly legible.
2. The Benford panel — observed versus expected first-digit distribution, with
   the chi-square caveat printed on it.
3. `paytrace defects` — the 40-class taxonomy generated from code, so the docs
   cannot drift from it.
4. `output/cleaning_report.json` — the before/after block with a worked example
   per rule.
5. The screening method mix — three `confusable` matches is the homoglyph story
   in one number.

## AI-use disclosure

Adapt to your institution's actual policy:

> AI assistance was used for code review, documentation drafting, test-case
> ideation and implementation support. I reviewed, tested and take
> responsibility for the final code, data model, analytical definitions,
> limitations and submitted results. No confidential or real customer or payment
> data was provided to the tool.

See also: [evidence map](00_EVIDENCE_MAP.md) ·
[quality benchmark](QUALITY_BENCHMARK.md) ·
[limitations](LIMITATIONS_AND_FUTURE_WORK.md)
