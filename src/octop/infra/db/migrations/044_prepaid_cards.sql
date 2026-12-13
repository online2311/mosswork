-- Prepaid cards. The redeem window default is three years (Q8).

CREATE TABLE IF NOT EXISTS channel_partners (
  id                     INTEGER PRIMARY KEY AUTOINCREMENT,
  name                   TEXT NOT NULL,
  settlement             TEXT NOT NULL CHECK (settlement IN ('prepaid', 'net_terms')),
  discount_ppm           INTEGER NOT NULL DEFAULT 1000000,
  credit_limit_micro_cny INTEGER NOT NULL DEFAULT 0,
  contact_json           TEXT NOT NULL DEFAULT '{}',
  status                 TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended')),
  created_at             INTEGER NOT NULL,
  updated_at             INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS prepaid_card_batches (
  id                   INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_no             TEXT NOT NULL UNIQUE,
  brand_code           TEXT NOT NULL,
  face_value_micro_cny INTEGER NOT NULL CHECK (face_value_micro_cny > 0),
  sale_price_micro_cny INTEGER NOT NULL CHECK (sale_price_micro_cny >= 0),
  bonus_micro_cny      INTEGER NOT NULL DEFAULT 0,
  bonus_valid_days     INTEGER,
  quantity             INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 100000),
  redeem_window_days   INTEGER NOT NULL DEFAULT 1095 CHECK (redeem_window_days >= 1095),
  sales_channel        TEXT NOT NULL CHECK (sales_channel IN ('direct', 'partner', 'gift')),
  partner_id           INTEGER REFERENCES channel_partners(id) ON DELETE RESTRICT,
  payment_status       TEXT NOT NULL DEFAULT 'unpaid'
                       CHECK (payment_status IN ('unpaid', 'partially_paid', 'paid', 'not_applicable')),
  status               TEXT NOT NULL DEFAULT 'draft'
                       CHECK (status IN ('draft', 'approved', 'exported', 'closed')),
  export_count         INTEGER NOT NULL DEFAULT 0,
  created_by           INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  approved_by          INTEGER REFERENCES users(id) ON DELETE SET NULL,
  created_at           INTEGER NOT NULL,
  updated_at           INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS prepaid_cards (
  id                  INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id            INTEGER NOT NULL REFERENCES prepaid_card_batches(id) ON DELETE RESTRICT,
  card_no             TEXT NOT NULL UNIQUE,
  pin_hash            TEXT NOT NULL,
  status              TEXT NOT NULL DEFAULT 'draft' CHECK (status IN (
                        'draft', 'inactive', 'active', 'redeemed', 'frozen', 'voided', 'expired'
                      )),
  frozen_from_status  TEXT,
  stock_out_id        INTEGER,
  activated_at        INTEGER,
  redeem_deadline     INTEGER,
  redeemed_by_user_id INTEGER REFERENCES users(id) ON DELETE RESTRICT,
  redeemed_at         INTEGER,
  recharge_order_id   INTEGER UNIQUE REFERENCES recharge_orders(id) ON DELETE RESTRICT,
  replaced_by_card_id INTEGER,
  pin_fail_count      INTEGER NOT NULL DEFAULT 0,
  note                TEXT,
  created_at          INTEGER NOT NULL,
  updated_at          INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_prepaid_cards_batch_status ON prepaid_cards(batch_id, status);

CREATE TABLE IF NOT EXISTS prepaid_card_stock_outs (
  id                         INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id                   INTEGER NOT NULL REFERENCES prepaid_card_batches(id) ON DELETE RESTRICT,
  card_no_from               TEXT NOT NULL,
  card_no_to                 TEXT NOT NULL,
  quantity                   INTEGER NOT NULL,
  receiver                   TEXT NOT NULL,
  partner_id                 INTEGER,
  amount_received_micro_cny  INTEGER NOT NULL DEFAULT 0,
  created_by                 INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  approved_by                INTEGER REFERENCES users(id) ON DELETE SET NULL,
  created_at                 INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS prepaid_card_redeem_attempts (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id    INTEGER,
  client_ip  TEXT NOT NULL,
  card_no    TEXT,
  success    INTEGER NOT NULL CHECK (success IN (0, 1)),
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_card_attempts_user
  ON prepaid_card_redeem_attempts(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_card_attempts_ip
  ON prepaid_card_redeem_attempts(client_ip, created_at DESC);

UPDATE _schema_version SET version = 44;
