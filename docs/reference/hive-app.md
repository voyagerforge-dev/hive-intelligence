# hive app

Web UI and OAuth MCP connector for searching a Hive's reviewed cards and records, filing drafts and
corrections, running multi-level human review, keeping every published version of a card and
[course](hive-learn.md), teaching courses, sending reviewer digests, taking encrypted backups and
publishing approved work to Git, an outbox or an export folder. Install `pip install "vf-hive[app]"`.

Hive App is the **only supported write and review route** for a Hive corpus. It stores drafts,
approvals and card versions in Postgres and calls no LLM. It never writes the corpus folders that it
reads, unless you serve them from its own [export folder](#export-folder). One Hive App serves
one Hive. For configuration variables, see [Configuration](configuration.md#hive-app).

## CLI commands

| Command | Purpose |
|---|---|
| `hive app init-db --runtime-role <role>` | Initialize or migrate the `hive_app` Postgres schema using the schema-owner DSN; re-run before upgrading |
| `hive app serve [--host 127.0.0.1] [--port 8000]` | Run the web app and `/mcp` connector behind a TLS reverse proxy using the unprivileged runtime DSN |
| `hive app export <folder>` | Write the current version of every card and course as `concepts/`, `clients/` and `courses/` folders; see [Export folder](#export-folder) |
| `hive app import-git <repository>` | Add a corpus repository's Git history as card and course versions; see [Import a corpus from Git](#import-a-corpus-from-git) |
| `hive app propose-change <folder> --project <slug> --title <line> --reason <text> --submitted-by <subject>` | File the cards that differ in a folder as one change for review |
| `hive app send-digests` | Send eligible weekday email digests once; schedule every 15 minutes (`*/15 * * * *`) when SMTP is configured |
| `hive app backup` | Write a Fernet-encrypted `pg_dump` snapshot (`hive-app-*.dump.fernet`) into `HIVE_APP_BACKUP_DIR` |
| `hive app restore <snapshot-file>` | Validate and restore an encrypted snapshot into an empty database in one transaction |

`GET /healthz` returns `200` when the `hive_app` schema is reachable under the runtime role, or
`503` otherwise. It does not call the OIDC provider.

`export`, `import-git` and `propose-change` use the runtime DSN. `propose-change` also needs the
settings of `serve`.

## Serve the Hive's corpus

Set `HIVE_APP_CONCEPTS_DIR` to add search to the connector and the web pages. Without it the app
serves review only. The other folders are optional and mean what their
[`hive serve` settings](configuration.md#hive-serve) mean: `HIVE_APP_CLIENTS_DIR`,
`HIVE_APP_RECORDS_DIR`, `HIVE_APP_ASSETS_DIR`, `HIVE_APP_SKILLS_DIR`, `HIVE_APP_INDEX_PATH` and
`HIVE_APP_CORPUS_DIR`. Mount them read-only, except an [export folder](#export-folder).

The app refuses to start on a folder that is missing or wrong, and on one of these settings without
`HIVE_APP_CONCEPTS_DIR`. It also refuses a client folder that overlaps the shared cards or records.

The folder `clients/<slug>/` belongs to the project with the same slug. A folder that matches no
project is readable by nobody. Publication writes approved client notes to that same folder.

With a corpus behind it, the app replaces a separate `hive serve` connector: an assistant connects
once. `hive serve` stays the way to serve a corpus without the app.

## Web UI and access model

Sign-in uses OIDC authorization code flow with PKCE (`S256`) and signed ID tokens carrying group
claims (`HIVE_APP_OIDC_GROUP_CLAIM`, default `groups`). Register the callback
`<HIVE_APP_PUBLIC_ORIGIN>/auth/callback` at your provider.

- **Read-only web pages:** **Knowledge** (reviewed cards, records and database objects), **Ask**
  (the same search `find_concepts` and `find_records` give an assistant, with no written answer),
  **Requests** ([the exact text of API requests](request-recipes.md#the-requests-page), with a client
  folder; it saves and sends nothing), **Notes** (waiting and declined cards), **Card** (approval trail
  and clarifications), card **History** and **Compare** (the versions of a published card and the lines
  that changed), **Overview** (queue counts, wait medians, **Reviewers reached**, and backup/digest
  alarms), and **Contributors** (7/30/90-day approved card counts with CSV export; toggleable in
  **Settings > Contributors**). Decisions are recorded only through the assistant connector.
  Knowledge and Ask leave out drafts, pending notes and cards that are no longer current.
- **Learn:** [courses studied with private progress](hive-learn.md#study-in-hive-app); Overview counts them.
- **Row-level isolation:** Only projects matching a group in the signed-in session appear; direct
  links to unauthorized projects return `404`, backed by PostgreSQL row-level security (RLS).
  `HIVE_APP_ADMIN_GROUP` manages projects and approval routes (1 to 4 levels) in **Settings** but
  cannot bypass project group membership.
- **Who reads the corpus:** Every signed-in person reads the shared cards and records. Client notes,
  records, pictures and request recipes are read only by the members of that folder's project, on every page and
  tool. A `client` argument selects among the caller's own projects and never adds one. Another
  project's card answers like a missing card.

## File Notes through an assistant

Connect assistants to the Streamable HTTP MCP endpoint at `/mcp`. The connector serves the
[contribute](../../skills/contribute/SKILL.md), [review](../../skills/review/SKILL.md) and
[author-a-course](../../skills/author-a-course/SKILL.md) skills over MCP as `skill://<name>/SKILL.md`,
with the Skills extension (`io.modelcontextprotocol/skills`). An assistant that supports it, such as
Claude, loads a skill only when it needs it. The wheel carries its own copies in
`hive/app/assistant_skills/`, and a test keeps them byte-identical to `skills/`.

The connector also serves the corpus's own skills from `HIVE_APP_SKILLS_DIR`, under the rules in
[Skills](hive-serve.md#skills). Leave the built-in names out of that folder, or the app refuses to start.

Every session also receives short MCP `instructions`
([`connector-instructions.md`](../../src/hive/app/connector-instructions.md)). They say how to
search and how to build request text, name the skills, give the card's types and front matter, and
keep the filing and review rules, so an assistant without Skills support still files only after a yes and decides only on the
reviewer's word.

### Connector authentication

Enable `/mcp` using one or both sign-in paths (if neither is set, `/mcp` is disabled):

1. **Hive OAuth (`HIVE_APP_CONNECTOR_ENCRYPTION_KEY`):** Registers `/oauth/callback` with
   `offline_access`, advertises discovery at `/.well-known/oauth-protected-resource/mcp` and
   `/.well-known/oauth-authorization-server`, supports dynamic registration, Settings clients
   (`client_secret_post`), or allowlisted metadata URLs (`HIVE_APP_CONNECTOR_CLIENT_METADATA_IDS`),
   issues 1-hour access tokens and rotating 30-day refresh tokens (reusing an old refresh token
   revokes the grant). The authorization response names this server in `iss`
   ([RFC 9207](https://www.rfc-editor.org/rfc/rfc9207)), and discovery advertises it.

   When the allowlist is not empty, discovery also advertises metadata documents. An assistant that
   has one then signs in with its URL instead of registering, and a URL that is not listed is
   refused. List every such assistant you use: Claude Code's is
   `https://claude.ai/oauth/claude-code-client-metadata`.
2. **Trusted authentication proxy (`HIVE_APP_CONNECTOR_PROXY_SECRET`):** Proxy strips inbound
   copies and forwards verified `X-Hive-Proxy-Secret`, `X-Hive-Subject`, `X-Hive-Groups` (JSON
   array), and optional `X-Hive-Author`, `X-Hive-Verified-Email`, `X-Hive-Platform`.

### Search tools (8, with a corpus)

`list_concepts`, `find_concepts`, `get_card`, `resolve`, `find_db_objects`, `find_records`,
`get_record` and `get_asset` are the [retrieval tools of `hive serve`](hive-serve.md#retrieval-tools-8---registered-in-retrieval-and-full),
with the same inputs and answers, held to the caller's projects.

The work ledger and personal memory tools are not served here. They remain in `hive serve`'s `full`
profile. Four [study tools](hive-learn.md#study-tools) keep a learner's progress through courses.

### Request tools (3, with a client folder)

`list_request_recipes`, `describe_request` and `build_request` give the exact text of the API
requests that a project's [request recipes](request-recipes.md) describe, for its members only. They
appear when `HIVE_APP_CLIENTS_DIR` is set. They send nothing.

The same recipes have a [Requests page](request-recipes.md#the-requests-page) in the web UI, where a
signed-in member copies the text and saves it as a curl script or Postman files.

### Filing and review tools (19)

**Authoring and contribution (6 tools):**

| Tool | Purpose |
|---|---|
| `get_project_state(project?)` | List accessible projects, or list current notes and reusable topics for one project |
| `submit_card(card, original_words)` | File a confirmed OKF draft Markdown card while storing original words separately; asks to confirm project, type and title in a form where the assistant can show one |
| `list_my_cards(project?, limit?)` | List the signed-in caller's own cards, states, and any decline reasons |
| `submit_memory_promotion(...)` | Legacy connector contract: file a project-scoped memory draft into Notes |
| `submit_correction(...)` | Legacy connector contract: file a shared-knowledge correction via `HIVE_APP_LEGACY_CORRECTION_PROJECTS` |
| `list_pending_contributions(...)` | Legacy connector contract: list pending contributions in accessible projects |

**Published cards (3 tools):**

| Tool | Purpose |
|---|---|
| `propose_change(project, title, reason, edits)` | File one [change to published cards](#change-published-cards) for review; each edit gives a card's new content, a version to restore, or `retire` |
| `card_history(card_id, version?)` | List a card's versions with who changed and approved each; with a version, return its text |
| `compare_card_versions(card_id, from_version, to_version)` | Return the lines that changed between any two versions |

**Courses (3 tools):** [`submit_course`, `list_courses` and `get_course`](hive-learn.md#review-and-publication-in-hive-app).

**Human review (7 tools):**

| Tool | Purpose |
|---|---|
| `my_review_tasks()` | Count waiting tasks, clarifications, and recent decisions (returns no card text or tokens) |
| `list_review_tasks(project?, level?, limit?)` | List exact review tasks in reviewer scope by rule check and age |
| `get_review_card(card_id, offset?)` | Open one eligible card with defaults, evidence, approval trail, and 24-hour reviewer-bound version token; a change to many cards comes in pages |
| `decide(...)` | Record a named decision (`approve`, `approve_and_replace`, `change`, `decline`) against an exact version token; a decline without a reason asks for one in a form |
| `decide_batch(decisions)` | Record a batch of at most 25 exact cards at one level (never by filter) |
| `undo_decision(decision_id)` | Retract a decision or batch during its two-minute hold window |
| `record_clarification(card_id, version, asked)` | Record which submitter IDs were asked for clarification (never sends email) |

**In-chat forms.** Where the assistant declares form elicitation, in the request on the
2026-07-28 protocol or over a stateful session on the 2025-11-25 one, the person answers in a
form before anything is written. `decide` and `decide_batch` read back the exact changes to
confirm. `propose_change` shows the project, the title and the number of cards. Only `decide` asks
for a missing decline reason, by first offering the four reasons;
`decide_batch` refuses a decline without one. `submit_card` shows the project, type and one-line
title to confirm, `submit_course` the project, course and file count. The review forms carry only
tool values and card IDs, never a card body or the person's own words. Declining one changes nothing.
An assistant without forms is not asked and keeps its earlier behavior: decisions are recorded
under the enforced rules, so a decline without a reason is refused, and cards are filed directly.

A reviewer can decide a given card at one level only. Scheduled prompts should pre-approve only
`my_review_tasks` and `list_review_tasks`, never `get_review_card` or any write/decision tool.

<!-- BEGIN HIVE DELIVERY SETUP -->
### Get your Hive tasks every morning

Paste this prompt into a scheduled conversation. The run should list your work, then wait for you. Use the email digest if your platform or plan cannot run the Hive connector on a schedule.

> Check my Hive review tasks. Call the Hive connector's my_review_tasks. If nothing waits, say "Nothing waits for you in Hive" and stop. Otherwise call list_review_tasks, show the groups oldest first, and name the card you would open first. This is a scheduled check: do not open a card, do not decide, change, undo or record anything, and do not send or draft any message. Then wait for my answer.

#### Claude: Scheduled tasks

1. Connect Hive in Claude on the web or desktop. On Team or Enterprise, an Owner adds the connector first.
2. Open Scheduled in the left sidebar and create a task, or ask Claude to schedule one.
3. Paste the prompt. Choose weekdays at 08:30, or your own time.
4. Keep the Hive connector on for the task.
5. Set the approval mode to Manual. When Claude asks about my_review_tasks and list_review_tasks, choose “Allow for all scheduled runs”.
6. Never choose that option for get_review_card, decide, decide_batch, undo_decision, record_clarification or submit_audit.
7. Open the run's session and answer there to start the review. Scheduled tasks require a paid plan.

#### ChatGPT: Scheduled tasks or your dot

1. Connect the Hive app on ChatGPT web. On Business, Enterprise or Edu, an admin creates and publishes it first. Free, Go and Plus do not support this connector.
2. For a scheduled task, say “Every weekday at 08:30:” and paste the prompt. Manage it on the Scheduled page. Turn on push or email under Settings > Notifications.
3. For a dot, connect Hive under Customize > Plugins. Ask your dot: “Every weekday at 08:30:” and paste the prompt.
4. Set the dot's custom rule to “Never call Hive's decide, decide_batch, undo_decision, record_clarification or submit_audit unless I answer in this conversation.” Set Hive's actions to “Ask before taking action”.
5. Answer in the run's conversation to start the review. On ChatGPT Pro, you can see your tasks but must decide on another platform.
6. Scheduled tasks and dots with custom Hive connectors are not yet confirmed. Use the email digest until verified.

#### Grok: Automations or a Grok Bot routine

1. At grok.com/connectors, choose New Connector, then Custom. Enter the Hive address and sign in. On Business or Enterprise, a team admin provisions the connector first.
2. For an automation, open Automations and choose weekdays at 08:30. Paste the prompt and mention the connector with “@Hive”. Use “Run now” once to test it.
3. For a Grok Bot, connect the Hive MCP server by URL (Remote HTTPS, with the client ID and secret from Hive Settings). Make a routine on a schedule with the prompt. Keep Auto Review on.
4. Open the run's conversation and answer there to start the review.
5. Automations with custom Hive connectors are not yet confirmed. Use the email digest until verified.

#### Any other platform

1. If the platform can run a prompt on a schedule and call a remote MCP connector, use the same prompt.
2. Pre-approve only my_review_tasks and list_review_tasks.
<!-- END HIVE DELIVERY SETUP -->

### Daily email digest fallback

When SMTP is configured (`HIVE_APP_SMTP_*` and `HIVE_APP_DIGEST_TIMEZONE`), `hive app send-digests`
sends weekday summaries (counts and project names only, never card text, with one-click
`List-Unsubscribe`) when tasks wait and the reviewer's assistant has not polled recently. Overview
alarms if `send-digests` has not run for 24 hours.

## Card history

Hive App records one version for each publication of a card: the card's text, who changed it, each
approval with the reviewer's name, level and time, and the publication time. The runtime role can
add versions but cannot change or remove them. The versions are part of the database
[backup](#backup-and-restore).

- The history pages and tools follow the same project rule as the cards. Another project's card
  answers like a missing card.
- `init-db` records one version for each card that was published before Hive App kept versions.
- With the GitHub or outbox publisher, Hive App records the versions that it publishes. An edit made
  directly in Git is not a version until you [import](#import-a-corpus-from-git) it.

## Change published cards

A **change** is one review card that creates, edits, restores or retires from 1 to 500 cards. Its
cards publish together or not at all. To restore an earlier version, file a change that names the
version; it goes through review like any other edit.

File a change with the `propose_change` tool, or edit the files of an export and run
`hive app propose-change`. The project's approval route applies, and a reviewer decides the change
with `decide`, not in a batch. A change may edit shared cards and the client cards of its own project
only, and `propose-change` reads no other project's folder. A shared card declares `type: concept`, or
`type: correction` in a `corrections` folder. A change that removes a file is not supported: retire
the card.

Publication stops, and the change waits for a new decision, when:

- a card of the change got a new version after the change was filed (file the change again), or
- the corrections or memory checks find a new problem.

The same [checks](hive-gen.md) run on a single note, correction or replacement before it publishes.
Only problems that the publication adds stop it. A reviewer sees them in `get_review_card`.

## Publish reviewed cards

Once a card passes its final approval level and its two-minute undo hold expires, a background
worker publishes it to one configured destination (mutually exclusive):

- **Outbox (`HIVE_APP_PUBLICATION_OUTBOX`):** Writes repository-relative card and course files into
  a local folder for your corpus import script, with a manifest that names removed files apart.
- **GitHub pull request (`HIVE_APP_PUBLICATION_REPOSITORY` + `HIVE_APP_PUBLICATION_TOKEN`):**
  Opens a PR on your corpus repository and tracks merge/rejection status without bypassing branch
  protection.

- **Export folder (`HIVE_APP_PUBLICATION_EXPORT`):** Hive App is the only place for reviewed cards.
  See [Export folder](#export-folder).

With GitHub, a change that edits a card whose repository file differs from Hive App's current version
fails instead of overwriting the file.

Published paths follow card type:

- Shared concept: `concepts/<product>/<slug>-<note-id>.md` (`client` omitted; valid lowercase
  `product` required or card waits as Blocked).
- Shared correction: `concepts/<product>/corrections/<slug>-<note-id>.md`.
- Client memory: `clients/<project>/memory/note-<note-id>.md` (`client` preserved).
- Client issue: `clients/<project>/issues/note-<note-id>.md` (`client` preserved).

A card that a change creates or edits keeps the path of its ID.

### Export folder

`HIVE_APP_PUBLICATION_EXPORT` names an absolute folder that is missing, empty or an earlier export.
Hive App writes the current version of every card into its `concepts/` and `clients/` folders and of
every course into `courses/`, again after each publication or import. The same database gives the same bytes.

Serve the folder to the app and to `hive serve`:

```bash
HIVE_APP_PUBLICATION_EXPORT=<export>
HIVE_APP_CONCEPTS_DIR=<export>/concepts
HIVE_APP_CLIENTS_DIR=<export>/clients
```

Build a [search index](hive-serve.md#search-index) from it if you use one. It holds cards and
courses only: records, pictures and skills stay where they are.

- A retired or replaced card is written with its status. `hive serve` leaves it out of search, and
  [a direct request for it](hive-serve.md#replaced-and-retired-cards) gives its text and names the
  card that replaced it. A deleted card is not written.
- Upgrade `hive serve` before Hive App, or together with it. Release 0.14.0 and earlier return every
  shared concept in search, whatever its status.
- `hive-export.json` lists the files that the export owns. Hive App changes and removes no other
  file, and refuses a folder that holds files but no such list.
- Do not edit the files. Use a [change](#change-published-cards).

### Import a corpus from Git

`hive app import-git <repository>` adds a version for each first-parent commit that changed a card or
course, with the commit's author name and time. The repository must be a full clone with the corpus at
its root: `concepts/` and `clients/` (or the folders `corpus-manifest.yaml` names) and `courses/`.

- A second run adds only new commits.
- A commit that deleted a card records the deletion, so the card is not exported.
- Versions are numbered in order of time. An import that adds history older than a version that
  Hive App already holds renumbers that version.
- The import prints each card or course file that it cannot read as UTF-8 text.
- Imported versions have no approval record.

To move a corpus from Git to Hive App:

1. Run `hive app init-db`, then `hive app import-git <repository>`.
2. Stop edits in Git.
3. Set `HIVE_APP_PUBLICATION_EXPORT` and point the card folders into it.
4. Restart the app. It writes the export.

Keep the Git repository until you have checked the history and a backup.

## Backup and restore

Schedule `hive app backup` nightly (for example `0 2 * * *` UTC) using a dedicated database role
with schema usage, table/sequence reads, and `BYPASSRLS` (never give this role or
`HIVE_APP_BACKUP_KEY` to `hive app serve`).

1. Ensure `pg_dump` and `pg_restore` (matching your Postgres major version) are on `PATH`.
2. Generate a dedicated Fernet key for `HIVE_APP_BACKUP_KEY` and store it in your secret manager
   separately from `HIVE_APP_BACKUP_DIR`.
3. Set `HIVE_APP_BACKUP_DIR` in both the backup job (write access) and web service (read metadata
   only). Overview raises an alarm when no completed copy is newer than 26 hours.
4. To restore, create an **empty** database and recreate the runtime role (do **not** run
   `init-db` first), set `HIVE_APP_DATABASE_DSN` to the target owner, supply the matching
   `HIVE_APP_BACKUP_KEY`, and run `hive app restore /path/to/hive-app-*.dump.fernet`.

Verify `/healthz` and reconcile pending email/publication jobs before reopening traffic.
