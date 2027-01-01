-- Identity data is service-private, like sessions. No project query joins these tables.
CREATE TABLE IF NOT EXISTS hive_app.seen_people (
    subject text PRIMARY KEY,
    display_name text,
    verified_email text,
    groups jsonb NOT NULL,
    groups_read_at timestamptz NOT NULL,
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    last_pull_at timestamptz,
    last_pull_platform text,
    digest_settings jsonb NOT NULL DEFAULT '{}',
    CHECK ((last_pull_at IS NULL) = (last_pull_platform IS NULL))
);

CREATE TABLE IF NOT EXISTS hive_app.oauth_clients (
    client_id text PRIMARY KEY,
    secret_hash bytea,
    source text NOT NULL CHECK (source IN ('dynamic', 'document', 'settings')),
    metadata jsonb NOT NULL,
    completed_grant boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS hive_app.oauth_codes (
    code_hash bytea PRIMARY KEY,
    client_id text NOT NULL REFERENCES hive_app.oauth_clients,
    redirect_uri text NOT NULL,
    challenge text NOT NULL,
    resource text NOT NULL,
    subject text NOT NULL,
    groups jsonb NOT NULL,
    display_name text,
    upstream_credential bytea NOT NULL,
    expires_at timestamptz NOT NULL DEFAULT now() + interval '5 minutes'
);
CREATE INDEX IF NOT EXISTS oauth_codes_by_expiry ON hive_app.oauth_codes (expires_at);
CREATE TABLE IF NOT EXISTS hive_app.oauth_grants (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    access_hash bytea NOT NULL UNIQUE,
    refresh_hash bytea NOT NULL UNIQUE,
    client_id text NOT NULL REFERENCES hive_app.oauth_clients,
    resource text NOT NULL,
    subject text NOT NULL,
    groups jsonb NOT NULL,
    display_name text,
    upstream_credential bytea NOT NULL,
    access_expires_at timestamptz NOT NULL,
    refresh_expires_at timestamptz NOT NULL DEFAULT now() + interval '30 days'
);
CREATE INDEX IF NOT EXISTS oauth_grants_by_expiry ON hive_app.oauth_grants (refresh_expires_at);
CREATE TABLE IF NOT EXISTS hive_app.oauth_spent_refresh (
    refresh_hash bytea PRIMARY KEY,
    grant_id bigint NOT NULL REFERENCES hive_app.oauth_grants ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS oauth_spent_by_grant ON hive_app.oauth_spent_refresh (grant_id);

CREATE TABLE IF NOT EXISTS hive_app.approver_roles (
    name text PRIMARY KEY CHECK (char_length(name) BETWEEN 1 AND 120 AND name <> 'Administrator'),
    sign_in_group text NOT NULL CHECK (char_length(sign_in_group) BETWEEN 1 AND 256)
);
CREATE TABLE IF NOT EXISTS hive_app.approval_routes (
    -- The empty key is the company default. Other keys are project slugs.
    route_key text PRIMARY KEY,
    roles text[] NOT NULL CHECK (cardinality(roles) BETWEEN 1 AND 4)
);
ALTER TABLE hive_app.approver_roles ENABLE ROW LEVEL SECURITY;
ALTER TABLE hive_app.approver_roles FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS approver_role_settings ON hive_app.approver_roles;
CREATE POLICY approver_role_settings ON hive_app.approver_roles FOR ALL
    USING (true) WITH CHECK (hive_app.managing_projects());
ALTER TABLE hive_app.approval_routes ENABLE ROW LEVEL SECURITY;
ALTER TABLE hive_app.approval_routes FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS approval_route_read ON hive_app.approval_routes;
CREATE POLICY approval_route_read ON hive_app.approval_routes FOR SELECT USING (
    route_key = '' OR EXISTS (SELECT 1 FROM hive_app.projects p WHERE p.slug = route_key)
);
DROP POLICY IF EXISTS approval_route_settings ON hive_app.approval_routes;
CREATE POLICY approval_route_settings ON hive_app.approval_routes FOR ALL
    USING (hive_app.managing_projects()) WITH CHECK (
        hive_app.managing_projects() AND
        (route_key = '' OR EXISTS (SELECT 1 FROM hive_app.projects p WHERE p.slug = route_key))
    );

-- A card stores only its level names. Sign-in groups resolve live, and the built-in
-- Administrator role takes its group from installation settings.
ALTER TABLE hive_app.cards ADD COLUMN IF NOT EXISTS approval_route jsonb NOT NULL
    DEFAULT '[{"name":"Administrator"}]'
    CHECK (jsonb_typeof(approval_route) = 'array' AND jsonb_array_length(approval_route) BETWEEN 1 AND 4);
ALTER TABLE hive_app.retirement_requests ADD COLUMN IF NOT EXISTS approval_route jsonb NOT NULL
    DEFAULT '[{"name":"Administrator"}]'
    CHECK (jsonb_typeof(approval_route) = 'array' AND jsonb_array_length(approval_route) BETWEEN 1 AND 4);

-- Decision writers and the hold are later tasks. No write grant is issued in this slice.
CREATE TABLE IF NOT EXISTS hive_app.approval_decisions (
    project_slug text NOT NULL,
    card_id text NOT NULL,
    level smallint NOT NULL CHECK (level BETWEEN 1 AND 4),
    subject text NOT NULL,
    display_name text NOT NULL,
    action text NOT NULL CHECK (action IN ('approve', 'decline', 'approve_and_replace')),
    decided_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (project_slug, card_id, level),
    UNIQUE (project_slug, card_id, subject),
    FOREIGN KEY (project_slug, card_id) REFERENCES hive_app.cards (project_slug, id)
);
ALTER TABLE hive_app.approval_decisions ENABLE ROW LEVEL SECURITY;
ALTER TABLE hive_app.approval_decisions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS approval_trail_read ON hive_app.approval_decisions;
CREATE POLICY approval_trail_read ON hive_app.approval_decisions FOR SELECT USING (EXISTS (
    SELECT 1 FROM hive_app.cards c
    WHERE c.project_slug = approval_decisions.project_slug AND c.id = approval_decisions.card_id
));
