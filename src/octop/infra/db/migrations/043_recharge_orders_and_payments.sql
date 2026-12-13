-- Recharge orders, payment events, and refunds.
-- card_id is unique but not a foreign key: prepaid_cards is created in 044.

CREATE TABLE IF NOT EXISTS recharge_orders (
  id                    INTEGER PRIMARY KEY AUTOINCREMENT,
  order_no              TEXT NOT NULL UNIQUE,
  user_id               INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  channel               TEXT NOT NULL CHECK (channel IN ('online', 'offline', 'card', 'corporate_batch')),
  method                TEXT NOT NULL,
  trigger               TEXT NOT NULL DEFAULT 'manual' CHECK (trigger IN ('manual', 'auto')),
  currency              TEXT NOT NULL DEFAULT 'CNY',
  paid_amount_micro_cny INTEGER NOT NULL CHECK (paid_amount_micro_cny >= 0),
  principal_micro_cny   INTEGER NOT NULL CHECK (principal_micro_cny > 0),
  bonus_micro_cny       INTEGER NOT NULL DEFAULT 0 CHECK (bonus_micro_cny >= 0),
  bonus_valid_days      INTEGER,
  cost_basis_ppm        INTEGER NOT NULL DEFAULT 1000000 CHECK (cost_basis_ppm BETWEEN 0 AND 1000000),
  refunded_micro_cny    INTEGER NOT NULL DEFAULT 0 CHECK (refunded_micro_cny >= 0),
  status                TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
                          'pending', 'paid', 'credited', 'refunding', 'partially_refunded',
                          'refunded', 'voided', 'closed'
                        )),
  payment_ref           TEXT UNIQUE,
  card_id               INTEGER UNIQUE,
  proof_file_ids_json   TEXT NOT NULL DEFAULT '[]',
  payer_name            TEXT,
  idempotency_key       TEXT NOT NULL UNIQUE,
  batch_no              TEXT,
  approval_id           INTEGER,
  reversal_of_order_id  INTEGER REFERENCES recharge_orders(id) ON DELETE RESTRICT,
  note                  TEXT,
  created_by            INTEGER REFERENCES users(id) ON DELETE SET NULL,
  paid_confirmed_by     INTEGER REFERENCES users(id) ON DELETE SET NULL,
  expire_at             INTEGER,
  created_at            INTEGER NOT NULL,
  paid_at               INTEGER,
  credited_at           INTEGER,
  closed_at             INTEGER,
  voided_at             INTEGER,
  updated_at            INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recharge_orders_user_time
  ON recharge_orders(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_recharge_orders_pending
  ON recharge_orders(status, expire_at) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS payment_transactions (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id        INTEGER NOT NULL REFERENCES recharge_orders(id) ON DELETE RESTRICT,
  provider        TEXT NOT NULL,
  provider_txn_id TEXT,
  kind            TEXT NOT NULL CHECK (kind IN ('payment', 'refund')),
  amount_minor    INTEGER NOT NULL,
  currency        TEXT NOT NULL,
  status          TEXT NOT NULL,
  raw_json        TEXT NOT NULL DEFAULT '{}',
  created_at      INTEGER NOT NULL,
  updated_at      INTEGER NOT NULL,
  UNIQUE (provider, provider_txn_id, kind)
);

CREATE TABLE IF NOT EXISTS payment_webhook_events (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  provider    TEXT NOT NULL,
  event_id    TEXT NOT NULL,
  order_no    TEXT,
  verified    INTEGER NOT NULL CHECK (verified IN (0, 1)),
  result      TEXT NOT NULL,
  received_at INTEGER NOT NULL,
  UNIQUE (provider, event_id)
);

CREATE TABLE IF NOT EXISTS credit_refunds (
  id                       INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id                 INTEGER NOT NULL REFERENCES recharge_orders(id) ON DELETE RESTRICT,
  user_id                  INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  amount_micro_cny         INTEGER NOT NULL CHECK (amount_micro_cny > 0),
  bonus_clawback_micro_cny INTEGER NOT NULL DEFAULT 0,
  payout_method            TEXT NOT NULL DEFAULT 'original'
                           CHECK (payout_method IN ('original', 'offline', 'reversal')),
  status                   TEXT NOT NULL DEFAULT 'requested'
                           CHECK (status IN ('requested', 'approved', 'processing', 'paid', 'rejected', 'failed')),
  reason                   TEXT NOT NULL,
  refund_no                TEXT NOT NULL UNIQUE,
  payout_ref               TEXT,
  idempotency_key          TEXT NOT NULL UNIQUE,
  requested_by             INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  approved_by              INTEGER REFERENCES users(id) ON DELETE SET NULL,
  identity_verified        INTEGER NOT NULL DEFAULT 0 CHECK (identity_verified IN (0, 1)),
  payee_name               TEXT,
  invoice_reversal         INTEGER NOT NULL DEFAULT 0 CHECK (invoice_reversal IN (0, 1)),
  created_at               INTEGER NOT NULL,
  approved_at              INTEGER,
  paid_at                  INTEGER
);

UPDATE _schema_version SET version = 43;
