# Power BI notes

The dashboard design, the measures, the KPI rules and the honest status of the
`.pbix` are in **[8. BI dashboard](08_BI_DASHBOARD.md)**:

- [The Power BI path](08_BI_DASHBOARD.md#the-power-bi-path) — views to import, relationships, DAX measures
- [Four rules that carry over](08_BI_DASHBOARD.md#measures)
- [Measures that cannot honestly be built](08_BI_DASHBOARD.md#measures-that-cannot-honestly-be-built)
- [Status of the .pbix](08_BI_DASHBOARD.md#status-of-the-pbix)

## Quick reference

Connect by DirectQuery to the gold views. They are the semantic layer, so
nothing needs re-implementing in DAX beyond the measures listed in point 8.

Verification queries: `sql/004_dashboard_verification.sql`. Run them and compare
against the dashboard before presenting; the numbers must match
`output/pipeline_report.json` for the same input.

Label every visual as synthetic demonstration data.

**Four rules that produce confidently wrong reports if broken:** apply a
currency slicer before any value measure; take distinct payments from
`silver.payment` and never from the event table; count completed as `SUCCESS`
only, because `RECEIVED` is an instruction; and count conflicting deliveries
separately from exact duplicates.

A zero-install, seven-page HTML dashboard generated from the same views is at
`output/dashboard/index.html` after `paytrace run-all`.
