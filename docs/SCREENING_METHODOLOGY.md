# Screening methodology

> **Scope.** This is a *candidate generator* feeding a human review queue. It is
> not a compliance decision engine. Nothing here blocks a payment, no output is
> a legal finding, and the reference list is synthetic and marked as such. A
> production workflow additionally requires official source versioning,
> contextual identifiers such as date of birth and registration number, a
> four-eyes review process, audit retention, and periodic calibration against
> labelled data.

What it does claim is that its **recall is measured rather than asserted**,
which is the part most naive implementations get wrong.

Implementation: `src/paytrace/screening.py`. Reference:
`data/reference/uk_sanctions_snapshot.synthetic.csv` (40 entries, 84 name
variants including aliases).

---

## Why recall is weighted above precision

In screening the two errors are not symmetric:

- a **false positive** costs a reviewer a few minutes;
- a **false negative** is a potential sanctions breach.

The default similarity threshold is therefore `0.86`, deliberately **below** the
value that maximises F1. `threshold_sweep()` publishes the whole trade-off curve
to `output/screening_threshold_sweep.json` so the choice is visible and arguable
rather than buried in a constant, and `F2` is reported alongside `F1` because F2
is the measure that reflects a recall-weighted preference.

This mirrors how the research community frames the problem. The 2026
*OpenSanctions Pairs* benchmark — 755,540 expert-labelled pairs over about a
million entities — states the rationale directly: in compliance screening,
missing a sanctioned entity is costlier than flagging a false match for human
review. That paper reports a rule-based baseline at 91.3% F1 against GPT-4o at
99.0%, which is also a useful calibration on what a string-similarity approach
like this one can and cannot achieve.

`test_default_threshold_favours_recall` asserts the threshold stays below 0.9 so
the preference cannot be quietly reversed.

---

## The comparison key

Each name is reduced to **two** normalised forms, and both are compared.

| Step | Transformation | Justified by |
|---|---|---|
| 1 | Unicode confusable folding (reduced TR39 skeleton) | Homoglyph evasion — see below |
| 2 | Lower-case | Case variance is not identity |
| 3 | Strip punctuation to spaces, collapse runs | `Northwind-Trading` and `Northwind Trading` are one counterparty |
| 4 | Strip trailing legal suffixes (`ltd`, `limited`, `plc`, `gmbh`, `holdings`, `group`, …) | `Northwind Trading Ltd` and `Northwind Trading` are one counterparty, and leaving the suffix depresses the similarity of a true match |

Step 4 is only safe when the suffix is spelled **correctly**, which produced a
real recall hole. `Veridian Marine Holdings` reduces to `veridian marine`, but a
corrupted `Veridian Marine Holings` does not reduce at all, so comparing the two
stripped forms scored **0.79** and missed a true match. The fix is to keep both
the suffix-stripped and the full form and score the better of the two:

```python
score = max(ratio(stripped_query, stripped_reference),
            ratio(full_query,     full_reference))
```

That raises the same pair to **0.98**. This asymmetry was found by measuring
recall against labelled truth, not by inspection, and
`test_corrupted_legal_suffix_still_matches` now guards it.

Step 4 also never empties a name: a company literally called "Holdings" keeps
its key (`test_suffix_stripping_never_empties_a_name`).

---

## Homoglyph evasion

Substituting Cyrillic `а` (U+0430) for Latin `a` in a party name is invisible to
a reviewer and scores **zero** on byte equality. The comparator therefore works
on a reduced Unicode TR39 skeleton that folds Cyrillic and Greek look-alikes to
their Latin equivalents.

The fold is applied **only in the comparator**. It is never written back to the
stored record, because folding homoglyphs inside an identifier would merge two
genuinely distinct parties. The cleaner detects the confusable, raises
`UNICODE_CONFUSABLE`, and leaves the value untouched — see
[point 3](03_DATA_CLEANING.md#2-unicode-confusables-are-detected-and-not-folded).

A match that appears **only** after folding is reported with
`method = "confusable"`, which is itself the interesting signal: an exact match
means a careless counterparty, a confusable match means a deliberate one. The
dashboard surfaces the method mix for exactly this reason.

---

## Blocking: why the naive comparison is not an option

Comparing every party against every list entry is
`O(parties × entries × aliases)` string similarities. At 24,000 parties against
a real list of about 90,000 entries that is over two billion comparisons per
batch.

The screener builds an **inverted character-trigram index** over the reference
list and only scores pairs sharing enough trigrams to have any chance of
clearing the threshold. The minimum overlap is 2 trigrams, and that number is
derived rather than tuned: a single character edit destroys at most three
trigrams, so requiring two shared trigrams **cannot** discard a pair that would
have matched. Recall is preserved by construction.

Both normalised forms are indexed and both are used as query keys, so the
suffix-corruption case above is still reachable through the index.

Measured on the default batch (1,858 parties against 84 name variants):

| | Pairs scored | Median time | Candidates |
|---|---:|---:|---:|
| With trigram blocking | 10,485 | 0.245 s | 13 |
| Without blocking (full cross product) | 156,072 | 2.303 s | 13 |
| **Effect** | **93.3% fewer pairs** | **9.4× faster** | **identical** |

The candidate counts are identical, and that is the point:
`test_blocking_does_not_change_the_result` asserts it element by element. If
blocking changed the output it would be a recall bug, not a speedup.

A second exactness-preserving optimisation sits inside the comparator.
`difflib`'s `real_quick_ratio()` (length-based) and `quick_ratio()`
(multiset-based) are both upper bounds on `ratio()`, so a bound below the
threshold proves the pair cannot match and the quadratic matching-block search
is skipped. Adding it cut total screening time by roughly a further 8×, and the
candidate set is unchanged by construction.

---

## Match methods

| Method | Condition | Score |
|---|---|---|
| `exact` | Normalised primary name equal, no folding needed | 1.0 |
| `alias` | Normalised alias equal | 1.0 |
| `confusable` | Equal **only** after folding homoglyphs | 1.0 |
| `fuzzy` | `SequenceMatcher` ratio ≥ threshold on either normalised form | the ratio |

On a score tie the **strongest evidence** wins, ranked
`exact < alias < confusable < fuzzy`. This matters because legal-suffix
stripping can make an alias key identical to the primary name key, and "exact"
is the more informative label for a reviewer. Candidates are also iterated in
sorted order so the reported method on a tie is identical on every run — an
earlier version iterated a set, which made the output non-reproducible.
`test_results_are_deterministic_across_runs` guards it.

Every candidate's disposition is `review`. Nothing is auto-cleared and nothing
is auto-blocked.

---

## Measured recall and precision

Scored blind against the generator's ground truth, which plants listed parties
in four evasion variants that the screener never sees labelled.

| Variant | Planted | Recalled | Recall |
|---|---:|---:|---:|
| `exact` | 3 | 3 | 1.00 |
| `alias` | 6 | 6 | 1.00 |
| `typo` (one character deleted) | 1 | 1 | 1.00 |
| `homoglyph` (Cyrillic substitution) | 3 | 3 | **1.00** |
| **total** | **13** | **13** | **1.00** |

Method mix of the 13 candidates raised: 7 `exact`, 2 `alias`, 3 `confusable`,
1 `fuzzy`.

On the precision side, **zero** payments were flagged without a planted match
on this batch. Separately, `test_legitimate_names_raise_no_candidates` screens
all 20 generated merchant and corporate names against the reference and requires
zero candidates, so the ordinary population is not being swept up.

The headline number is the homoglyph row. Byte comparison scores 0.00 on it.

### Honest caveats on these figures

- The planted variants are generated by a known set of corruptions, so this
  measures recall against *those* evasion techniques, not against an adversary.
  Transliteration across scripts, word reordering, initialisation and
  deliberately spaced-out spellings are not covered.
- The reference list is 40 synthetic entries. Real lists are three orders of
  magnitude larger, and false-positive rates rise with list size.
- Thirteen planted matches is a small sample. A single miss would move recall to
  0.92, so these figures should be read as "no observed failures at this scale"
  rather than as a precise rate. Zero false positives on roughly 1,860 screened
  parties is likewise an upper bound on precision at this list size, not a rate
  that would survive a list three orders of magnitude larger.
- `test_screening_recalls_every_planted_party` runs this across three seeds, and
  skips rather than passes when a batch happens to contain no surviving plants.

---

## Using a real reference list

The checked-in snapshot is synthetic. For a real run:

1. Download the current list from the official publication.
2. Record the download URL, timestamp and SHA-256 of the file.
3. Adapt the parser to the published data dictionary — real lists carry
   programme, listing date, date of birth, nationality and registration
   identifiers, all of which should be used to *reduce* false positives rather
   than matching on name alone.
4. Re-run the threshold sweep against labelled data and re-tune the threshold
   for the new list size.

`load_sanctions_csv()` deliberately records nothing about provenance itself —
provenance belongs with the artefact, in `data/reference/README.md`, not in the
parser.

## Sources

- [OpenSanctions Pairs: Large-Scale Entity Matching with LLMs](https://arxiv.org/abs/2603.11051) — benchmark scale, baseline F1 figures, and the recall-over-precision rationale
- [OpenSanctions Pairs dataset card](https://huggingface.co/datasets/sanctions-er-anon/opensanctions_pairs) — licensing and the explicit warning against use for real screening without human review
- [Operational validation of the OpenSanctions screening stack](https://github.com/karol-duda/sanctions-screening-validation) — practitioner notes on benchmark artefacts from pre-consolidated alias lists (secondary, unreviewed)

See also: [point 3, data cleaning](03_DATA_CLEANING.md) ·
[quality benchmark](QUALITY_BENCHMARK.md) ·
[reference data provenance](../data/reference/README.md)
