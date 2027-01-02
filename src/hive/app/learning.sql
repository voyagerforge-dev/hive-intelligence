-- Each learner's own progress in published courses. Every row belongs to the sign-in subject
-- that wrote it, and only that subject reads or changes it. No policy lets an administrator in:
-- progress is private from the people who run the Hive. Nothing a learner typed is stored.
CREATE TABLE IF NOT EXISTS hive_app.learning_marks (
    subject text NOT NULL CHECK (subject <> ''),
    course_id text NOT NULL,
    question_id text NOT NULL,
    item_hash text NOT NULL,        -- of the question as answered; a rewritten one starts afresh
    card jsonb NOT NULL,            -- the FSRS card
    due timestamptz NOT NULL,
    first_try boolean NOT NULL,     -- the latest answer was right at once, without a hint
    answered_at timestamptz NOT NULL,
    PRIMARY KEY (subject, course_id, question_id)
);
CREATE TABLE IF NOT EXISTS hive_app.learning_lessons (
    subject text NOT NULL CHECK (subject <> ''),
    course_id text NOT NULL,
    lesson text NOT NULL,
    completed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (subject, course_id, lesson)
);
CREATE TABLE IF NOT EXISTS hive_app.learning_tours (
    subject text NOT NULL CHECK (subject <> ''),
    course_id text NOT NULL,
    visited jsonb NOT NULL DEFAULT '[]',  -- stop titles, which survive renumbering
    current_stop text,
    PRIMARY KEY (subject, course_id)
);
-- The practice round a learner is part way through, so that a reload neither loses nor repeats it.
CREATE TABLE IF NOT EXISTS hive_app.learning_rounds (
    subject text NOT NULL CHECK (subject <> ''),
    course_id text NOT NULL,
    state jsonb NOT NULL,
    PRIMARY KEY (subject, course_id)
);
CREATE TABLE IF NOT EXISTS hive_app.learning_flags (
    subject text NOT NULL CHECK (subject <> ''),
    course_id text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('lesson', 'question')),
    item_id text NOT NULL,
    item_hash text NOT NULL,        -- a flag ends when the flagged text is rewritten
    flagged_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (subject, course_id, kind, item_id)
);

DO $$
DECLARE name text;
BEGIN
    FOREACH name IN ARRAY ARRAY['learning_marks', 'learning_lessons', 'learning_tours',
                                'learning_rounds', 'learning_flags'] LOOP
        EXECUTE format('ALTER TABLE hive_app.%I ENABLE ROW LEVEL SECURITY', name);
        EXECUTE format('ALTER TABLE hive_app.%I FORCE ROW LEVEL SECURITY', name);
        EXECUTE format('DROP POLICY IF EXISTS learner_only ON hive_app.%I', name);
        EXECUTE format($policy$CREATE POLICY learner_only ON hive_app.%I
            USING (subject = current_setting('hive_app.subject', true))
            WITH CHECK (subject = current_setting('hive_app.subject', true))$policy$, name);
    END LOOP;
END $$;

-- The Overview counts flags by item. Only that count sets this, and it returns no subject.
DROP POLICY IF EXISTS flag_totals ON hive_app.learning_flags;
CREATE POLICY flag_totals ON hive_app.learning_flags FOR SELECT
    USING (current_setting('hive_app.learning_totals', true) = 'yes');
