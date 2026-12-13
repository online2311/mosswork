-- Cost columns, usage billing projection, and the plugin:voice split.

ALTER TABLE model_pricing ADD COLUMN IF NOT EXISTS cost_input_micro_cny_per_1m BIGINT;
ALTER TABLE model_pricing ADD COLUMN IF NOT EXISTS cost_output_micro_cny_per_1m BIGINT;
ALTER TABLE model_pricing ADD COLUMN IF NOT EXISTS cost_cache_read_micro_cny_per_1m BIGINT;
ALTER TABLE model_pricing ADD COLUMN IF NOT EXISTS cost_cache_write_micro_cny_per_1m BIGINT;
ALTER TABLE model_pricing ADD COLUMN IF NOT EXISTS unit TEXT NOT NULL DEFAULT 'token_1m';
ALTER TABLE model_pricing ADD COLUMN IF NOT EXISTS unit_price_micro_cny BIGINT;
ALTER TABLE model_pricing ADD COLUMN IF NOT EXISTS cost_unit_price_micro_cny BIGINT;
ALTER TABLE model_pricing ADD COLUMN IF NOT EXISTS hold_cap_micro_cny BIGINT;
ALTER TABLE model_pricing ADD COLUMN IF NOT EXISTS effective_to BIGINT;
ALTER TABLE model_pricing ADD COLUMN IF NOT EXISTS locked_at BIGINT;
ALTER TABLE model_pricing ADD COLUMN IF NOT EXISTS currency_note TEXT;
ALTER TABLE model_pricing ADD COLUMN IF NOT EXISTS version_note TEXT;

ALTER TABLE usage_log ADD COLUMN IF NOT EXISTS billing_status TEXT;
ALTER TABLE usage_log ADD COLUMN IF NOT EXISTS billing_error TEXT;
ALTER TABLE usage_log ADD COLUMN IF NOT EXISTS sell_micro_cny BIGINT;
ALTER TABLE usage_log ADD COLUMN IF NOT EXISTS cost_micro_cny BIGINT;
ALTER TABLE usage_log ADD COLUMN IF NOT EXISTS pricing_id BIGINT;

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
CROSS JOIN (VALUES ('plugin:asr'), ('plugin:tts')) AS replacement(model_ref)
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

ALTER TABLE prepaid_card_batches ADD COLUMN IF NOT EXISTS exported_at BIGINT;

UPDATE _schema_version SET version = 45;
