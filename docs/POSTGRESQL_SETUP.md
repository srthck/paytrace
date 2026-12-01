# PostgreSQL setup

PostgreSQL is the **production** storage target. For the zero-install path, run
`paytrace run-all` and read `output/paytrace.sqlite` instead; the data model is
the same shape in both. See
[6. Database justification](06_DATABASE_JUSTIFICATION.md#step-4-why-two-engines-rather-than-one)
for why there are two.

## Install

```powershell
pip install -e ".[postgres]"
```

## Start a server

```powershell
export POSTGRES_DB=paytrace
export POSTGRES_USER=paytrace
export POSTGRES_PASSWORD="<choose-a-local-development-password>"
docker compose up -d
```

`docker-compose.yml` starts PostgreSQL 16 using environment variables on port
5432. The database and user names are configurable. Never commit or reuse the
password, and use a throwaway container only.

## Apply the schema

```powershell
$env:DATABASE_URL = "postgresql://<user>:<password>@localhost:5432/paytrace"
psql $env:DATABASE_URL -f sql/001_bronze_silver_gold.sql
psql $env:DATABASE_URL -f sql/003_migrate_audit_fixes.sql
```

| Script | Role |
|---|---|
| `001_bronze_silver_gold.sql` | Creates the bronze, silver and gold schemas, the tables and the analytical views |
| `002_upserts.sql` | Documents the idempotent statements the Python writer issues. A reference, not a migration. |
| `003_migrate_audit_fixes.sql` | Migration for a database created before the audit fixes. Apply after `001` on a fresh database, or on its own for an existing one. |
| `004_dashboard_verification.sql` | Queries that check dashboard totals against the views |

## Load a batch

```powershell
py -m paytrace.pipeline --input data/generated --database-url $env:DATABASE_URL
```

Writes are transactional and idempotent: the same batch loaded twice leaves the
database unchanged. Run it twice and compare counts if you would rather see that
than take it on trust.

## Run the integration suite

The suite **drops the three project schemas** during teardown, so it refuses to
run unless the target database name ends in `_test` or `test`:

```powershell
$env:PAYTRACE_POSTGRES_TEST_URL = "postgresql://user:password@localhost:5432/paytrace_test"
py -m pytest tests/test_postgres_integration.py -q
```

Use a dedicated database. Never point this at anything you care about, and never
commit or print the URL.

The suite applies the schema and migration, persists the sample batch twice,
compares the SQL reconciliation against the independent Python derivation, and
queries the persisted screening rows.

**Current status in this environment:** skipped. `PAYTRACE_POSTGRES_TEST_URL` is
unset, no credentials were guessed, and no server authentication was changed. A
skip is reported as a skip, never as a pass — see
[testing and verification](TESTING_AND_VERIFICATION.md#the-two-skips-and-why-they-are-skips).
