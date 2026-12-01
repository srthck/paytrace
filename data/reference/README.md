# Reference data

Both files in this folder are **pinned**: their values are fixed so that a
published figure can be re-derived later. Neither is live data, and both are
labelled as such in the code that reads them.

## `uk_sanctions_snapshot.synthetic.csv`

A **synthetic** fixture shaped like a versioned sanctions reference file: 40
entries, 84 name variants including aliases, with `entry_id`, `name`, `aliases`,
`country` and `programme` columns. Every name is invented.

> This is **not** an official UK Sanctions List download and must never be used
> for a real screening decision.

Four entries are deliberately reachable from the generator, because planted
matches are what make screening recall measurable:
`UKSL-SYN-002` Northwind Trading, `UKSL-SYN-005` Veridian Marine Holdings,
`UKSL-SYN-009` Orlov Petrochemical Group, `UKSL-SYN-014` Zarema Maritime Bureau.
The remaining 36 are decoys, chosen to sit far enough from the generated
merchant and corporate names that they do not produce false matches —
`test_legitimate_names_raise_no_candidates` asserts exactly that.

### Replacing it with a real list

1. Download the current list from the official UK Government publication.
2. **Record the provenance here**, in this file: source URL, download timestamp
   and SHA-256 of the downloaded artefact. Provenance belongs with the artefact,
   which is why `load_sanctions_csv()` deliberately records none of it itself.
3. Adapt the parser to the published data dictionary. Real lists carry
   programme, listing date, date of birth, nationality and registration
   identifiers — use them to **reduce** false positives rather than matching on
   name alone.
4. Re-run the threshold sweep against labelled data and re-tune, because
   false-positive rates rise with list size and the current threshold was
   calibrated against 40 entries.

See [screening methodology](../../docs/SCREENING_METHODOLOGY.md).

## `fx_rates.pinned.csv`

Illustrative conversion rates to GBP for the 14 currencies in the ISO 4217
allowlist, each carrying `rate_as_of` and `rate_source_class`
(`pinned-illustrative`).

These are **not market rates**. They are pinned so that
`fact_payment_event.amount_reporting_gbp` is reproducible: the same batch must
produce the same cross-currency figure on any day, which live FX would make
impossible. The value is comparable across rows within a batch and is **not a
valuation**. Both the transformation provenance and the dashboard say so
wherever the column appears.

The `minor_units` exponent per currency lives in code
(`cleaning.CURRENCY_MINOR_UNITS`) rather than here, because it is a property of
the currency standard rather than of this snapshot — and it matters: JPY has 0
decimal places and KWD has 3, so "multiply by 100" is wrong for both.

See [4. Data transformation](../../docs/04_DATA_TRANSFORMATION.md).
