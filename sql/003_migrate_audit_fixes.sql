ALTER TABLE silver.payment
    ADD COLUMN IF NOT EXISTS debtor_name TEXT,
    ADD COLUMN IF NOT EXISTS creditor_name TEXT;

ALTER TABLE bronze.raw_payment_message
    DROP CONSTRAINT IF EXISTS raw_payment_message_disposition_check;

ALTER TABLE bronze.raw_payment_message
    ADD CONSTRAINT raw_payment_message_disposition_check
    CHECK (disposition IN ('accepted', 'quarantined', 'duplicate-delivery', 'conflicting-delivery'));

CREATE TABLE IF NOT EXISTS silver.screening_candidate (
    business_payment_id CHAR(32) NOT NULL REFERENCES silver.payment,
    party_role TEXT NOT NULL CHECK (party_role IN ('debtor', 'creditor')),
    party_token CHAR(32) NOT NULL,
    matched_entry_id TEXT NOT NULL,
    matched_name TEXT NOT NULL,
    score NUMERIC(6, 4) NOT NULL CHECK (score >= 0 AND score <= 1),
    method TEXT NOT NULL CHECK (method IN ('exact', 'fuzzy')),
    disposition TEXT NOT NULL CHECK (disposition IN ('review', 'cleared')),
    PRIMARY KEY (business_payment_id, party_role, matched_entry_id)
);

CREATE OR REPLACE VIEW gold.payment_activity AS
SELECT p.business_payment_id, p.source_message_id, p.rail, p.amount,
       p.currency, p.debtor_name, p.creditor_name, e.status,
       e.occurred_at, e.payload_hash
FROM silver.payment p
JOIN silver.payment_event e USING (business_payment_id);

CREATE OR REPLACE VIEW gold.payment_status_summary AS
SELECT rail, currency, status, COUNT(*)::BIGINT AS event_count,
       SUM(amount)::NUMERIC(20, 4) AS total_amount
FROM gold.payment_activity
GROUP BY rail, currency, status;

CREATE OR REPLACE VIEW gold.payment_daily_volume AS
SELECT occurred_at::date AS payment_date, rail, currency,
       COUNT(DISTINCT business_payment_id)::BIGINT AS payment_count,
       SUM(amount)::NUMERIC(20, 4) AS total_amount
FROM gold.payment_activity
GROUP BY occurred_at::date, rail, currency;
