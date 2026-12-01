from __future__ import annotations

from collections.abc import Iterable

from .models import CanonicalPayment, PipelineRecord, ScreeningCandidate


class PostgresRepository:
    """Transactional PostgreSQL writer; import psycopg only when this adapter is used."""

    def __init__(self, connection):
        self.connection = connection

    def persist(
        self,
        records: Iterable[PipelineRecord],
        candidates: Iterable[ScreeningCandidate] = (),
    ) -> None:
        try:
            with self.connection.cursor() as cursor:
                for record in records:
                    cursor.execute(
                        """
                        INSERT INTO bronze.raw_payment_message
                            (source_message_id, rail, payload, payload_hash, disposition, quarantine_reason)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        ON CONFLICT (source_message_id, payload_hash) DO NOTHING
                        """,
                        (
                            record.source_message_id,
                            record.rail,
                            record.payload,
                            record.payload_hash,
                            record.disposition,
                            record.reason,
                        ),
                    )
                    if record.payment is not None:
                        self._persist_payment(cursor, record.payment)
                for candidate in candidates:
                    self._persist_screening_candidate(cursor, candidate)
                self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise

    @staticmethod
    def _persist_screening_candidate(cursor, candidate: ScreeningCandidate) -> None:
        cursor.execute(
            """
            INSERT INTO silver.screening_candidate
                (business_payment_id, party_role, party_token,
                 matched_entry_id, matched_name, score, method, disposition)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (business_payment_id, party_role, matched_entry_id)
            DO UPDATE SET party_token = EXCLUDED.party_token,
                          matched_name = EXCLUDED.matched_name,
                          score = EXCLUDED.score,
                          method = EXCLUDED.method,
                          disposition = EXCLUDED.disposition
            """,
            (
                candidate.business_payment_id,
                candidate.party_role,
                candidate.party_token,
                candidate.matched_entry_id,
                candidate.matched_name,
                candidate.score,
                candidate.method,
                candidate.disposition,
            ),
        )

    @staticmethod
    def _persist_payment(cursor, payment: CanonicalPayment) -> None:
        cursor.execute(
            """
            INSERT INTO silver.payment
                (business_payment_id, source_message_id, rail, amount, currency,
                 debtor_token, creditor_token, debtor_name, creditor_name, first_seen_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (business_payment_id) DO NOTHING
            """,
            (
                payment.business_payment_id,
                payment.source_message_id,
                payment.rail,
                payment.amount,
                payment.currency,
                payment.debtor_token,
                payment.creditor_token,
                payment.debtor_name,
                payment.creditor_name,
                payment.occurred_at,
            ),
        )
        cursor.execute(
            """
            INSERT INTO silver.payment_event
                (event_id, business_payment_id, status, occurred_at, payload_hash)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (event_id) DO NOTHING
            """,
            (
                payment.event_id,
                payment.business_payment_id,
                payment.status,
                payment.occurred_at,
                payment.payload_hash,
            ),
        )


def connect_postgres(database_url: str):
    try:
        import psycopg
    except ImportError as exc:
        raise RuntimeError("Install the postgres extra with: pip install -e \".[postgres]\"") from exc
    return psycopg.connect(database_url)
