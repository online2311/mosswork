-- Wallet accounts, request holds, and bucketed grants.
-- recharge_order_id / refund_id are plain columns. Their target tables arrive in 043.
-- New tables are created under their final names so foreign keys do not follow a rename.
-- PRAGMA foreign_keys stays outside the write transaction.

PRAGMA foreign_keys = OFF;

BEGIN;

ALTER TABLE credit_ledger RENAME TO credit_ledger_v41;
ALTER TABLE credit_grants RENAME TO credit_grants_v41;

CREATE TABLE credit_grants (
  id                  INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id             INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  campaign_id         INTEGER REFERENCES promo_campaigns(id) ON DELETE SET NULL,
  voucher_id          INTEGER UNIQUE REFERENCES promo_vouchers(id) ON DELETE SET NULL,
  source              TEXT NOT NULL CHECK (source IN (
                        'voucher', 'manual_adjust', 'topup', 'topup_bonus',
                        'prepaid_card', 'card_bonus', 'compensation', 'credit_line'
                      )),
  initial_micro_cny   INTEGER NOT NULL CHECK (initial_micro_cny > 0),
  remaining_micro_cny INTEGER NOT NULL CHECK (remaining_micro_cny >= 0),
  expires_at          INTEGER NOT NULL,
  expired_at          INTEGER,
  created_at          INTEGER NOT NULL,
  bucket              TEXT NOT NULL DEFAULT 'promo' CHECK (bucket IN ('paid', 'bonus', 'promo', 'comp', 'credit')),
  refundable          INTEGER NOT NULL DEFAULT 0 CHECK (refundable IN (0, 1)),
  priority            INTEGER NOT NULL DEFAULT 0,
  recharge_order_id   INTEGER,
  cost_basis_ppm      INTEGER NOT NULL DEFAULT 1000000 CHECK (cost_basis_ppm BETWEEN 0 AND 1000000)
);

INSERT INTO credit_grants(
  id, user_id, campaign_id, voucher_id, source, initial_micro_cny, remaining_micro_cny,
  expires_at, expired_at, created_at, bucket, refundable, priority, recharge_order_id, cost_basis_ppm
)
SELECT
  id, user_id, campaign_id, voucher_id, source, initial_micro_cny, remaining_micro_cny,
  expires_at, expired_at, created_at,
  CASE source WHEN 'manual_adjust' THEN 'comp' ELSE 'promo' END,
  0, 0, NULL, 1000000
FROM credit_grants_v41;

CREATE TABLE credit_ledger (
  id                      INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id                 INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  grant_id                INTEGER REFERENCES credit_grants(id) ON DELETE SET NULL,
  campaign_id             INTEGER REFERENCES promo_campaigns(id) ON DELETE SET NULL,
  usage_log_id            INTEGER REFERENCES usage_log(id) ON DELETE SET NULL,
  kind                    TEXT NOT NULL CHECK (kind IN (
                          'redeem', 'consume', 'expire', 'adjust', 'topup', 'bonus',
                          'refund', 'debt', 'debt_repay', 'writeoff'
                        )),
  delta_micro_cny         INTEGER NOT NULL,
  balance_after_micro_cny INTEGER NOT NULL,
  model_ref               TEXT,
  pricing_id              INTEGER REFERENCES model_pricing(id) ON DELETE SET NULL,
  meta_json               TEXT NOT NULL DEFAULT '{}',
  created_at              INTEGER NOT NULL,
  bucket                  TEXT,
  cost_micro_cny          INTEGER,
  hold_id                 INTEGER,
  recharge_order_id       INTEGER,
  refund_id               INTEGER
);

INSERT INTO credit_ledger(
  id, user_id, grant_id, campaign_id, usage_log_id, kind, delta_micro_cny,
  balance_after_micro_cny, model_ref, pricing_id, meta_json, created_at,
  bucket, cost_micro_cny, hold_id, recharge_order_id, refund_id
)
SELECT
  l.id, l.user_id, l.grant_id, l.campaign_id, l.usage_log_id, l.kind, l.delta_micro_cny,
  l.balance_after_micro_cny, l.model_ref, l.pricing_id, l.meta_json, l.created_at,
  CASE g.source WHEN 'manual_adjust' THEN 'comp' WHEN 'voucher' THEN 'promo' ELSE NULL END,
  NULL, NULL, NULL, NULL
FROM credit_ledger_v41 l
LEFT JOIN credit_grants_v41 g ON g.id = l.grant_id;

DROP TABLE credit_ledger_v41;
DROP TABLE credit_grants_v41;

CREATE INDEX IF NOT EXISTS idx_credit_grants_user_active
  ON credit_grants(user_id, expires_at ASC) WHERE remaining_micro_cny > 0 AND expired_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_credit_ledger_user_time
  ON credit_ledger(user_id, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_credit_ledger_campaign_time
  ON credit_ledger(campaign_id, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_credit_ledger_usage_unique
  ON credit_ledger(usage_log_id, grant_id) WHERE usage_log_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_credit_ledger_hold_unique
  ON credit_ledger(hold_id, grant_id)
  WHERE hold_id IS NOT NULL AND grant_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_credit_ledger_hold_debt_unique
  ON credit_ledger(hold_id)
  WHERE hold_id IS NOT NULL AND grant_id IS NULL AND kind = 'debt';

CREATE TABLE IF NOT EXISTS credit_accounts (
  user_id                         INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE RESTRICT,
  status                          TEXT NOT NULL DEFAULT 'active'
                                  CHECK (status IN ('active', 'frozen', 'closed')),
  frozen_reason                   TEXT,
  frozen_at                       INTEGER,
  frozen_by                       INTEGER REFERENCES users(id) ON DELETE SET NULL,
  debt_micro_cny                  INTEGER NOT NULL DEFAULT 0 CHECK (debt_micro_cny >= 0),
  reserved_micro_cny              INTEGER NOT NULL DEFAULT 0 CHECK (reserved_micro_cny >= 0),
  auto_freeze_on_debt             INTEGER NOT NULL DEFAULT 0 CHECK (auto_freeze_on_debt IN (0, 1)),
  low_balance_threshold_micro_cny INTEGER,
  daily_cap_micro_cny             INTEGER,
  monthly_cap_micro_cny           INTEGER,
  version                         INTEGER NOT NULL DEFAULT 0,
  created_at                      INTEGER NOT NULL,
  updated_at                      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS credit_holds (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id           INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  request_id        TEXT NOT NULL UNIQUE,
  kind              TEXT NOT NULL CHECK (kind IN ('model', 'plugin', 'legacy_usage')),
  model_ref         TEXT NOT NULL,
  pricing_id        INTEGER REFERENCES model_pricing(id) ON DELETE SET NULL,
  amount_micro_cny  INTEGER NOT NULL
                    CHECK (
                      (kind = 'legacy_usage' AND amount_micro_cny = 0)
                      OR (kind <> 'legacy_usage' AND amount_micro_cny > 0)
                    ),
  turn_key          TEXT,
  status            TEXT NOT NULL DEFAULT 'held'
                    CHECK (status IN ('held', 'settled', 'released', 'expired', 'settlement_failed')),
  settled_micro_cny INTEGER,
  actual_usage_json TEXT,
  retry_count       INTEGER NOT NULL DEFAULT 0,
  last_error        TEXT,
  last_retry_at     INTEGER,
  usage_log_id      INTEGER REFERENCES usage_log(id) ON DELETE SET NULL,
  created_at        INTEGER NOT NULL,
  expires_at        INTEGER NOT NULL,
  closed_at         INTEGER
);
CREATE INDEX IF NOT EXISTS idx_credit_holds_turn
  ON credit_holds(turn_key) WHERE turn_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_credit_holds_retry
  ON credit_holds(status, retry_count, created_at) WHERE status = 'settlement_failed';
CREATE INDEX IF NOT EXISTS idx_credit_holds_user_reserved
  ON credit_holds(user_id, status)
  WHERE status IN ('held', 'settlement_failed');
CREATE INDEX IF NOT EXISTS idx_credit_holds_user_active
  ON credit_holds(user_id) WHERE status = 'held';
CREATE INDEX IF NOT EXISTS idx_credit_holds_expiry
  ON credit_holds(expires_at) WHERE status = 'held';

INSERT INTO credit_accounts(
  user_id, status, debt_micro_cny, reserved_micro_cny, auto_freeze_on_debt,
  version, created_at, updated_at
)
SELECT user_id, 'active', 0, 0, 0, 0,
       CAST(strftime('%s', 'now') AS INTEGER),
       CAST(strftime('%s', 'now') AS INTEGER)
FROM (
  SELECT user_id FROM credit_grants
  UNION
  SELECT user_id FROM user_policies WHERE name = 'credit_billing'
) AS owners
WHERE NOT EXISTS (SELECT 1 FROM credit_accounts a WHERE a.user_id = owners.user_id);

INSERT INTO credit_ledger(
  user_id, grant_id, campaign_id, usage_log_id, kind, delta_micro_cny,
  balance_after_micro_cny, model_ref, pricing_id, meta_json, created_at
)
SELECT
  o.user_id, NULL, NULL, NULL, 'debt', -o.overflow,
  COALESCE((
    SELECT SUM(remaining_micro_cny) FROM credit_grants g
    WHERE g.user_id = o.user_id AND g.expired_at IS NULL
  ), 0),
  NULL, NULL, '{"reason":"historical_overflow","migration":"042"}',
  CAST(strftime('%s', 'now') AS INTEGER)
FROM (
  SELECT user_id,
         SUM(CAST(json_extract(meta_json, '$.overflow_micro_cny') AS INTEGER)) AS overflow
  FROM credit_ledger
  WHERE json_extract(meta_json, '$.overflow_micro_cny') IS NOT NULL
  GROUP BY user_id
  HAVING SUM(CAST(json_extract(meta_json, '$.overflow_micro_cny') AS INTEGER)) > 0
) AS o;

INSERT INTO credit_ledger(
  user_id, grant_id, campaign_id, usage_log_id, kind, delta_micro_cny,
  balance_after_micro_cny, model_ref, pricing_id, meta_json, created_at
)
SELECT
  user_id, NULL, NULL, NULL, 'writeoff', -delta_micro_cny,
  balance_after_micro_cny, NULL, NULL,
  '{"reason":"q5_historical_writeoff","migration":"042"}',
  created_at
FROM credit_ledger
WHERE kind = 'debt' AND meta_json LIKE '%historical_overflow%';

UPDATE _schema_version SET version = 42;

COMMIT;

PRAGMA foreign_key_check;
PRAGMA foreign_keys = ON;
