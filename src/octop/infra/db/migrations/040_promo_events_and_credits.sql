-- External event registration (one-card-one-code), phone SMS auth,
-- model pricing, and micro-CNY credit wallet & ledger.
-- Schema 40: PRD migration 040, applied after the shipped 039 dialog-credentials migration.
-- users(id) foreign keys use ON DELETE RESTRICT so wallet rows cannot be
-- erased by a physical user delete. Accounts with credits are soft-disabled.

ALTER TABLE users ADD COLUMN phone TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_phone_unique
  ON users(phone) WHERE phone IS NOT NULL;

CREATE TABLE IF NOT EXISTS phone_sms_codes (
  phone         TEXT NOT NULL,
  purpose       TEXT NOT NULL CHECK (purpose IN ('login', 'event_claim')),
  code_hash     TEXT NOT NULL,
  created_at    INTEGER NOT NULL,
  expires_at    INTEGER NOT NULL,
  attempts      INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (phone, purpose)
);

CREATE TABLE IF NOT EXISTS phone_sms_sends (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  phone         TEXT NOT NULL,
  purpose       TEXT NOT NULL,
  client_ip     TEXT NOT NULL DEFAULT '',
  sent_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_phone_sms_sends_phone_time
  ON phone_sms_sends(phone, sent_at DESC);
CREATE INDEX IF NOT EXISTS idx_phone_sms_sends_ip_time
  ON phone_sms_sends(client_ip, sent_at DESC);

CREATE TABLE IF NOT EXISTS promo_campaigns (
  id                     INTEGER PRIMARY KEY AUTOINCREMENT,
  slug                   TEXT NOT NULL UNIQUE,
  name                   TEXT NOT NULL,
  subtitle               TEXT,
  amount_micro_cny       INTEGER NOT NULL CHECK (amount_micro_cny > 0),
  valid_days             INTEGER NOT NULL DEFAULT 365 CHECK (valid_days > 0),
  grant_model_refs_json  TEXT NOT NULL DEFAULT '[]',
  grant_role_id          TEXT,
  max_claims_per_user    INTEGER NOT NULL DEFAULT 1 CHECK (max_claims_per_user > 0),
  auto_redeem_on_claim   INTEGER NOT NULL DEFAULT 1 CHECK (auto_redeem_on_claim IN (0, 1)),
  require_credit_billing INTEGER NOT NULL DEFAULT 1 CHECK (require_credit_billing IN (0, 1)),
  status                 TEXT NOT NULL DEFAULT 'draft'
                         CHECK (status IN ('draft', 'active', 'paused', 'ended')),
  starts_at              INTEGER,
  ends_at                INTEGER,
  created_by             INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  created_at             INTEGER NOT NULL,
  updated_at             INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS promo_vouchers (
  id                    INTEGER PRIMARY KEY AUTOINCREMENT,
  campaign_id           INTEGER NOT NULL REFERENCES promo_campaigns(id) ON DELETE CASCADE,
  batch_no              TEXT NOT NULL,
  qr_token              TEXT NOT NULL UNIQUE,
  voucher_code          TEXT NOT NULL UNIQUE,
  status                TEXT NOT NULL DEFAULT 'unclaimed'
                        CHECK (status IN ('unclaimed', 'claimed', 'redeemed', 'expired', 'revoked')),
  claimed_by_user_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
  claimed_phone         TEXT,
  claimed_at            INTEGER,
  redeemed_at           INTEGER,
  revoked_at            INTEGER,
  revoked_by            INTEGER REFERENCES users(id) ON DELETE SET NULL,
  note                  TEXT,
  created_at            INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_promo_vouchers_campaign_status
  ON promo_vouchers(campaign_id, status);
CREATE INDEX IF NOT EXISTS idx_promo_vouchers_claimed_user
  ON promo_vouchers(claimed_by_user_id, status);
CREATE INDEX IF NOT EXISTS idx_promo_vouchers_batch
  ON promo_vouchers(campaign_id, batch_no);

CREATE TABLE IF NOT EXISTS model_pricing (
  id                           INTEGER PRIMARY KEY AUTOINCREMENT,
  model_ref                    TEXT NOT NULL,
  input_micro_cny_per_1m       INTEGER NOT NULL CHECK (input_micro_cny_per_1m >= 0),
  output_micro_cny_per_1m      INTEGER NOT NULL CHECK (output_micro_cny_per_1m >= 0),
  cache_read_micro_cny_per_1m  INTEGER NOT NULL DEFAULT 0 CHECK (cache_read_micro_cny_per_1m >= 0),
  cache_write_micro_cny_per_1m INTEGER NOT NULL DEFAULT 0 CHECK (cache_write_micro_cny_per_1m >= 0),
  effective_from               INTEGER NOT NULL,
  enabled                      INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
  updated_by                   INTEGER REFERENCES users(id) ON DELETE SET NULL,
  created_at                   INTEGER NOT NULL,
  updated_at                   INTEGER NOT NULL,
  UNIQUE (model_ref, effective_from)
);
CREATE INDEX IF NOT EXISTS idx_model_pricing_lookup
  ON model_pricing(model_ref, enabled, effective_from DESC);

CREATE TABLE IF NOT EXISTS credit_grants (
  id                  INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id             INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  campaign_id         INTEGER REFERENCES promo_campaigns(id) ON DELETE SET NULL,
  voucher_id          INTEGER UNIQUE REFERENCES promo_vouchers(id) ON DELETE SET NULL,
  source              TEXT NOT NULL CHECK (source IN ('voucher', 'manual_adjust')),
  initial_micro_cny   INTEGER NOT NULL CHECK (initial_micro_cny > 0),
  remaining_micro_cny INTEGER NOT NULL CHECK (remaining_micro_cny >= 0),
  expires_at          INTEGER NOT NULL,
  expired_at          INTEGER,
  created_at          INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_credit_grants_user_active
  ON credit_grants(user_id, expires_at ASC) WHERE remaining_micro_cny > 0 AND expired_at IS NULL;

CREATE TABLE IF NOT EXISTS credit_ledger (
  id                      INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id                 INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  grant_id                INTEGER REFERENCES credit_grants(id) ON DELETE SET NULL,
  campaign_id             INTEGER REFERENCES promo_campaigns(id) ON DELETE SET NULL,
  usage_log_id            INTEGER REFERENCES usage_log(id) ON DELETE SET NULL,
  kind                    TEXT NOT NULL CHECK (kind IN ('redeem', 'consume', 'expire', 'adjust')),
  delta_micro_cny         INTEGER NOT NULL,
  balance_after_micro_cny INTEGER NOT NULL,
  model_ref               TEXT,
  pricing_id              INTEGER REFERENCES model_pricing(id) ON DELETE SET NULL,
  meta_json               TEXT NOT NULL DEFAULT '{}',
  created_at              INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_credit_ledger_user_time
  ON credit_ledger(user_id, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_credit_ledger_campaign_time
  ON credit_ledger(campaign_id, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_credit_ledger_usage_unique
  ON credit_ledger(usage_log_id, grant_id) WHERE usage_log_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS promo_handoff_tokens (
  token_hash    TEXT PRIMARY KEY,
  user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  phone         TEXT NOT NULL,
  voucher_code  TEXT,
  created_at    INTEGER NOT NULL,
  expires_at    INTEGER NOT NULL,
  consumed_at   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_promo_handoff_user
  ON promo_handoff_tokens(user_id, expires_at DESC);

UPDATE _schema_version SET version = 40;
