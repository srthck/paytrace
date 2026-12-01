INSERT INTO bronze.raw_payment_message
    (source_message_id, rail, payload, payload_hash, disposition, quarantine_reason)
VALUES
    ($1, $2, $3, $4, $5, $6)
ON CONFLICT (source_message_id, payload_hash) DO UPDATE
SET disposition = EXCLUDED.disposition,
    quarantine_reason = EXCLUDED.quarantine_reason;

INSERT INTO silver.payment
    (business_payment_id, source_message_id, rail, amount, currency,
     debtor_token, creditor_token, debtor_name, creditor_name, first_seen_at)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
ON CONFLICT (business_payment_id) DO NOTHING;

INSERT INTO silver.payment_event
    (event_id, business_payment_id, status, occurred_at, payload_hash)
VALUES ($1, $2, $3, $4, $5)
ON CONFLICT (event_id) DO NOTHING;
