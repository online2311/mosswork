-- SMS delivery outcome. Existing rows were accepted sends, so the default is ok.
-- Production already applied 040. Do not edit that migration.

ALTER TABLE phone_sms_sends ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'ok';

UPDATE _schema_version SET version = 41;
