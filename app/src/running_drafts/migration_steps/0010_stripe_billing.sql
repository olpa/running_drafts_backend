CREATE TABLE billing_accounts (
    account_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    stripe_customer_id TEXT UNIQUE,
    current_attempt_id TEXT,
    revision INTEGER NOT NULL DEFAULT 0,
    access_state TEXT CHECK (access_state IN ('provisional', 'paid', 'grace')),
    access_until_ms INTEGER,
    paid_until_ms INTEGER,
    paid_invoice_id TEXT,
    refunded_invoice_id TEXT,
    refund_pending INTEGER NOT NULL DEFAULT 0 CHECK (refund_pending IN (0, 1)),
    cancel_at_period_end INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE billing_checkout_attempts (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES billing_accounts(account_id) ON DELETE CASCADE,
    created_at_ms INTEGER NOT NULL,
    price_id TEXT NOT NULL,
    terms_version TEXT NOT NULL,
    stripe_session_id TEXT UNIQUE,
    stripe_subscription_id TEXT UNIQUE,
    state TEXT NOT NULL CHECK (state IN ('open', 'processing', 'paid', 'closed')),
    verified_terms_at_ms INTEGER
);

CREATE UNIQUE INDEX billing_one_pending_attempt ON billing_checkout_attempts(account_id)
    WHERE state IN ('open', 'processing');

CREATE TABLE billing_events (
    stripe_event_id TEXT PRIMARY KEY,
    first_received_ms INTEGER NOT NULL,
    processed INTEGER NOT NULL DEFAULT 0 CHECK (processed IN (0, 1))
);
