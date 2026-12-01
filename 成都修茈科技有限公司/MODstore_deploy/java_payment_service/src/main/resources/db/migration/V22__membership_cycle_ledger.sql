-- Additive, dormant contract support. No SKU, price, historical grant or cash is changed.
ALTER TABLE plan_templates ADD COLUMN IF NOT EXISTS membership_contract_json TEXT DEFAULT '';
ALTER TABLE user_plans ADD COLUMN IF NOT EXISTS membership_contract_json TEXT DEFAULT '';
ALTER TABLE orders ADD COLUMN IF NOT EXISTS membership_contract_json TEXT DEFAULT '';
ALTER TABLE transactions ADD COLUMN IF NOT EXISTS credit_source VARCHAR(16) NOT NULL DEFAULT 'cash';
ALTER TABLE transactions ADD COLUMN IF NOT EXISTS expires_at TIMESTAMP;
ALTER TABLE transactions ADD COLUMN IF NOT EXISTS remaining_amount NUMERIC(12, 2);
ALTER TABLE transactions ADD COLUMN IF NOT EXISTS allocation_json TEXT DEFAULT '{}';
CREATE INDEX IF NOT EXISTS ix_transactions_member_lots ON transactions(user_id, txn_type, expires_at);
