CREATE SCHEMA IF NOT EXISTS bronze;
CREATE SCHEMA IF NOT EXISTS silver;
CREATE SCHEMA IF NOT EXISTS gold;

CREATE TABLE IF NOT EXISTS bronze.raw_payment_message (
    ingestion_id BIGSERIAL PRIMARY KEY,
    source_message_id TEXT NOT NULL,
    rail TEXT NOT NULL,
    payload BYTEA NOT NULL,
    payload_hash CHAR(64) NOT NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    disposition TEXT NOT NULL CHECK (disposition IN ('accepted', 'quarantined', 'duplicate-delivery', 'conflicting-delivery')),
    quarantine_reason TEXT,
    UNIQUE (source_message_id, payload_hash)
);

CREATE TABLE IF NOT EXISTS silver.payment (
    business_payment_id CHAR(32) PRIMARY KEY,
    source_message_id TEXT NOT NULL,
    rail TEXT NOT NULL,
    amount NUMERIC(20, 4) NOT NULL CHECK (amount > 0),
    currency CHAR(3) NOT NULL,
    debtor_token CHAR(32) NOT NULL,
    creditor_token CHAR(32) NOT NULL,
    debtor_name TEXT NOT NULL,
    creditor_name TEXT NOT NULL,
    first_seen_at TIMESTAMPTZ NOT NULL,
    UNIQUE (rail, source_message_id)
);

CREATE TABLE IF NOT EXISTS silver.payment_event (
    event_id CHAR(32) PRIMARY KEY,
    business_payment_id CHAR(32) NOT NULL REFERENCES silver.payment,
    status TEXT NOT NULL,
    occurred_at TIMESTAMPTZ NOT NULL,
    payload_hash CHAR(64) NOT NULL,
    UNIQUE (business_payment_id, status, occurred_at, payload_hash)
);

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

CREATE OR REPLACE VIEW gold.payment_reconciliation AS
WITH payment_totals AS (
    SELECT rail, currency, COUNT(*)::BIGINT AS payment_count,
           SUM(amount)::NUMERIC(20, 4) AS total_amount
    FROM silver.payment
    GROUP BY rail, currency
),
successful_payments AS (
    SELECT p.rail, p.currency,
           COUNT(DISTINCT p.business_payment_id)::BIGINT AS successful_events
    FROM silver.payment_event e
    JOIN silver.payment p USING (business_payment_id)
    WHERE e.status = 'SUCCESS'
    GROUP BY p.rail, p.currency
)
SELECT p.rail, p.currency, p.payment_count, p.total_amount,
       COALESCE(s.successful_events, 0)::BIGINT AS successful_events
FROM payment_totals p
LEFT JOIN successful_payments s USING (rail, currency);

CREATE OR REPLACE VIEW gold.data_quality_summary AS
SELECT disposition, COUNT(*)::BIGINT AS message_count
FROM bronze.raw_payment_message
GROUP BY disposition;

CREATE OR REPLACE VIEW gold.screening_review AS
SELECT
    c.business_payment_id,
    p.source_message_id,
    p.rail,
    p.amount,
    p.currency,
    c.party_role,
    c.matched_entry_id,
    c.matched_name,
    c.score,
    c.method,
    c.disposition
FROM silver.screening_candidate c
JOIN silver.payment p USING (business_payment_id);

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
