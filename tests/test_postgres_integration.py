import os
from pathlib import Path
from decimal import Decimal
from urllib.parse import urlparse

import pytest

from paytrace.pipeline import build_report, ingest
from paytrace.storage import PostgresRepository, connect_postgres


DATABASE_URL = os.getenv("PAYTRACE_POSTGRES_TEST_URL")
parsed_url = urlparse(DATABASE_URL) if DATABASE_URL else None
SAFE_DATABASE = bool(parsed_url and parsed_url.path.strip("/").lower().endswith(("_test", "test")))
pytestmark = pytest.mark.skipif(
    not DATABASE_URL or not SAFE_DATABASE,
    reason="Set PAYTRACE_POSTGRES_TEST_URL to a dedicated database ending in _test or test.",
)


@pytest.fixture
def database():
    connection = connect_postgres(DATABASE_URL)
    root = Path(__file__).parents[1]
    with connection.cursor() as cursor:
        for script in ("sql/001_bronze_silver_gold.sql", "sql/003_migrate_audit_fixes.sql"):
            cursor.execute((root / script).read_text(encoding="utf-8"))
    connection.commit()
    try:
        yield connection
    finally:
        with connection.cursor() as cursor:
            cursor.execute("DROP SCHEMA IF EXISTS gold CASCADE")
            cursor.execute("DROP SCHEMA IF EXISTS silver CASCADE")
            cursor.execute("DROP SCHEMA IF EXISTS bronze CASCADE")
        connection.commit()
        connection.close()


def test_postgres_replay_and_reconciliation_match(database):
    root = Path(__file__).parents[1]
    records = ingest(root / "data" / "samples")
    report = build_report(records)
    repository = PostgresRepository(database)
    repository.persist(records)
    repository.persist(records)
    with database.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM bronze.raw_payment_message")
        raw_count = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM silver.payment")
        payment_count = cursor.fetchone()[0]
        cursor.execute(
            "SELECT rail, currency, payment_count, total_amount, successful_events "
            "FROM gold.payment_reconciliation ORDER BY rail, currency"
        )
        sql_reconciliation = [
            {
                "rail": row[0],
                "currency": row[1],
                "payment_count": row[2],
                "total_amount": str(Decimal(str(row[3])).quantize(Decimal("0.01"))),
                "success_count": row[4],
            }
            for row in cursor.fetchall()
        ]
    assert raw_count == len(records)
    assert payment_count == report["accepted"]
    assert sql_reconciliation == report["reconciliation"]


def test_postgres_screening_rows_are_queryable(database):
    root = Path(__file__).parents[1]
    records = ingest(root / "data" / "samples")
    report = build_report(records)
    from paytrace.models import ScreeningCandidate

    candidates = [ScreeningCandidate.model_validate(item) for item in report["screening"]]
    PostgresRepository(database).persist(records, candidates)
    with database.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM gold.screening_review")
        assert cursor.fetchone()[0] == len(candidates)
