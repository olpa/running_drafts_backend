ALTER TABLE billing_checkout_attempts ADD COLUMN operator_repaired INTEGER NOT NULL
    DEFAULT 0 CHECK (operator_repaired IN (0, 1));
