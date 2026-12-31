-- target: core
-- A guest may pay before they have an account. Keep a durable, one-use
-- claim ledger; never treat a browser return URL as proof of payment.
CREATE TABLE IF NOT EXISTS fc27_guest_purchases (
    purchase_id TEXT PRIMARY KEY,
    claim_digest TEXT NOT NULL UNIQUE,
    price_id TEXT NOT NULL,
    stripe_session_id TEXT UNIQUE,
    stripe_payment_intent_id TEXT UNIQUE,
    receipt_email_digest TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    paid_at TIMESTAMPTZ,
    failed_at TIMESTAMPTZ,
    claimed_at TIMESTAMPTZ,
    claimed_user_id TEXT,
    CHECK ((claimed_at IS NULL) = (claimed_user_id IS NULL)),
    CHECK (claimed_at IS NULL OR paid_at IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS fc27_guest_receipt_recovery_idx
    ON fc27_guest_purchases (receipt_email_digest, paid_at)
    WHERE paid_at IS NOT NULL AND claimed_at IS NULL;
