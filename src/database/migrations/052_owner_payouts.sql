-- Owner payouts: how many stars have already been withdrawn by each owner (Soun / Egor).
-- /dbstats subtracts these from the owner's computed share so the reported amount
-- reflects what is still left to pay out (the withdrawn part is shown as "списано").

CREATE TABLE IF NOT EXISTS owner_payouts (
    id SERIAL PRIMARY KEY,
    recipient TEXT NOT NULL CHECK (recipient IN ('soun', 'egor')),
    amount INTEGER NOT NULL,
    created_by BIGINT,
    created_at TIMESTAMP DEFAULT NOW(),

    CONSTRAINT owner_payouts_amount_positive CHECK (amount > 0)
);

CREATE INDEX IF NOT EXISTS idx_owner_payouts_recipient ON owner_payouts(recipient);
