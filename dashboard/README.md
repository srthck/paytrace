# Dashboard

The working dashboard is **generated**, not stored here:

```powershell
paytrace run-all
start output\dashboard\index.html
```

Seven pages, inline SVG, no CDN, no framework, light and dark themes, works from
the filesystem. Design, presentation rules and tests:
[8. BI dashboard](../docs/08_BI_DASHBOARD.md).

Start on the **Quality scorecard** page. It reports how much the other six pages
can be trusted, which is not something most dashboards can do.

## Power BI

This folder is where a `.pbix` belongs if you build one. The views to import,
the relationships, the DAX measures and the four KPI rules that must not be
broken are in
[the Power BI path](../docs/08_BI_DASHBOARD.md#the-power-bi-path), with a quick
reference in [powerbi.md](../docs/powerbi.md).

Verification queries: `sql/004_dashboard_verification.sql`. Run them and compare
against the dashboard before presenting — the numbers must match
`output/pipeline_report.json` for the same input.

**Status: no `.pbix` is claimed.** Power BI Desktop was unavailable in the
environment where this project was built, so the artefact does not exist rather
than existing unverified. The generated HTML dashboard covers the same
seven-page design and is tested.

Label every visual as synthetic demonstration data.
