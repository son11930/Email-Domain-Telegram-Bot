-- Apply once to an existing PostgreSQL database before deploying dual-platform & payment gateway support.
BEGIN;

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS platform VARCHAR(20) NOT NULL DEFAULT 'telegram';
CREATE INDEX IF NOT EXISTS ix_users_platform ON users (platform);

ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS platform VARCHAR(20) NOT NULL DEFAULT 'telegram';
CREATE INDEX IF NOT EXISTS ix_orders_platform ON orders (platform);

CREATE TABLE IF NOT EXISTS gateway_topups (
    id VARCHAR(36) PRIMARY KEY,
    gateway_order_id VARCHAR(128) NOT NULL UNIQUE,
    order_ref VARCHAR(128) NOT NULL UNIQUE,
    user_id BIGINT NOT NULL REFERENCES users(id),
    platform VARCHAR(20) NOT NULL DEFAULT 'telegram',
    payment_method VARCHAR(30) NOT NULL DEFAULT 'BANK_TRANSFER',
    currency VARCHAR(10) NOT NULL DEFAULT 'THB',
    amount_satang BIGINT,
    amount_units BIGINT NOT NULL DEFAULT 0,
    credited_units BIGINT NOT NULL CHECK (credited_units > 0),
    status VARCHAR(24) NOT NULL DEFAULT 'pending',
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
    paid_at TIMESTAMP WITH TIME ZONE
);

CREATE INDEX IF NOT EXISTS ix_gateway_topups_user_id ON gateway_topups (user_id);
CREATE INDEX IF NOT EXISTS ix_gateway_topups_platform ON gateway_topups (platform);
CREATE INDEX IF NOT EXISTS ix_gateway_topups_status ON gateway_topups (status);
CREATE INDEX IF NOT EXISTS ix_gateway_topups_status_paid_at ON gateway_topups (status, paid_at);

COMMIT;
