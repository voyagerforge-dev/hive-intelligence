-- Every published version of every card. Rows are only ever added: the runtime role has no
-- UPDATE or DELETE here, because once Git no longer holds the reviewed cards this is their
-- only record.
CREATE TABLE IF NOT EXISTS hive_app.card_versions (
    version_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    card_id text NOT NULL,          -- corpus id, such as <product>/<slug>
    number integer NOT NULL,        -- the card's own version number, which people and tools name
    client text,                    -- client folder of a client card; NULL for a shared card
    content text,                   -- the whole card file; NULL records that it was deleted
    changed_by text NOT NULL,
    approvals jsonb NOT NULL DEFAULT '[]',
    published_at timestamptz NOT NULL,
    source text NOT NULL CHECK (source IN ('review', 'import')),
    origin text NOT NULL,           -- the publication job or the Git commit
    summary text NOT NULL DEFAULT '',
    UNIQUE (card_id, origin),       -- a retried publication or a second import adds nothing
    UNIQUE (card_id, number)
);
CREATE INDEX IF NOT EXISTS card_versions_latest
    ON hive_app.card_versions (card_id, published_at DESC, version_id DESC);
ALTER TABLE hive_app.card_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE hive_app.card_versions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS version_read ON hive_app.card_versions;
CREATE POLICY version_read ON hive_app.card_versions FOR SELECT
    USING (client IS NULL OR hive_app.review_project(client));
DROP POLICY IF EXISTS version_write ON hive_app.card_versions;
CREATE POLICY version_write ON hive_app.card_versions FOR INSERT
    WITH CHECK (current_setting('hive_app.review_worker', true) = 'yes');

-- A change is one card in the review queue that publishes many card files together.
ALTER TABLE hive_app.cards
    DROP CONSTRAINT IF EXISTS cards_proposed_type_check,
    ADD CONSTRAINT cards_proposed_type_check
        CHECK (proposed_type IN ('concept', 'correction', 'dbobject', 'memory', 'issue', 'change')),
    DROP CONSTRAINT IF EXISTS cards_status_check,
    ADD CONSTRAINT cards_status_check
        CHECK (status IN ('draft', 'approved', 'superseded', 'retired', 'declined', 'applied'));
-- The publication job whose checks passed. A retried job is not checked again: its pull request
-- may be open by then, and failing it would leave that pull request to merge unrecorded.
ALTER TABLE hive_app.cards ADD COLUMN IF NOT EXISTS publication_checked text;
CREATE TABLE IF NOT EXISTS hive_app.change_edits (
    project_slug text NOT NULL,
    change_id text NOT NULL,
    card_id text NOT NULL,
    content text NOT NULL,
    restored_version integer,       -- the version number whose content this edit brings back
    base_id bigint,                 -- version_id of the current version at filing; NULL if new
    PRIMARY KEY (project_slug, change_id, card_id),
    FOREIGN KEY (project_slug, change_id) REFERENCES hive_app.cards (project_slug, id) ON UPDATE CASCADE
);
ALTER TABLE hive_app.change_edits ENABLE ROW LEVEL SECURITY;
ALTER TABLE hive_app.change_edits FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS edit_read ON hive_app.change_edits;
CREATE POLICY edit_read ON hive_app.change_edits FOR SELECT
    USING (hive_app.review_project(project_slug));
DROP POLICY IF EXISTS edit_file ON hive_app.change_edits;
CREATE POLICY edit_file ON hive_app.change_edits FOR INSERT WITH CHECK (EXISTS (
    SELECT 1 FROM hive_app.cards c WHERE c.project_slug = change_edits.project_slug
    AND c.id = change_edits.change_id AND c.proposed_type = 'change' AND c.status = 'draft'
    AND c.submitted_by = current_setting('hive_app.subject', true)
));
