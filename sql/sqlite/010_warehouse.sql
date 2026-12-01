-- PayTrace SQLite warehouse: bronze / silver / gold, plus the dimensional model.
--
-- This is the zero-install execution target. It mirrors the PostgreSQL model in
-- sql/001_bronze_silver_gold.sql so the same assertions can be run in either
-- engine, with two deliberate differences forced by SQLite's type system:
--
--  1. SQLite has no exact NUMERIC type. Storing money as REAL would introduce
--     binary floating-point error into a reconciliation, so every monetary
--     column is stored twice: the exact decimal as TEXT for display and audit,
--     and exact minor units as INTEGER for arithmetic. Every SUM() in the gold
--     views operates on the INTEGER column, never on the TEXT one.
--
--  2. SQLite has no schemas, so the bronze/silver/gold boundary is carried in
--     the table-name prefix. The boundary is enforced by convention plus the
--     gold views being the only read surface, not by permissions.
--
-- Every write path is idempotent: re-applying a batch inserts no new rows and
-- changes no values.

PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

-- ===========================================================================
-- BRONZE: every message exactly as received, with its disposition
-- ===========================================================================

CREATE TABLE IF NOT EXISTS bronze_raw_payment_message (
    ingestion_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    source_name       TEXT    NOT NULL,
    source_message_id TEXT    NOT NULL,
    rail              TEXT    NOT NULL,
    payload           BLOB    NOT NULL,
    payload_hash      TEXT    NOT NULL CHECK (length(payload_hash) = 64),
    received_at       TEXT    NOT NULL,
    disposition       TEXT    NOT NULL
        CHECK (disposition IN ('accepted', 'quarantined', 'duplicate-delivery', 'conflicting-delivery')),
    quarantine_reason TEXT,
    -- The physical delivery identity is (source_name, payload_hash): replaying
    -- the same batch is a no-op, while two distinct deliveries of identical
    -- content are both retained so redelivery remains observable.
    UNIQUE (source_name, payload_hash)
);

CREATE INDEX IF NOT EXISTS idx_bronze_disposition ON bronze_raw_payment_message (disposition);
CREATE INDEX IF NOT EXISTS idx_bronze_message_id ON bronze_raw_payment_message (source_message_id);

-- Quality provenance, kept at bronze because it describes the arriving message.
CREATE TABLE IF NOT EXISTS bronze_detected_defect (
    source_name  TEXT NOT NULL,
    defect_code  TEXT NOT NULL,
    dimension    TEXT NOT NULL,
    detector     TEXT NOT NULL,
    PRIMARY KEY (source_name, defect_code)
);

CREATE TABLE IF NOT EXISTS bronze_applied_repair (
    source_name  TEXT NOT NULL,
    rule_id      TEXT NOT NULL,
    field_name   TEXT NOT NULL,
    defect_code  TEXT NOT NULL,
    value_before TEXT NOT NULL,
    value_after  TEXT NOT NULL,
    note         TEXT,
    PRIMARY KEY (source_name, rule_id, field_name, value_before)
);

-- ===========================================================================
-- SILVER: validated, canonical business entities
-- ===========================================================================

CREATE TABLE IF NOT EXISTS silver_payment (
    business_payment_id TEXT    PRIMARY KEY,
    source_message_id   TEXT    NOT NULL,
    rail                TEXT    NOT NULL,
    amount_text         TEXT    NOT NULL,
    amount_minor_units  INTEGER NOT NULL CHECK (amount_minor_units > 0),
    currency            TEXT    NOT NULL CHECK (length(currency) = 3),
    debtor_token        TEXT    NOT NULL,
    creditor_token      TEXT    NOT NULL,
    debtor_name         TEXT,
    creditor_name       TEXT,
    first_seen_at       TEXT    NOT NULL,
    UNIQUE (rail, source_message_id)
);

CREATE TABLE IF NOT EXISTS silver_payment_event (
    event_id            TEXT    PRIMARY KEY,
    business_payment_id TEXT    NOT NULL REFERENCES silver_payment (business_payment_id),
    status              TEXT    NOT NULL
        CHECK (status IN ('SUCCESS', 'FAILED', 'PENDING', 'REVERSED', 'RECEIVED')),
    occurred_at         TEXT    NOT NULL,
    amount_text         TEXT    NOT NULL,
    amount_minor_units  INTEGER NOT NULL,
    currency            TEXT    NOT NULL,
    payload_hash        TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_event_payment ON silver_payment_event (business_payment_id);
CREATE INDEX IF NOT EXISTS idx_event_status ON silver_payment_event (status);

CREATE TABLE IF NOT EXISTS silver_screening_candidate (
    business_payment_id TEXT NOT NULL REFERENCES silver_payment (business_payment_id),
    party_role          TEXT NOT NULL CHECK (party_role IN ('debtor', 'creditor')),
    party_token         TEXT NOT NULL,
    matched_entry_id    TEXT NOT NULL,
    matched_name        TEXT NOT NULL,
    screened_name       TEXT,
    score               REAL NOT NULL CHECK (score >= 0 AND score <= 1),
    method              TEXT NOT NULL CHECK (method IN ('exact', 'alias', 'confusable', 'fuzzy')),
    disposition         TEXT NOT NULL CHECK (disposition IN ('review', 'cleared')),
    PRIMARY KEY (business_payment_id, party_role, matched_entry_id)
);

-- ===========================================================================
-- DIMENSIONAL MODEL: star schema over the lifecycle-event grain
-- ===========================================================================

CREATE TABLE IF NOT EXISTS dim_date (
    date_key      INTEGER PRIMARY KEY,
    calendar_date TEXT    NOT NULL,
    year          INTEGER NOT NULL,
    quarter       INTEGER NOT NULL,
    month         INTEGER NOT NULL,
    month_name    TEXT    NOT NULL,
    day_of_month  INTEGER NOT NULL,
    day_of_week   INTEGER NOT NULL,
    day_name      TEXT    NOT NULL,
    iso_week      INTEGER NOT NULL,
    is_weekend    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS dim_party (
    party_token         TEXT PRIMARY KEY,
    first_handle        TEXT,
    display_name        TEXT,
    roles_observed      TEXT NOT NULL,
    rails_observed      TEXT NOT NULL,
    first_seen_at       TEXT NOT NULL,
    last_seen_at        TEXT NOT NULL,
    event_count         INTEGER NOT NULL,
    has_confusable_name INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS dim_currency (
    currency                   TEXT PRIMARY KEY,
    minor_units                INTEGER NOT NULL,
    rate_to_reporting_currency TEXT,
    reporting_currency         TEXT NOT NULL,
    rate_as_of                 TEXT,
    rate_source_class          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dim_rail (
    rail                      TEXT PRIMARY KEY,
    message_standard          TEXT,
    settlement_model          TEXT,
    terminal_status_evidenced TEXT,
    notes                     TEXT
);

CREATE TABLE IF NOT EXISTS dim_status (
    status               TEXT PRIMARY KEY,
    is_terminal          INTEGER,
    is_settled           INTEGER,
    counts_as_completed  INTEGER
);

CREATE TABLE IF NOT EXISTS fact_payment_event (
    event_id                 TEXT    PRIMARY KEY,
    business_payment_id      TEXT    NOT NULL,
    date_key                 INTEGER NOT NULL REFERENCES dim_date (date_key),
    occurred_at              TEXT    NOT NULL,
    rail                     TEXT    NOT NULL REFERENCES dim_rail (rail),
    status                   TEXT    NOT NULL REFERENCES dim_status (status),
    currency                 TEXT    NOT NULL REFERENCES dim_currency (currency),
    amount_text              TEXT    NOT NULL,
    amount_minor_units       INTEGER NOT NULL,
    amount_reporting_gbp     TEXT,
    amount_band              TEXT    NOT NULL,
    debtor_token             TEXT    NOT NULL REFERENCES dim_party (party_token),
    creditor_token           TEXT    NOT NULL REFERENCES dim_party (party_token),
    local_hour               INTEGER NOT NULL,
    day_of_week              INTEGER NOT NULL,
    is_weekend               INTEGER NOT NULL,
    is_round_amount          INTEGER NOT NULL,
    is_near_threshold        INTEGER NOT NULL,
    payer_events_prior_1h    INTEGER NOT NULL,
    payer_amount_prior_1h    TEXT    NOT NULL,
    payer_events_prior_24h   INTEGER NOT NULL,
    payer_amount_prior_24h   TEXT    NOT NULL,
    is_new_counterparty_pair INTEGER NOT NULL,
    payload_hash             TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_fact_date ON fact_payment_event (date_key);
CREATE INDEX IF NOT EXISTS idx_fact_rail_currency ON fact_payment_event (rail, currency);
CREATE INDEX IF NOT EXISTS idx_fact_debtor ON fact_payment_event (debtor_token);

-- ===========================================================================
-- GOLD: the only read surface. Amounts are summed on INTEGER minor units.
-- ===========================================================================

DROP VIEW IF EXISTS gold_payment_reconciliation;
CREATE VIEW gold_payment_reconciliation AS
SELECT
    p.rail,
    p.currency,
    COUNT(*)                             AS payment_count,
    SUM(p.amount_minor_units)            AS total_amount_minor_units,
    c.minor_units                        AS minor_units,
    (SELECT COUNT(DISTINCT e.business_payment_id)
       FROM silver_payment_event e
       JOIN silver_payment sp ON sp.business_payment_id = e.business_payment_id
      WHERE e.status = 'SUCCESS' AND sp.rail = p.rail AND sp.currency = p.currency
    )                                    AS success_count
FROM silver_payment p
JOIN dim_currency c ON c.currency = p.currency
GROUP BY p.rail, p.currency, c.minor_units;

DROP VIEW IF EXISTS gold_data_quality_summary;
CREATE VIEW gold_data_quality_summary AS
SELECT disposition, COUNT(*) AS message_count
FROM bronze_raw_payment_message
GROUP BY disposition;

DROP VIEW IF EXISTS gold_defect_profile;
CREATE VIEW gold_defect_profile AS
SELECT dimension, detector, defect_code, COUNT(*) AS records_affected
FROM bronze_detected_defect
GROUP BY dimension, detector, defect_code;

DROP VIEW IF EXISTS gold_repair_summary;
CREATE VIEW gold_repair_summary AS
SELECT rule_id, defect_code, field_name, COUNT(*) AS repairs_applied
FROM bronze_applied_repair
GROUP BY rule_id, defect_code, field_name;

DROP VIEW IF EXISTS gold_screening_review;
CREATE VIEW gold_screening_review AS
SELECT
    c.business_payment_id,
    p.source_message_id,
    p.rail,
    p.amount_text,
    p.currency,
    c.party_role,
    c.matched_entry_id,
    c.matched_name,
    c.screened_name,
    c.score,
    c.method,
    c.disposition
FROM silver_screening_candidate c
JOIN silver_payment p ON p.business_payment_id = c.business_payment_id;

DROP VIEW IF EXISTS gold_payment_activity;
CREATE VIEW gold_payment_activity AS
SELECT
    f.event_id,
    f.business_payment_id,
    f.occurred_at,
    d.calendar_date   AS payment_date,
    d.day_name,
    d.iso_week,
    f.local_hour,
    f.rail,
    f.status,
    f.currency,
    f.amount_text,
    f.amount_minor_units,
    f.amount_reporting_gbp,
    f.amount_band,
    f.is_weekend,
    f.is_round_amount,
    f.is_near_threshold,
    f.is_new_counterparty_pair,
    f.payer_events_prior_24h,
    s.counts_as_completed
FROM fact_payment_event f
JOIN dim_date d   ON d.date_key = f.date_key
JOIN dim_status s ON s.status = f.status;

DROP VIEW IF EXISTS gold_payment_status_summary;
CREATE VIEW gold_payment_status_summary AS
SELECT rail, currency, status,
       COUNT(*)                  AS event_count,
       SUM(amount_minor_units)   AS total_amount_minor_units
FROM fact_payment_event
GROUP BY rail, currency, status;

DROP VIEW IF EXISTS gold_payment_daily_volume;
CREATE VIEW gold_payment_daily_volume AS
SELECT d.calendar_date AS payment_date, f.rail, f.currency,
       COUNT(DISTINCT f.business_payment_id) AS payment_count,
       SUM(f.amount_minor_units)             AS total_amount_minor_units
FROM fact_payment_event f
JOIN dim_date d ON d.date_key = f.date_key
GROUP BY d.calendar_date, f.rail, f.currency;

DROP VIEW IF EXISTS gold_risk_signals;
CREATE VIEW gold_risk_signals AS
SELECT rail, currency,
       SUM(is_round_amount)          AS round_amount_events,
       SUM(is_near_threshold)        AS near_threshold_events,
       SUM(is_new_counterparty_pair) AS new_counterparty_events,
       SUM(CASE WHEN payer_events_prior_1h >= 3 THEN 1 ELSE 0 END) AS high_velocity_events,
       COUNT(*)                      AS total_events
FROM fact_payment_event
GROUP BY rail, currency;

DROP VIEW IF EXISTS gold_hourly_profile;
CREATE VIEW gold_hourly_profile AS
SELECT local_hour, rail,
       COUNT(*)                AS event_count,
       SUM(amount_minor_units) AS total_amount_minor_units
FROM fact_payment_event
GROUP BY local_hour, rail;

DROP VIEW IF EXISTS gold_party_concentration;
CREATE VIEW gold_party_concentration AS
SELECT p.party_token, p.display_name, p.roles_observed, p.event_count,
       p.has_confusable_name,
       (SELECT COUNT(*) FROM fact_payment_event f WHERE f.creditor_token = p.party_token) AS inbound_events,
       (SELECT COUNT(*) FROM fact_payment_event f WHERE f.debtor_token = p.party_token)   AS outbound_events
FROM dim_party p;
