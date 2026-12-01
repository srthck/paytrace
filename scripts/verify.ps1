# Reproducible local verification.
#
# Runs every check this project claims, in the order a reviewer would want them:
# tests first, then a compile check, then the full ten-stage pipeline, then the
# performance suite. PostgreSQL integration runs only when an authorised test
# database is configured, and a skip is reported as a skip.

$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $true

function Step($name) {
    Write-Host ""
    Write-Host "=== $name ===" -ForegroundColor Cyan
}

Step "Unit and integration tests"
py -m pytest -q

Step "Compilation"
py -m compileall -q src tests scripts

Step "Sample batch (hand-written fixtures)"
py -m paytrace.pipeline `
  --input data/samples `
  --output output/sample_report.json `
  --sanctions-csv data/reference/uk_sanctions_snapshot.synthetic.csv `
  --profile

Step "Full ten-stage run with measured quality scorecard"
py -m paytrace.cli run-all --count 1000 --seed 20261101

Step "Performance, COST and blocking experiments"
py scripts/benchmark.py --repeats 5 --sizes 1000 4000

Step "Defect taxonomy"
py -m paytrace.defects

Step "PostgreSQL integration"
if ($env:PAYTRACE_POSTGRES_TEST_URL) {
    py -m pytest tests/test_postgres_integration.py -q
} else {
    Write-Host "SKIPPED: PAYTRACE_POSTGRES_TEST_URL is not set." -ForegroundColor Yellow
    Write-Host "         The suite drops the project schemas on teardown, so it refuses to"
    Write-Host "         run unless the database name ends in _test or test. A skip is a skip,"
    Write-Host "         not a pass. See docs/POSTGRESQL_SETUP.md."
}

Write-Host ""
Write-Host "Verification complete." -ForegroundColor Green
Write-Host "Open output/dashboard/index.html and start on the Quality scorecard page."
