CREATE SCHEMA IF NOT EXISTS hive_app;
REVOKE ALL ON SCHEMA hive_app FROM PUBLIC;

CREATE TABLE IF NOT EXISTS hive_app.hives (
    name text PRIMARY KEY CHECK (char_length(name) BETWEEN 1 AND 120)
);
CREATE TABLE IF NOT EXISTS hive_app.projects (
    slug text PRIMARY KEY CHECK (slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$' AND char_length(slug) <= 64),
    name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 120),
    hive_name text NOT NULL REFERENCES hive_app.hives (name),
    sign_in_group text NOT NULL CHECK (char_length(sign_in_group) BETWEEN 1 AND 256)
);
CREATE INDEX IF NOT EXISTS projects_by_group ON hive_app.projects (sign_in_group);

-- Keep the Phase 0 columns and extend existing installations in place.
CREATE TABLE IF NOT EXISTS hive_app.cards (
    project_slug text NOT NULL REFERENCES hive_app.projects (slug),
    id text NOT NULL,
    title text NOT NULL,
    body text NOT NULL,
    PRIMARY KEY (project_slug, id)
);

ALTER TABLE hive_app.cards
    ADD COLUMN IF NOT EXISTS proposed_type text
        CHECK (proposed_type IN ('concept', 'correction', 'dbobject', 'memory', 'issue')),
    ADD COLUMN IF NOT EXISTS status text NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'approved', 'superseded', 'retired', 'declined')),
    ADD COLUMN IF NOT EXISTS summary text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS topics text[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS since date,
    ADD COLUMN IF NOT EXISTS until date,
    ADD COLUMN IF NOT EXISTS related text[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS replaces text,
    ADD COLUMN IF NOT EXISTS submitted_by text,
    ADD COLUMN IF NOT EXISTS display_author text,
    ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN IF NOT EXISTS decline_reason text,
    ADD COLUMN IF NOT EXISTS legacy_content text;
CREATE INDEX IF NOT EXISTS cards_by_project_state
    ON hive_app.cards (project_slug, status, created_at DESC);
CREATE INDEX IF NOT EXISTS cards_by_author ON hive_app.cards (submitted_by, created_at DESC);

-- The contributor's words are not part of the card and cannot show in project reads.
CREATE TABLE IF NOT EXISTS hive_app.card_words (
    project_slug text NOT NULL,
    card_id text NOT NULL,
    words text NOT NULL,
    PRIMARY KEY (project_slug, card_id),
    FOREIGN KEY (project_slug, card_id) REFERENCES hive_app.cards (project_slug, id)
);

-- A request records why a current card should end, without changing the card itself.
CREATE TABLE IF NOT EXISTS hive_app.retirement_requests (
    id text PRIMARY KEY,
    project_slug text NOT NULL,
    card_id text NOT NULL,
    submitted_by text NOT NULL,
    reason text NOT NULL CHECK (length(btrim(reason)) > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (project_slug, card_id) REFERENCES hive_app.cards (project_slug, id)
);

CREATE TABLE IF NOT EXISTS hive_app.sessions (
    token_hash bytea PRIMARY KEY,
    subject text NOT NULL,
    groups jsonb NOT NULL,
    expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_by_expiry ON hive_app.sessions (expires_at);

-- Missing and reset transaction settings are both empty scopes. Admin is a separate
-- capability used solely for project settings; it must never broaden card reads.
CREATE OR REPLACE FUNCTION hive_app.member_of(group_name text) RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog AS $$
    SELECT COALESCE(NULLIF(current_setting('hive_app.groups', true), '')::jsonb ? group_name, false)
$$;
CREATE OR REPLACE FUNCTION hive_app.managing_projects() RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog AS $$
    SELECT current_setting('hive_app.manage_projects', true) IS NOT DISTINCT FROM 'yes'
$$;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA hive_app FROM PUBLIC;

ALTER TABLE hive_app.projects ENABLE ROW LEVEL SECURITY;
ALTER TABLE hive_app.projects FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS project_read ON hive_app.projects;
CREATE POLICY project_read ON hive_app.projects FOR SELECT
    USING (hive_app.member_of(sign_in_group) OR hive_app.managing_projects());
DROP POLICY IF EXISTS project_create ON hive_app.projects;
CREATE POLICY project_create ON hive_app.projects FOR INSERT
    WITH CHECK (hive_app.managing_projects());

ALTER TABLE hive_app.hives ENABLE ROW LEVEL SECURITY;
ALTER TABLE hive_app.hives FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS hive_read ON hive_app.hives;
CREATE POLICY hive_read ON hive_app.hives FOR SELECT USING (
    hive_app.managing_projects() OR EXISTS (
        SELECT 1 FROM hive_app.projects p WHERE p.hive_name = hives.name
    )
);
DROP POLICY IF EXISTS hive_create ON hive_app.hives;
CREATE POLICY hive_create ON hive_app.hives FOR INSERT
    WITH CHECK (hive_app.managing_projects());

ALTER TABLE hive_app.cards ENABLE ROW LEVEL SECURITY;
ALTER TABLE hive_app.cards FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS card_read ON hive_app.cards;
CREATE POLICY card_read ON hive_app.cards FOR SELECT USING (EXISTS (
    SELECT 1 FROM hive_app.projects p
    WHERE p.slug = cards.project_slug AND hive_app.member_of(p.sign_in_group)
) AND (status <> 'declined' OR submitted_by = current_setting('hive_app.subject', true)));
DROP POLICY IF EXISTS card_file ON hive_app.cards;
CREATE POLICY card_file ON hive_app.cards FOR INSERT WITH CHECK (
    status = 'draft' AND until IS NULL AND decline_reason IS NULL
    AND proposed_type IN ('memory', 'issue', 'concept', 'correction', 'change', 'course')
    AND submitted_by = current_setting('hive_app.subject', true)
    AND EXISTS (SELECT 1 FROM hive_app.projects p
                WHERE p.slug = cards.project_slug AND hive_app.member_of(p.sign_in_group))
);

ALTER TABLE hive_app.card_words ENABLE ROW LEVEL SECURITY;
ALTER TABLE hive_app.card_words FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS words_file ON hive_app.card_words;
CREATE POLICY words_file ON hive_app.card_words FOR INSERT WITH CHECK (EXISTS (
    SELECT 1 FROM hive_app.cards c WHERE c.project_slug = card_words.project_slug
    AND c.id = card_words.card_id AND c.submitted_by = current_setting('hive_app.subject', true)
    AND c.status = 'draft'
));

ALTER TABLE hive_app.retirement_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE hive_app.retirement_requests FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS retirement_file ON hive_app.retirement_requests;
CREATE POLICY retirement_file ON hive_app.retirement_requests FOR INSERT WITH CHECK (
    submitted_by = current_setting('hive_app.subject', true) AND EXISTS (
        SELECT 1 FROM hive_app.cards c WHERE c.project_slug = retirement_requests.project_slug
        AND c.id = retirement_requests.card_id AND c.status = 'approved'
        AND (c.since IS NULL OR c.since <= (now() AT TIME ZONE 'UTC')::date)
        AND (c.until IS NULL OR c.until > (now() AT TIME ZONE 'UTC')::date)
    )
);
