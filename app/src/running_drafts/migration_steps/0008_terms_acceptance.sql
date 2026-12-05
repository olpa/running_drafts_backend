ALTER TABLE users ADD COLUMN accepted_terms_date TEXT;
ALTER TABLE users ADD COLUMN terms_accepted_at_ms INTEGER
    CHECK ((accepted_terms_date IS NULL AND terms_accepted_at_ms IS NULL)
        OR (accepted_terms_date IS NOT NULL AND terms_accepted_at_ms IS NOT NULL
            AND terms_accepted_at_ms >= 0));

ALTER TABLE application_sessions ADD COLUMN accepted_terms_date TEXT;

ALTER TABLE oidc_login_attempts ADD COLUMN accepted_terms INTEGER NOT NULL DEFAULT 0
    CHECK (accepted_terms IN (0, 1));
