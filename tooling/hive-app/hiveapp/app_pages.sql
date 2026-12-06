-- Store the administrator's display preference, not any of the report totals.
CREATE TABLE IF NOT EXISTS hive_app.contributor_display (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    enabled boolean NOT NULL
);
ALTER TABLE hive_app.contributor_display ENABLE ROW LEVEL SECURITY;
ALTER TABLE hive_app.contributor_display FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS contributor_display_read ON hive_app.contributor_display;
CREATE POLICY contributor_display_read ON hive_app.contributor_display FOR SELECT
    USING (NULLIF(current_setting('hive_app.subject', true), '') IS NOT NULL);
DROP POLICY IF EXISTS contributor_display_write ON hive_app.contributor_display;
CREATE POLICY contributor_display_write ON hive_app.contributor_display FOR ALL
    USING (hive_app.managing_projects() AND hive_app.member_of(current_setting('hive_app.admin_group', true)))
    WITH CHECK (hive_app.managing_projects() AND hive_app.member_of(current_setting('hive_app.admin_group', true)));
