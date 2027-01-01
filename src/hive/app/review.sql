-- Reviewer data is scoped to the same project boundary as the card.
ALTER TABLE hive_app.cards
    ADD COLUMN IF NOT EXISTS review_level smallint NOT NULL DEFAULT 1 CHECK (review_level BETWEEN 1 AND 4),
    ADD COLUMN IF NOT EXISTS level_since timestamptz,
    ADD COLUMN IF NOT EXISTS first_pull_at timestamptz,
    ADD COLUMN IF NOT EXISTS review_revision bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS blind_kind text CHECK (blind_kind IN ('random_check', 'decoy', 'audit')),
    ADD COLUMN IF NOT EXISTS checker_output jsonb,
    ADD COLUMN IF NOT EXISTS cleared_findings text[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS submitter_email text,
    ADD COLUMN IF NOT EXISTS publication_pending boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS publication_error text,
    ADD COLUMN IF NOT EXISTS published_id text;

CREATE OR REPLACE FUNCTION hive_app.next_review_revision() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    -- Counting a pull does not invalidate tokens already given to another reviewer.
    IF (to_jsonb(OLD) - 'first_pull_at') IS DISTINCT FROM (to_jsonb(NEW) - 'first_pull_at') THEN
        NEW.review_revision := OLD.review_revision + 1;
    END IF;
    RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS next_review_revision ON hive_app.cards;
CREATE TRIGGER next_review_revision BEFORE UPDATE ON hive_app.cards
    FOR EACH ROW EXECUTE FUNCTION hive_app.next_review_revision();

ALTER TABLE hive_app.approval_decisions
    ADD COLUMN IF NOT EXISTS decision_id text NOT NULL DEFAULT gen_random_uuid()::text,
    ADD COLUMN IF NOT EXISTS status text NOT NULL DEFAULT 'applied'
        CHECK (status IN ('held', 'applied', 'undone', 'failed', 'rerouted', 'changed')),
    ADD COLUMN IF NOT EXISTS take_effect_at timestamptz,
    ADD COLUMN IF NOT EXISTS undone_at timestamptz,
    ADD COLUMN IF NOT EXISTS opened_at timestamptz,
    ADD COLUMN IF NOT EXISTS level_since timestamptz,
    ADD COLUMN IF NOT EXISTS first_pull_at timestamptz,
    ADD COLUMN IF NOT EXISTS assistant_client text,
    ADD COLUMN IF NOT EXISTS confirmation text CHECK (confirmation IN ('elicitation', 'enforced rules')),
    ADD COLUMN IF NOT EXISTS blind boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS reason text,
    ADD COLUMN IF NOT EXISTS defaults jsonb NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS clarification_at timestamptz,
    ADD COLUMN IF NOT EXISTS batch_count smallint NOT NULL DEFAULT 1 CHECK (batch_count BETWEEN 1 AND 25);
ALTER TABLE hive_app.approval_decisions
    DROP CONSTRAINT IF EXISTS approval_decisions_action_check,
    ADD CONSTRAINT approval_decisions_action_check CHECK (action IN ('approve', 'decline', 'approve_and_replace', 'change')),
    DROP CONSTRAINT IF EXISTS approval_decisions_pkey,
    ADD PRIMARY KEY (decision_id, card_id),
    DROP CONSTRAINT IF EXISTS approval_decisions_project_slug_card_id_subject_key;
CREATE UNIQUE INDEX IF NOT EXISTS approval_one_level_per_person
    ON hive_app.approval_decisions (project_slug, card_id, subject) WHERE status IN ('held', 'applied');
CREATE UNIQUE INDEX IF NOT EXISTS approval_one_decision_at_level
    ON hive_app.approval_decisions (project_slug, card_id, level) WHERE status IN ('held', 'applied');
CREATE INDEX IF NOT EXISTS approval_by_person ON hive_app.approval_decisions (subject, decided_at);

CREATE TABLE IF NOT EXISTS hive_app.review_sends (
    project_slug text NOT NULL,
    card_id text NOT NULL,
    subject text NOT NULL,
    level smallint NOT NULL,
    revision bigint NOT NULL,
    sent_at timestamptz NOT NULL,
    kind text NOT NULL CHECK (kind IN ('list', 'card', 'evidence')),
    checker_output boolean NOT NULL,
    FOREIGN KEY (project_slug, card_id) REFERENCES hive_app.cards ON UPDATE CASCADE
);
CREATE INDEX IF NOT EXISTS review_sends_lookup ON hive_app.review_sends (project_slug, card_id, subject, level);
CREATE TABLE IF NOT EXISTS hive_app.review_clarifications (
    project_slug text NOT NULL,
    card_id text NOT NULL,
    level smallint NOT NULL,
    asked_at timestamptz NOT NULL,
    reviewer text NOT NULL,
    asked jsonb NOT NULL,
    FOREIGN KEY (project_slug, card_id) REFERENCES hive_app.cards ON UPDATE CASCADE
);
CREATE INDEX IF NOT EXISTS review_clarifications_lookup ON hive_app.review_clarifications (project_slug, card_id);

ALTER TABLE hive_app.approval_decisions
    DROP CONSTRAINT IF EXISTS approval_decisions_project_slug_card_id_fkey,
    ADD FOREIGN KEY (project_slug, card_id) REFERENCES hive_app.cards ON UPDATE CASCADE;
ALTER TABLE hive_app.card_words
    DROP CONSTRAINT IF EXISTS card_words_project_slug_card_id_fkey,
    ADD FOREIGN KEY (project_slug, card_id) REFERENCES hive_app.cards ON UPDATE CASCADE;
ALTER TABLE hive_app.review_sends ENABLE ROW LEVEL SECURITY;
ALTER TABLE hive_app.review_sends FORCE ROW LEVEL SECURITY;
ALTER TABLE hive_app.review_clarifications ENABLE ROW LEVEL SECURITY;
ALTER TABLE hive_app.review_clarifications FORCE ROW LEVEL SECURITY;

CREATE OR REPLACE FUNCTION hive_app.review_project(project text) RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog AS $$
    SELECT current_setting('hive_app.review_worker', true) IS NOT DISTINCT FROM 'yes'
        OR EXISTS (SELECT 1 FROM hive_app.projects p WHERE p.slug = project AND hive_app.member_of(p.sign_in_group))
$$;
CREATE OR REPLACE FUNCTION hive_app.reviewer(route jsonb) RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog AS $$
    SELECT EXISTS (
        SELECT 1 FROM jsonb_array_elements(route) level
        LEFT JOIN hive_app.approver_roles role ON role.name = level->>'name'
        WHERE hive_app.member_of(CASE WHEN level->>'name' = 'Administrator'
            THEN current_setting('hive_app.admin_group', true) ELSE role.sign_in_group END)
    )
$$;
REVOKE ALL ON FUNCTION hive_app.review_project(text), hive_app.reviewer(jsonb), hive_app.next_review_revision() FROM PUBLIC;

DROP POLICY IF EXISTS card_read ON hive_app.cards;
CREATE POLICY card_read ON hive_app.cards FOR SELECT USING (
    hive_app.review_project(project_slug) AND (status <> 'declined'
        OR submitted_by = current_setting('hive_app.subject', true)
        OR (current_setting('hive_app.review_worker', true) = 'yes')
        OR hive_app.reviewer(approval_route))
);
-- Review operations still check role, level, version and action before any write.
DROP POLICY IF EXISTS card_review_write ON hive_app.cards;
CREATE POLICY card_review_write ON hive_app.cards FOR UPDATE
    USING (hive_app.review_project(project_slug) AND current_setting('hive_app.review_write', true) = 'yes')
    WITH CHECK (hive_app.review_project(project_slug) AND current_setting('hive_app.review_write', true) = 'yes');
DROP POLICY IF EXISTS decision_review_write ON hive_app.approval_decisions;
CREATE POLICY decision_review_write ON hive_app.approval_decisions FOR ALL
    USING (hive_app.review_project(project_slug) AND current_setting('hive_app.review_write', true) = 'yes')
    WITH CHECK (hive_app.review_project(project_slug) AND current_setting('hive_app.review_write', true) = 'yes');
DROP POLICY IF EXISTS send_review ON hive_app.review_sends;
CREATE POLICY send_review ON hive_app.review_sends FOR ALL USING (hive_app.review_project(project_slug));
DROP POLICY IF EXISTS clarification_review ON hive_app.review_clarifications;
CREATE POLICY clarification_review ON hive_app.review_clarifications FOR ALL USING (hive_app.review_project(project_slug));
CREATE INDEX IF NOT EXISTS cards_review_queue ON hive_app.cards (project_slug, review_level, created_at)
    WHERE status = 'draft' AND proposed_type IS NOT NULL;
CREATE INDEX IF NOT EXISTS cards_publish_queue ON hive_app.cards (id) WHERE publication_pending;
