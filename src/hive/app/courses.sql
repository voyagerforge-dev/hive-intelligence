-- A course draft is one item in the review queue. Its files are kept as the reviewer sees them.
CREATE TABLE IF NOT EXISTS hive_app.course_drafts (
    project_slug text NOT NULL,
    draft_id text NOT NULL,
    course_id text NOT NULL,        -- <product>/<course-slug>
    files jsonb NOT NULL,           -- {path below the course folder: text}
    base_id bigint,                 -- version_id of the published version at filing; NULL if new
    PRIMARY KEY (project_slug, draft_id),
    FOREIGN KEY (project_slug, draft_id) REFERENCES hive_app.cards (project_slug, id) ON UPDATE CASCADE
);
ALTER TABLE hive_app.course_drafts ENABLE ROW LEVEL SECURITY;
ALTER TABLE hive_app.course_drafts FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS draft_read ON hive_app.course_drafts;
CREATE POLICY draft_read ON hive_app.course_drafts FOR SELECT
    USING (hive_app.review_project(project_slug));
DROP POLICY IF EXISTS draft_file ON hive_app.course_drafts;
CREATE POLICY draft_file ON hive_app.course_drafts FOR INSERT WITH CHECK (EXISTS (
    SELECT 1 FROM hive_app.cards c WHERE c.project_slug = course_drafts.project_slug
    AND c.id = course_drafts.draft_id AND c.proposed_type = 'course' AND c.status = 'draft'
    AND c.submitted_by = current_setting('hive_app.subject', true)
));

-- Every published version of every course. As with card_versions, rows are only ever added.
CREATE TABLE IF NOT EXISTS hive_app.course_versions (
    version_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    course_id text NOT NULL,
    client text,                    -- NULL for a shared course, as in card_versions
    files jsonb,                    -- every file of the course; NULL records that it was deleted
    changed_by text NOT NULL,
    approvals jsonb NOT NULL DEFAULT '[]',
    published_at timestamptz NOT NULL,
    source text NOT NULL CHECK (source IN ('review', 'import')),
    origin text NOT NULL,           -- the publication job or the Git commit
    summary text NOT NULL DEFAULT '',
    UNIQUE (course_id, origin)      -- a retried publication or a second import adds nothing
);
CREATE INDEX IF NOT EXISTS course_versions_latest
    ON hive_app.course_versions (course_id, published_at DESC, version_id DESC);
ALTER TABLE hive_app.course_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE hive_app.course_versions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS course_read ON hive_app.course_versions;
CREATE POLICY course_read ON hive_app.course_versions FOR SELECT
    USING (client IS NULL OR hive_app.review_project(client));
DROP POLICY IF EXISTS course_write ON hive_app.course_versions;
CREATE POLICY course_write ON hive_app.course_versions FOR INSERT
    WITH CHECK (current_setting('hive_app.review_worker', true) = 'yes');
