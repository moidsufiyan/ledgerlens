CREATE SCHEMA IF NOT EXISTS analytics;

CREATE TABLE IF NOT EXISTS analytics.customers (
    customer_id BIGSERIAL PRIMARY KEY,
    company_name TEXT NOT NULL,
    segment TEXT NOT NULL CHECK (segment IN ('startup', 'mid_market', 'enterprise')),
    region TEXT NOT NULL,
    account_owner TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_customers_segment
    ON analytics.customers (segment);
CREATE INDEX IF NOT EXISTS idx_customers_region
    ON analytics.customers (region);

CREATE TABLE IF NOT EXISTS analytics.subscriptions (
    subscription_id BIGSERIAL PRIMARY KEY,
    customer_id BIGINT NOT NULL REFERENCES analytics.customers (customer_id) ON DELETE CASCADE,
    plan_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('trialing', 'active', 'past_due', 'canceled')),
    mrr_cents INTEGER NOT NULL CHECK (mrr_cents >= 0),
    seats INTEGER NOT NULL CHECK (seats > 0),
    started_at DATE NOT NULL,
    canceled_at DATE
);

CREATE INDEX IF NOT EXISTS idx_subscriptions_customer_id
    ON analytics.subscriptions (customer_id);
CREATE INDEX IF NOT EXISTS idx_subscriptions_status
    ON analytics.subscriptions (status);

CREATE TABLE IF NOT EXISTS analytics.invoices (
    invoice_id BIGSERIAL PRIMARY KEY,
    subscription_id BIGINT NOT NULL REFERENCES analytics.subscriptions (subscription_id) ON DELETE CASCADE,
    customer_id BIGINT NOT NULL REFERENCES analytics.customers (customer_id) ON DELETE CASCADE,
    invoice_number TEXT NOT NULL UNIQUE,
    amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
    status TEXT NOT NULL CHECK (status IN ('draft', 'open', 'paid', 'void', 'uncollectible')),
    issued_at DATE NOT NULL,
    due_at DATE NOT NULL,
    paid_at DATE
);

CREATE INDEX IF NOT EXISTS idx_invoices_customer_id
    ON analytics.invoices (customer_id);
CREATE INDEX IF NOT EXISTS idx_invoices_subscription_id
    ON analytics.invoices (subscription_id);
CREATE INDEX IF NOT EXISTS idx_invoices_status_due_at
    ON analytics.invoices (status, due_at);
CREATE INDEX IF NOT EXISTS idx_invoices_issued_at
    ON analytics.invoices (issued_at);

CREATE TABLE IF NOT EXISTS analytics.cloud_usage_daily (
    usage_id BIGSERIAL PRIMARY KEY,
    customer_id BIGINT NOT NULL REFERENCES analytics.customers (customer_id) ON DELETE CASCADE,
    usage_date DATE NOT NULL,
    service_name TEXT NOT NULL,
    region TEXT NOT NULL,
    usage_units NUMERIC(14, 4) NOT NULL CHECK (usage_units >= 0),
    cost_cents INTEGER NOT NULL CHECK (cost_cents >= 0),
    UNIQUE (customer_id, usage_date, service_name, region)
);

CREATE INDEX IF NOT EXISTS idx_cloud_usage_daily_usage_date
    ON analytics.cloud_usage_daily (usage_date);
CREATE INDEX IF NOT EXISTS idx_cloud_usage_daily_customer_date
    ON analytics.cloud_usage_daily (customer_id, usage_date);
CREATE INDEX IF NOT EXISTS idx_cloud_usage_daily_service
    ON analytics.cloud_usage_daily (service_name);

CREATE TABLE IF NOT EXISTS analytics.deployments (
    deployment_id BIGSERIAL PRIMARY KEY,
    customer_id BIGINT REFERENCES analytics.customers (customer_id) ON DELETE SET NULL,
    service_name TEXT NOT NULL,
    environment TEXT NOT NULL CHECK (environment IN ('staging', 'production')),
    version TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('succeeded', 'failed', 'rolled_back')),
    deployed_by TEXT NOT NULL,
    deployed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    duration_seconds INTEGER NOT NULL CHECK (duration_seconds >= 0)
);

CREATE INDEX IF NOT EXISTS idx_deployments_customer_id
    ON analytics.deployments (customer_id);
CREATE INDEX IF NOT EXISTS idx_deployments_deployed_at
    ON analytics.deployments (deployed_at);
CREATE INDEX IF NOT EXISTS idx_deployments_service_env
    ON analytics.deployments (service_name, environment);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ledger_readonly') THEN
        CREATE ROLE ledger_readonly WITH LOGIN PASSWORD 'LedgerReadOnly_2026!';
    END IF;
END
$$;

REVOKE CREATE ON SCHEMA public FROM ledger_readonly;
GRANT USAGE ON SCHEMA analytics TO ledger_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA analytics TO ledger_readonly;
ALTER DEFAULT PRIVILEGES IN SCHEMA analytics GRANT SELECT ON TABLES TO ledger_readonly;
ALTER ROLE ledger_readonly SET statement_timeout = '5s';
