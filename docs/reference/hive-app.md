# hive-app

Web UI and OAuth MCP connector for filing drafts and corrections, running multi-level human review,
sending daily reviewer digests, taking encrypted database backups, and publishing approved cards
to Git. Package `hiveapp`, distribution `vf-hive-app`.

Hive App is the **only supported write and review route** for a Hive corpus. It stores drafts and
approvals in Postgres and does not mount a corpus or call an LLM. For configuration variables, see
[Configuration](configuration.md#hive-app).

## CLI commands

| Command | Purpose |
|---|---|
| `hiveapp init-db --runtime-role <role>` | Initialize or migrate the `hive_app` Postgres schema using the schema-owner DSN; re-run before upgrading |
| `hiveapp serve [--host 127.0.0.1] [--port 8000]` | Run the web app and `/mcp` connector behind a TLS reverse proxy using the unprivileged runtime DSN |
| `hiveapp send-digests` | Send eligible weekday email digests once; schedule every 15 minutes (`*/15 * * * *`) when SMTP is configured |
| `hiveapp backup` | Write a Fernet-encrypted `pg_dump` snapshot (`hive-app-*.dump.fernet`) into `HIVE_APP_BACKUP_DIR` |
| `hiveapp restore <snapshot-file>` | Validate and restore an encrypted snapshot into an empty database in one transaction |

`GET /healthz` returns `200` when the `hive_app` schema is reachable under the runtime role, or
`503` otherwise. It does not call the OIDC provider.

## Web UI and access model

Sign-in uses OIDC authorization code flow with PKCE (`S256`) and signed ID tokens carrying group
claims (`HIVE_APP_OIDC_GROUP_CLAIM`, default `groups`). Register the callback
`<HIVE_APP_PUBLIC_ORIGIN>/auth/callback` at your provider.

- **Read-only web pages:** **Notes** (waiting and declined cards), **Card** (approval trail and
  clarifications), **Overview** (queue counts, wait medians, **Reviewers reached**, and backup/digest
  alarms), and **Contributors** (7/30/90-day approved card counts with CSV export; toggleable in
  **Settings > Contributors**). Decisions are recorded only through the assistant connector.
- **Row-level isolation:** Only projects matching a group in the signed-in session appear; direct
  links to unauthorized projects return `404`, backed by PostgreSQL row-level security (RLS).
  `HIVE_APP_ADMIN_GROUP` manages projects and approval routes (1 to 4 levels) in **Settings** but
  cannot bypass project group membership.

## File Notes through an assistant

Connect assistants to the Streamable HTTP MCP endpoint at `/mcp`. The connector serves the
[contribute skill](../../skills/contribute/SKILL.md) and
[review skill](../../skills/review/SKILL.md) as MCP `instructions`.

### Connector authentication

Enable `/mcp` using one or both sign-in paths (if neither is set, `/mcp` is disabled):

1. **Hive OAuth (`HIVE_APP_CONNECTOR_ENCRYPTION_KEY`):** Registers `/oauth/callback` with
   `offline_access`, advertises discovery at `/.well-known/oauth-protected-resource/mcp` and
   `/.well-known/oauth-authorization-server`, supports dynamic registration, Settings clients
   (`client_secret_post`), or allowlisted metadata URLs (`HIVE_APP_CONNECTOR_CLIENT_METADATA_IDS`),
   issues 1-hour access tokens and rotating 30-day refresh tokens (reusing an old refresh token
   revokes the grant).
2. **Trusted authentication proxy (`HIVE_APP_CONNECTOR_PROXY_SECRET`):** Proxy strips inbound
   copies and forwards verified `X-Hive-Proxy-Secret`, `X-Hive-Subject`, `X-Hive-Groups` (JSON
   array), and optional `X-Hive-Author`, `X-Hive-Verified-Email`, `X-Hive-Platform`.

### OAuth MCP tools (13 tools)

**Authoring and contribution (6 tools):**

| Tool | Purpose |
|---|---|
| `get_project_state(project?)` | List accessible projects, or list current notes and reusable topics for one project |
| `submit_card(card, original_words)` | File a confirmed OKF draft Markdown card while storing original words separately |
| `list_my_cards(project?, limit?)` | List the signed-in caller's own cards, states, and any decline reasons |
| `submit_memory_promotion(...)` | Legacy connector contract: file a project-scoped memory draft into Notes |
| `submit_correction(...)` | Legacy connector contract: file a shared-knowledge correction via `HIVE_APP_LEGACY_CORRECTION_PROJECTS` |
| `list_pending_contributions(...)` | Legacy connector contract: list pending contributions in accessible projects |

**Human review (7 tools):**

| Tool | Purpose |
|---|---|
| `my_review_tasks()` | Count waiting tasks, clarifications, and recent decisions (returns no card text or tokens) |
| `list_review_tasks(project?, level?, limit?)` | List exact review tasks in reviewer scope by rule check and age |
| `get_review_card(card_id)` | Open one eligible card with defaults, evidence, approval trail, and 24-hour reviewer-bound version token |
| `decide(...)` | Record a named decision (`approve`, `approve_and_replace`, `change`, `decline`) against an exact version token |
| `decide_batch(decisions)` | Record a batch of at most 25 exact cards at one level (never by filter) |
| `undo_decision(decision_id)` | Retract a decision or batch during its two-minute hold window |
| `record_clarification(card_id, version, asked)` | Record which submitter IDs were asked for clarification (never sends email) |

A reviewer can decide a given card at one level only. Scheduled prompts should pre-approve only
`my_review_tasks` and `list_review_tasks`, never `get_review_card` or any write/decision tool.

### Daily email digest fallback

When SMTP is configured (`HIVE_APP_SMTP_*` and `HIVE_APP_DIGEST_TIMEZONE`), `hiveapp send-digests`
sends weekday summaries (counts and project names only, never card text, with one-click
`List-Unsubscribe`) when tasks wait and the reviewer's assistant has not polled recently. Overview
alarms if `send-digests` has not run for 24 hours.

## Publish reviewed cards

Once a card passes its final approval level and its two-minute undo hold expires, a background
worker publishes it to one configured destination (mutually exclusive):

- **Outbox (`HIVE_APP_PUBLICATION_OUTBOX`):** Writes repository-relative Markdown files plus a
  manifest into a local folder for your corpus import script.
- **GitHub pull request (`HIVE_APP_PUBLICATION_REPOSITORY` + `HIVE_APP_PUBLICATION_TOKEN`):**
  Opens a PR on your corpus repository and tracks merge/rejection status without bypassing branch
  protection.

Published paths follow card type:

- Shared concept: `concepts/<product>/<slug>-<note-id>.md` (`client` omitted; valid lowercase
  `product` required or card waits as Blocked).
- Shared correction: `concepts/<product>/corrections/<slug>-<note-id>.md`.
- Client-tier card: `clients/<project>/...` (`client` preserved).

## Backup and restore

Schedule `hiveapp backup` nightly (for example `0 2 * * *` UTC) using a dedicated database role
with schema usage, table/sequence reads, and `BYPASSRLS` (never give this role or
`HIVE_APP_BACKUP_KEY` to `hiveapp serve`).

1. Ensure `pg_dump` and `pg_restore` (matching your Postgres major version) are on `PATH`.
2. Generate a dedicated Fernet key for `HIVE_APP_BACKUP_KEY` and store it in your secret manager
   separately from `HIVE_APP_BACKUP_DIR`.
3. Set `HIVE_APP_BACKUP_DIR` in both the backup job (write access) and web service (read metadata
   only). Overview raises an alarm when no completed copy is newer than 26 hours.
4. To restore, create an **empty** database and recreate the runtime role (do **not** run
   `init-db` first), set `HIVE_APP_DATABASE_DSN` to the target owner, supply the matching
   `HIVE_APP_BACKUP_KEY`, and run `hiveapp restore /path/to/hive-app-*.dump.fernet`.

Verify `/healthz` and reconcile pending email/publication jobs before reopening traffic.
