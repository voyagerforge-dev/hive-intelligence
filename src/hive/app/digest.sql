-- The claim survives SMTP failure or process exit so an ambiguous delivery cannot repeat.
ALTER TABLE hive_app.seen_people
    ADD COLUMN IF NOT EXISTS unsubscribe_id uuid NOT NULL UNIQUE DEFAULT gen_random_uuid();

CREATE TABLE IF NOT EXISTS hive_app.digest_log (
    subject text NOT NULL,
    local_day date NOT NULL,
    claimed_at timestamptz NOT NULL,
    sent_at timestamptz,
    PRIMARY KEY (subject, local_day)
);

CREATE TABLE IF NOT EXISTS hive_app.digest_scheduler (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    last_run_at timestamptz NOT NULL
);
