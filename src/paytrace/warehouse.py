"""Stage 5: storage. A runnable SQLite warehouse.

PostgreSQL is the production target and :mod:`paytrace.storage` implements it.
This module exists because a storage claim nobody can execute is not evidence.
SQLite ships inside Python, so ``paytrace run-all`` builds a real warehouse --
constraints enforced, foreign keys on, gold views queryable -- on any machine
with no server, no container and no credentials. The same assertions then run
against PostgreSQL when a URL is available, and the integration test compares
the two.

The one thing SQLite cannot do is exact decimal arithmetic. Rather than accept
floating-point money, every monetary column is stored twice: the exact decimal
as ``TEXT`` for audit and display, and exact minor units as ``INTEGER`` for
arithmetic. All aggregation happens on the integer column. This is the standard
answer to money in a system without a decimal type, and it is why the gold
views never sum a ``TEXT`` column.

Idempotency is a property of the write path, not of the caller: every statement
is an upsert keyed on a deterministic identifier, so persisting the same batch
twice leaves the warehouse byte-identical.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Sequence

from .defects import DEFECTS
from .models import PipelineRecord, ScreeningCandidate
from .transform import StarSchema, minor_units

SCHEMA_PATH = Path(__file__).parents[2] / "sql" / "sqlite" / "010_warehouse.sql"


class SqliteWarehouse:
    """Transactional, idempotent SQLite implementation of the warehouse."""

    def __init__(self, database_path: Path | str = "output/paytrace.sqlite") -> None:
        self.path = Path(database_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")

    # -- lifecycle ---------------------------------------------------------

    def apply_schema(self, schema_path: Path | None = None) -> None:
        sql = (schema_path or SCHEMA_PATH).read_text(encoding="utf-8")
        self.connection.executescript(sql)
        self.connection.commit()

    def reset(self) -> None:
        """Drop every PayTrace object. Used by tests and by ``--rebuild``.

        Foreign-key enforcement is suspended for the duration, because dropping
        a parent table before its children is a constraint violation however
        the drops are ordered in a cyclic-free but interdependent schema. It is
        restored immediately afterwards.
        """
        self.connection.commit()
        self.connection.execute("PRAGMA foreign_keys = OFF")
        try:
            cursor = self.connection.cursor()
            for kind in ("view", "table"):
                rows = cursor.execute(
                    "SELECT name FROM sqlite_master WHERE type = ? AND name NOT LIKE 'sqlite_%'",
                    (kind,),
                ).fetchall()
                for row in rows:
                    cursor.execute(f'DROP {kind.upper()} IF EXISTS "{row["name"]}"')
            self.connection.commit()
        finally:
            self.connection.execute("PRAGMA foreign_keys = ON")

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "SqliteWarehouse":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- writes ------------------------------------------------------------

    def persist_batch(
        self,
        records: Sequence[PipelineRecord],
        candidates: Sequence[ScreeningCandidate],
        star: StarSchema,
        *,
        received_at: str,
    ) -> dict[str, int]:
        """Persist a whole batch in one transaction.

        Either the entire batch lands or none of it does. A partially written
        batch would make the gold views disagree with the pipeline report, and a
        reconciliation that disagrees with itself is worse than no warehouse.
        """
        written = {
            "bronze_messages": 0,
            "detected_defects": 0,
            "applied_repairs": 0,
            "silver_payments": 0,
            "silver_events": 0,
            "screening_candidates": 0,
        }
        try:
            cursor = self.connection.cursor()
            for record in records:
                source_name = record.source_name or record.source_message_id
                cursor.execute(
                    """
                    INSERT INTO bronze_raw_payment_message
                        (source_name, source_message_id, rail, payload, payload_hash,
                         received_at, disposition, quarantine_reason)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (source_name, payload_hash) DO UPDATE SET
                        disposition = excluded.disposition,
                        quarantine_reason = excluded.quarantine_reason
                    """,
                    (
                        source_name,
                        record.source_message_id,
                        record.rail,
                        record.payload,
                        record.payload_hash,
                        received_at,
                        record.disposition,
                        record.reason,
                    ),
                )
                written["bronze_messages"] += 1

                for code in record.detected_defects:
                    defect = DEFECTS.get(code)
                    cursor.execute(
                        """
                        INSERT INTO bronze_detected_defect (source_name, defect_code, dimension, detector)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT (source_name, defect_code) DO NOTHING
                        """,
                        (
                            source_name,
                            code,
                            defect.dimension if defect else "unknown",
                            defect.detector if defect else "unknown",
                        ),
                    )
                    written["detected_defects"] += 1

                for repair in record.repairs:
                    cursor.execute(
                        """
                        INSERT INTO bronze_applied_repair
                            (source_name, rule_id, field_name, defect_code, value_before, value_after, note)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT (source_name, rule_id, field_name, value_before) DO NOTHING
                        """,
                        (
                            source_name,
                            repair["rule_id"],
                            repair["field"],
                            repair["defect_code"],
                            repair["before"],
                            repair["after"],
                            repair.get("note", ""),
                        ),
                    )
                    written["applied_repairs"] += 1

                payment = record.payment
                if payment is None:
                    continue
                cursor.execute(
                    """
                    INSERT INTO silver_payment
                        (business_payment_id, source_message_id, rail, amount_text, amount_minor_units,
                         currency, debtor_token, creditor_token, debtor_name, creditor_name, first_seen_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (business_payment_id) DO NOTHING
                    """,
                    (
                        payment.business_payment_id,
                        payment.source_message_id,
                        payment.rail,
                        str(payment.amount),
                        minor_units(payment.amount, payment.currency),
                        payment.currency,
                        payment.debtor_token,
                        payment.creditor_token,
                        payment.debtor_name,
                        payment.creditor_name,
                        payment.occurred_at.isoformat(),
                    ),
                )
                written["silver_payments"] += 1
                cursor.execute(
                    """
                    INSERT INTO silver_payment_event
                        (event_id, business_payment_id, status, occurred_at,
                         amount_text, amount_minor_units, currency, payload_hash)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (event_id) DO NOTHING
                    """,
                    (
                        payment.event_id,
                        payment.business_payment_id,
                        payment.status,
                        payment.occurred_at.isoformat(),
                        str(payment.amount),
                        minor_units(payment.amount, payment.currency),
                        payment.currency,
                        payment.payload_hash,
                    ),
                )
                written["silver_events"] += 1

            self._persist_dimensions(cursor, star)

            for candidate in candidates:
                cursor.execute(
                    """
                    INSERT INTO silver_screening_candidate
                        (business_payment_id, party_role, party_token, matched_entry_id,
                         matched_name, screened_name, score, method, disposition)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (business_payment_id, party_role, matched_entry_id) DO UPDATE SET
                        party_token = excluded.party_token,
                        matched_name = excluded.matched_name,
                        screened_name = excluded.screened_name,
                        score = excluded.score,
                        method = excluded.method,
                        disposition = excluded.disposition
                    """,
                    (
                        candidate.business_payment_id,
                        candidate.party_role,
                        candidate.party_token,
                        candidate.matched_entry_id,
                        candidate.matched_name,
                        candidate.screened_name,
                        candidate.score,
                        candidate.method,
                        candidate.disposition,
                    ),
                )
                written["screening_candidates"] += 1

            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise
        return written

    def _persist_dimensions(self, cursor: sqlite3.Cursor, star: StarSchema) -> None:
        for row in star.dim_date:
            cursor.execute(
                """
                INSERT INTO dim_date (date_key, calendar_date, year, quarter, month, month_name,
                                      day_of_month, day_of_week, day_name, iso_week, is_weekend)
                VALUES (:date_key, :calendar_date, :year, :quarter, :month, :month_name,
                        :day_of_month, :day_of_week, :day_name, :iso_week, :is_weekend)
                ON CONFLICT (date_key) DO NOTHING
                """,
                {**row, "is_weekend": int(row["is_weekend"])},
            )
        for row in star.dim_rail:
            cursor.execute(
                """
                INSERT INTO dim_rail (rail, message_standard, settlement_model,
                                      terminal_status_evidenced, notes)
                VALUES (:rail, :message_standard, :settlement_model, :terminal_status_evidenced, :notes)
                ON CONFLICT (rail) DO UPDATE SET
                    message_standard = excluded.message_standard,
                    settlement_model = excluded.settlement_model,
                    terminal_status_evidenced = excluded.terminal_status_evidenced,
                    notes = excluded.notes
                """,
                {
                    "rail": row["rail"],
                    "message_standard": row.get("message_standard"),
                    "settlement_model": row.get("settlement_model"),
                    "terminal_status_evidenced": row.get("terminal_status_evidenced"),
                    "notes": row.get("notes"),
                },
            )
        for row in star.dim_status:
            cursor.execute(
                """
                INSERT INTO dim_status (status, is_terminal, is_settled, counts_as_completed)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (status) DO NOTHING
                """,
                (
                    row["status"],
                    int(bool(row.get("is_terminal"))),
                    int(bool(row.get("is_settled"))),
                    int(bool(row.get("counts_as_completed"))),
                ),
            )
        for row in star.dim_currency:
            cursor.execute(
                """
                INSERT INTO dim_currency (currency, minor_units, rate_to_reporting_currency,
                                          reporting_currency, rate_as_of, rate_source_class)
                VALUES (:currency, :minor_units, :rate_to_reporting_currency,
                        :reporting_currency, :rate_as_of, :rate_source_class)
                ON CONFLICT (currency) DO UPDATE SET
                    rate_to_reporting_currency = excluded.rate_to_reporting_currency,
                    rate_as_of = excluded.rate_as_of
                """,
                row,
            )
        for row in star.dim_party:
            cursor.execute(
                """
                INSERT INTO dim_party (party_token, first_handle, display_name, roles_observed,
                                       rails_observed, first_seen_at, last_seen_at, event_count,
                                       has_confusable_name)
                VALUES (:party_token, :first_handle, :display_name, :roles_observed, :rails_observed,
                        :first_seen_at, :last_seen_at, :event_count, :has_confusable_name)
                ON CONFLICT (party_token) DO UPDATE SET
                    last_seen_at = MAX(dim_party.last_seen_at, excluded.last_seen_at),
                    first_seen_at = MIN(dim_party.first_seen_at, excluded.first_seen_at),
                    event_count = excluded.event_count,
                    roles_observed = excluded.roles_observed,
                    rails_observed = excluded.rails_observed,
                    has_confusable_name = excluded.has_confusable_name
                """,
                {**row, "has_confusable_name": int(row["has_confusable_name"])},
            )
        for row in star.fact_payment_event:
            cursor.execute(
                """
                INSERT INTO fact_payment_event
                    (event_id, business_payment_id, date_key, occurred_at, rail, status, currency,
                     amount_text, amount_minor_units, amount_reporting_gbp, amount_band,
                     debtor_token, creditor_token, local_hour, day_of_week, is_weekend,
                     is_round_amount, is_near_threshold, payer_events_prior_1h, payer_amount_prior_1h,
                     payer_events_prior_24h, payer_amount_prior_24h, is_new_counterparty_pair, payload_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (event_id) DO NOTHING
                """,
                (
                    row["event_id"],
                    row["business_payment_id"],
                    row["date_key"],
                    row["occurred_at"],
                    row["rail"],
                    row["status"],
                    row["currency"],
                    row["amount"],
                    row["amount_minor_units"],
                    row["amount_reporting_gbp"],
                    row["amount_band"],
                    row["debtor_token"],
                    row["creditor_token"],
                    row["local_hour"],
                    row["day_of_week"],
                    int(row["is_weekend"]),
                    int(row["is_round_amount"]),
                    int(row["is_near_threshold"]),
                    row["payer_events_prior_1h"],
                    row["payer_amount_prior_1h"],
                    row["payer_events_prior_24h"],
                    row["payer_amount_prior_24h"],
                    int(row["is_new_counterparty_pair"]),
                    row["payload_hash"],
                ),
            )

    # -- reads -------------------------------------------------------------

    def query(self, sql: str, parameters: Sequence[Any] = ()) -> list[dict[str, Any]]:
        cursor = self.connection.execute(sql, parameters)
        return [dict(row) for row in cursor.fetchall()]

    def scalar(self, sql: str, parameters: Sequence[Any] = ()) -> Any:
        row = self.connection.execute(sql, parameters).fetchone()
        return None if row is None else row[0]

    def table_counts(self) -> dict[str, int]:
        names = [
            row["name"]
            for row in self.query(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        return {name: self.scalar(f'SELECT COUNT(*) FROM "{name}"') for name in names}

    def view_names(self) -> list[str]:
        return [
            row["name"]
            for row in self.query(
                "SELECT name FROM sqlite_master WHERE type='view' ORDER BY name"
            )
        ]

    def reconciliation(self) -> list[dict[str, Any]]:
        """Payment-grain reconciliation, converted back to exact decimals."""
        rows = self.query(
            """
            SELECT rail, currency, payment_count, total_amount_minor_units, minor_units, success_count
            FROM gold_payment_reconciliation
            ORDER BY rail, currency
            """
        )
        output: list[dict[str, Any]] = []
        for row in rows:
            places = int(row["minor_units"])
            scale = Decimal(10) ** places
            total = Decimal(row["total_amount_minor_units"]) / scale
            output.append(
                {
                    "rail": row["rail"],
                    "currency": row["currency"],
                    "payment_count": row["payment_count"],
                    # Quantised to the currency's minor unit so the text form
                    # matches the Python derivation exactly, not just in value.
                    "total_amount": str(total.quantize(Decimal(1).scaleb(-places))),
                    "success_count": row["success_count"],
                }
            )
        return output

    def gold_snapshot(self) -> dict[str, Any]:
        """Everything the dashboard and the verification report need, in one read."""
        return {
            "reconciliation": self.reconciliation(),
            "data_quality_summary": self.query(
                "SELECT disposition, message_count FROM gold_data_quality_summary ORDER BY disposition"
            ),
            "defect_profile": self.query(
                "SELECT dimension, detector, defect_code, records_affected FROM gold_defect_profile "
                "ORDER BY records_affected DESC, defect_code"
            ),
            "repair_summary": self.query(
                "SELECT rule_id, defect_code, field_name, repairs_applied FROM gold_repair_summary "
                "ORDER BY repairs_applied DESC, rule_id"
            ),
            "status_summary": self.query(
                "SELECT rail, currency, status, event_count, total_amount_minor_units "
                "FROM gold_payment_status_summary ORDER BY rail, currency, status"
            ),
            "daily_volume": self.query(
                "SELECT payment_date, rail, currency, payment_count, total_amount_minor_units "
                "FROM gold_payment_daily_volume ORDER BY payment_date, rail, currency"
            ),
            "hourly_profile": self.query(
                "SELECT local_hour, rail, event_count, total_amount_minor_units "
                "FROM gold_hourly_profile ORDER BY local_hour, rail"
            ),
            "risk_signals": self.query(
                "SELECT rail, currency, round_amount_events, near_threshold_events, "
                "new_counterparty_events, high_velocity_events, total_events "
                "FROM gold_risk_signals ORDER BY rail, currency"
            ),
            "screening_review": self.query(
                "SELECT business_payment_id, source_message_id, rail, amount_text, currency, "
                "party_role, matched_entry_id, matched_name, screened_name, score, method, disposition "
                "FROM gold_screening_review ORDER BY score DESC, matched_entry_id"
            ),
            "amount_bands": self.query(
                "SELECT amount_band, COUNT(*) AS event_count FROM fact_payment_event "
                "GROUP BY amount_band ORDER BY amount_band"
            ),
            "top_counterparties": self.query(
                "SELECT display_name, inbound_events, outbound_events, event_count, has_confusable_name "
                "FROM gold_party_concentration ORDER BY event_count DESC LIMIT 15"
            ),
            "quarantine_reasons": self.query(
                "SELECT quarantine_reason, COUNT(*) AS message_count FROM bronze_raw_payment_message "
                "WHERE disposition = 'quarantined' AND quarantine_reason IS NOT NULL "
                "GROUP BY quarantine_reason ORDER BY message_count DESC"
            ),
            "table_counts": self.table_counts(),
            "views": self.view_names(),
        }


def build_warehouse(
    database_path: Path | str,
    records: Sequence[PipelineRecord],
    candidates: Sequence[ScreeningCandidate],
    star: StarSchema,
    *,
    received_at: str,
    rebuild: bool = True,
) -> tuple[SqliteWarehouse, dict[str, int]]:
    """Create (or rebuild) the warehouse and persist one batch into it."""
    warehouse = SqliteWarehouse(database_path)
    if rebuild:
        warehouse.reset()
    warehouse.apply_schema()
    written = warehouse.persist_batch(records, candidates, star, received_at=received_at)
    return warehouse, written


def verify_idempotency(
    warehouse: SqliteWarehouse,
    records: Sequence[PipelineRecord],
    candidates: Sequence[ScreeningCandidate],
    star: StarSchema,
    *,
    received_at: str,
) -> dict[str, Any]:
    """Persist the same batch again and prove nothing changed.

    This is the replay-safety claim, executed rather than asserted. Row counts
    are compared before and after a second identical write.
    """
    before = warehouse.table_counts()
    warehouse.persist_batch(records, candidates, star, received_at=received_at)
    after = warehouse.table_counts()
    drift = {name: (before[name], after[name]) for name in before if before[name] != after.get(name)}
    return {
        "replayed": True,
        "row_counts_before": before,
        "row_counts_after": after,
        "tables_that_changed": drift,
        "idempotent": not drift,
    }
