-- These checks should be run after loading a sample batch.
-- The results must match output/pipeline_report.json for the same input.
SELECT rail, currency, payment_count, total_amount, successful_events
FROM gold.payment_reconciliation
ORDER BY rail, currency;

SELECT disposition, message_count
FROM gold.data_quality_summary
ORDER BY disposition;

SELECT COUNT(*) AS screening_review_count
FROM gold.screening_review
WHERE disposition = 'review';

