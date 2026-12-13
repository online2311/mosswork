-- Cost columns, usage billing projection, and the plugin:voice split.
-- ADD COLUMN lines are applied idempotently before the rest of this script.

ALTER TABLE model_pricing ADD COLUMN cost_input_micro_cny_per_1m INTEGER;
ALTER TABLE model_pricing ADD COLUMN cost_output_micro_cny_per_1m INTEGER;
ALTER TABLE model_pricing ADD COLUMN cost_cache_read_micro_cny_per_1m INTEGER;
ALTER TABLE model_pricing ADD COLUMN cost_cache_write_micro_cny_per_1m INTEGER;
ALTER TABLE model_pricing ADD COLUMN unit TEXT NOT NULL DEFAULT 'token_1m';
ALTER TABLE model_pricing ADD COLUMN unit_price_micro_cny INTEGER;
ALTER TABLE model_pricing ADD COLUMN cost_unit_price_micro_cny INTEGER;
ALTER TABLE model_pricing ADD COLUMN hold_cap_micro_cny INTEGER;
ALTER TABLE model_pricing ADD COLUMN effective_to INTEGER;
ALTER TABLE model_pricing ADD COLUMN locked_at INTEGER;
ALTER TABLE model_pricing ADD COLUMN currency_note TEXT;
ALTER TABLE model_pricing ADD COLUMN version_note TEXT;

ALTER TABLE usage_log ADD COLUMN billing_status TEXT;
ALTER TABLE usage_log ADD COLUMN billing_error TEXT;
ALTER TABLE usage_log ADD COLUMN sell_micro_cny INTEGER;
ALTER TABLE usage_log ADD COLUMN cost_micro_cny INTEGER;
ALTER TABLE usage_log ADD COLUMN pricing_id INTEGER;

ALTER TABLE prepaid_card_batches ADD COLUMN exported_at INTEGER;

ALTER TABLE payment_transactions ADD COLUMN channel_status TEXT NOT NULL DEFAULT 'unknown';

UPDATE model_pricing
SET locked_at = created_at
WHERE locked_at IS NULL
  AND id IN (SELECT DISTINCT pricing_id FROM credit_ledger WHERE pricing_id IS NOT NULL);

INSERT INTO model_pricing(
  model_ref, input_micro_cny_per_1m, output_micro_cny_per_1m,
  cache_read_micro_cny_per_1m, cache_write_micro_cny_per_1m,
  effective_from, enabled, updated_by, created_at, updated_at,
  cost_input_micro_cny_per_1m, cost_output_micro_cny_per_1m,
  cost_cache_read_micro_cny_per_1m, cost_cache_write_micro_cny_per_1m,
  unit, unit_price_micro_cny, cost_unit_price_micro_cny, hold_cap_micro_cny,
  effective_to, locked_at, currency_note, version_note
)
SELECT
  replacement.model_ref, src.input_micro_cny_per_1m, src.output_micro_cny_per_1m,
  src.cache_read_micro_cny_per_1m, src.cache_write_micro_cny_per_1m,
  src.effective_from, src.enabled, src.updated_by, src.created_at, src.updated_at,
  src.cost_input_micro_cny_per_1m, src.cost_output_micro_cny_per_1m,
  src.cost_cache_read_micro_cny_per_1m, src.cost_cache_write_micro_cny_per_1m,
  src.unit, src.unit_price_micro_cny, src.cost_unit_price_micro_cny, src.hold_cap_micro_cny,
  src.effective_to, NULL, src.currency_note, 'split from plugin:voice'
FROM model_pricing AS src
JOIN (
  SELECT 'plugin:asr' AS model_ref
  UNION ALL
  SELECT 'plugin:tts'
) AS replacement
WHERE src.model_ref = 'plugin:voice'
  AND NOT EXISTS (
    SELECT 1 FROM model_pricing AS existing
    WHERE existing.model_ref = replacement.model_ref
      AND existing.effective_from = src.effective_from
  );

UPDATE usage_log
SET billing_status = 'settled'
WHERE billing_status IS NULL
  AND id IN (SELECT usage_log_id FROM credit_ledger WHERE usage_log_id IS NOT NULL);

UPDATE usage_log
SET billing_status = 'free'
WHERE billing_status IS NULL
  AND user_id NOT IN (
    SELECT user_id FROM user_policies
    WHERE name = 'credit_billing' AND enabled = 1 AND value = '1'
  );

UPDATE usage_log
SET billing_status = 'failed'
WHERE billing_status IS NULL;

CREATE TABLE IF NOT EXISTS credit_approval_requests (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  kind          TEXT NOT NULL,
  target_type   TEXT NOT NULL,
  target_id     INTEGER NOT NULL,
  status        TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'approved', 'rejected')),
  requested_by  INTEGER NOT NULL,
  payload_json  TEXT NOT NULL DEFAULT '{}',
  created_at    INTEGER NOT NULL,
  resolved_by   INTEGER,
  resolved_at   INTEGER
);

UPDATE _schema_version SET version = 45;
