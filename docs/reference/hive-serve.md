# hive serve

Deterministic REST and MCP server for OKF cards, exact source records, database objects, visual
assets, and the Postgres work ledger. Package `hive.serve`, installed with
`pip install "vf-hive[serve]"`.

For deployment, proxy setup, and Prometheus alerts, see [Serving cards](../guides/serving-cards.md).
For settings, see [Configuration](configuration.md#hive-serve).

## CLI commands

```bash
hive serve [--http | --stdio]
hive index build [--concepts DIR] [--clients DIR] [--records DIR] [--out FILE]
hive index build --cards DIR --snapshot SNAPSHOT --corpus DIR [--out FILE]
hive eval-deep <scenarios.jsonl> [--out DIR] [--corpus-root DIR] [--client NAME] [--max-spend USD]
python -m hive.serve.run_eval <progressive|ceiling> <qa-set>
python -m hive.serve.calibrate <qa-set> [--records FILE | --replay FILE]
```

`hive serve` selects transport from `--http`, `--stdio`, or `TRANSPORT` (default `stdio`).
`--http` serves both REST routes and Streamable HTTP MCP at `/mcp`.
At startup, the server warms the database-object index, the concept index, and shared
(`RECORDS_DIR`) record manifests in background daemon threads without delaying startup or
`/healthz`; client-scoped record manifests are built on demand rather than warmed.
With a [search index](#search-index), startup checks the index against the folders instead, and
warms only what the index cannot serve.
When `CLIENTS_DIR` is set, the REST door builds its own concept index on its first request, and the MCP door is the one that startup warm covers.

## REST

Six routes, serving **shared `concepts/` only**. REST never loads `CLIENTS_DIR` and rejects a
`client` field on `POST /resolve` with HTTP `422`.

| Route | Purpose |
|---|---|
| `GET /healthz` | Process liveness (`{"ok":true}`); does **not** check corpus health, but names the [cards that cannot be read](#cards-that-cannot-be-read) |
| `GET /metrics` | Prometheus exposition (unauthenticated; keep internal) |
| `GET /concepts` | Lean shared index (`id`, `title`, `product`, `type`) excluding `db/` and `corrections/` |
| `GET /find_concepts?q=...` | Ranked metadata hits (no card bodies); empty or stopword-only queries return `[]` |
| `GET /card/{card_id}` | Full Markdown of one shared card (`{"id", "markdown"}`), with the same [line on a replaced or retired card](#replaced-and-retired-cards) as `get_card` |
| `POST /resolve` | Bundle of requested `ids`, linked neighbours (`depth`, default `1`), and approved corrections |

## MCP tools

### Tool profiles

`TOOL_PROFILE` controls which tools are registered at startup (invalid or empty values refuse):

- **`full` (default):** Registers all **17 tools** and requires `LEDGER_DSN` (Postgres).
- **`retrieval`:** Registers only the **8 read-only retrieval tools**, opens no Postgres
  connection, and ignores `LEDGER_DSN`. Verify externally via MCP `tools/list`.

`TOOL_PROFILE=retrieval` is read-only, **not** public: if `CLIENTS_DIR` is set, callers can still
read client cards and records. Always place an authenticating proxy in front of remote connectors.

### Retrieval tools (8 - registered in `retrieval` and `full`)

[Hive App](hive-app.md#search-tools-8-with-a-corpus) serves these same tools on its connector. There
the signed-in person's projects limit every call, so `client` only selects among them.

| Tool | Declared hint | Purpose |
|---|---|---|
| `list_concepts` | read-only | Lean index (`id`, `title`, `product`, `type`), optional `product` or `client` filter; leaves out [replaced and retired cards](#replaced-and-retired-cards) |
| `find_concepts` | read-only | BM25F + exact-ID search (plus optional System One reorder when keyed) |
| `get_card` | read-only | Full Markdown of one card by ID; appends in-scope source-record and asset notices, and names the current card when this one was replaced |
| `resolve` | read-only | Bundle of cards, linked neighbours (`depth=1`), and attached approved corrections |
| `find_db_objects` | read-only | Search the on-demand `concepts/<product>/db/` tier by object name or fragment |
| `find_records` | read-only | Keyword search over verbatim extracted source records (`RECORDS_DIR` and client records) |
| `get_record` | read-only | Fetch a whole record, outline, selected `sections`, or single element by record ID |
| `get_asset` | read-only | Fetch one verified external image (PNG/JPEG/WebP/GIF) as metadata JSON + image block |

### Work ledger and personal memory tools (9 - `full` profile only)

All nine ledger tools derive `owner` from `IDENTITY_HEADER` (never a tool parameter; defaults to
`OKF_DEFAULT_OWNER` over stdio).

| Tool | Declared hint | Purpose |
|---|---|---|
| `start_objective` | additive write | Start an objective (`mode`: `investigate`, `implement`) |
| `list_objectives` | read-only | List caller's objectives, optionally filtered by `status` |
| `get_objective` | read-only | Load one objective with its full entry log |
| `append_entry` | additive write | Append a `plan`, `step`, `finding`, `decision`, or `note` |
| `set_status` | destructive write | Replace objective status (`open`, `active`, `resolved`, `done`) |
| `remember` | additive write | Save a private personal memory (optional `client` tag) |
| `recall` | read-only | Filter caller's personal memories by substring, tag, card, or client |
| `forget` | destructive write | Delete one of caller's personal memories |
| `promote` | destructive write | Mark a client-tagged personal memory `promotion_requested` for filing via Hive App |

Training progress is not kept here: it is the [private record of each learner in Hive App](hive-learn.md#study-in-hive-app).
Earlier releases also had a `record_quiz_result` tool, the mode `learn` and the entry kind
`quiz_result`. Rows they wrote stay readable, and no tool writes new ones.

## The resolver

`src/hive/serve/resolver.py` implements the entire card resolution contract:

- **Scope isolation:** Client identity on a card is derived strictly from its path under
  `clients/<client>/`, never trusted from frontmatter. Without `client`, only shared `concepts/`
  cards are visible. With `client=X`, shared cards plus `clients/X/` cards are visible; listing,
  search and link traversal exclude cards of any other client. MCP `get_card` takes no `client`
  argument and loads any known card id, including `clients/<x>/...`, so client scope is a
  retrieval filter and not an access control. See
  [Identity and what it is not](../guides/serving-cards.md#identity-and-what-it-is-not).
- **Traversal and caps:** `resolve` follows `related:` and typed `links:` up to `depth` (default
  `1`), bounded by `MAX_CARDS` (`8`) and `MAX_CHARS` (`40000`). Overflow IDs are listed in
  `dropped`.
- **Automatic correction attachment:** Every `correction` card with `status: approved` whose
  `corrects:` matches a card in the bundle is attached automatically and named in `corrections`.
  Draft or superseded corrections are ignored.
- **Replaced and retired neighbours:** A link to a card that is
  [replaced or retired](#replaced-and-retired-cards) is not followed.
- **Trust boundary reminder:** `client` is caller-selected retrieval context, not access control.
  See [Identity, and what it is not](../guides/serving-cards.md#identity-and-what-it-is-not).

### Replaced and retired cards

One rule (`src/hive/serve/lifecycle.py`) decides for shared cards and project notes alike. A card with
`status: superseded` or `status: retired` is no longer current, unless its `until` date is still to
come: a card whose replacement starts tomorrow is current today. A correction has no such date: it
applies only while its status is `approved`.

| Request | What it gives |
|---|---|
| `find_concepts`, `list_concepts`, a link that `resolve` follows | The card is left out |
| `get_card`, `GET /card/{card_id}`, an ID given to `resolve` | The card, then one line that says it is no longer current and which card to read instead |

The line names the current card whose `supersedes:` leads to this one, through any card that was
replaced in turn, or says that there is none. For a shared card only shared cards are named: the
reader may not be in the project whose card replaces it there.

Keep the old file in Git with its new status, as Hive App's
[export folder](hive-app.md#export-folder) does. A deleted file answers `No card found`, which names
no replacement.

### Cards that cannot be read

Search leaves out a card that it cannot read, and the other cards answer as before. There are two
kinds of fault:

- **The header cannot be read.** Its YAML is broken (an unquoted colon in a title is enough), it
  holds a date that does not exist, or the file is not UTF-8 text.
- **Search cannot use a value.** The `title` or `description` is not text (a bare number is not), or
  `tags` is a single number or date instead of a list.

| Request | Header cannot be read | Search cannot use a value |
|---|---|---|
| `find_concepts`, `list_concepts` | The card is left out | The card is left out |
| A link that `resolve` follows | The card is left out | The card, as any other |
| An ID given to `resolve` | The text of the card, without the cards it links to | The card, as any other |
| `get_card`, `GET /card/{card_id}` | The text of the card | The text of the card |
| An approved correction | It is not attached to the card it corrects | It is not attached |

A file that is not UTF-8 text has no text to give, so a request for that card by its ID fails.

The server log names each such card once, with the reason and, for broken YAML, the line.
`GET /healthz` keeps status `200`, because the server works, and names the shared cards:

```json
{"ok": true, "unreadable_cards": ["kites/tape"], "unreadable_client_cards": 1}
```

A client's cards are only counted there, because their IDs name the client; the log has the IDs.
Each field is absent when there is nothing to name. The answer tells what the server found when it
last read the cards: at startup, and after a change at the next search, listing or metrics scrape.

Before you serve the cards, `hive cards corrections-lint` (shared cards) and
`hive cards memory-lint` (client memory) name each header they cannot read and go on with the others.
They do not look for a `title`, `description` or `tags` that search cannot use, and `memory-lint`
checks only the dates in `since` and `until`.

## Search

`find_concepts` (`src/hive/serve/ranking.py`) runs deterministic **BM25F + exact-identifier** ranking
over the scoped candidate set with zero model calls:

- **BM25F fields and weights:** `title` (`3.0`), `id` (`2.5`), `tags`/`facets` (`2.0`),
  `description` (`1.5`), and cached body terms (`0.5`), with `k1 = 1.2` and per-field length
  normalisation. Document frequency is computed live over the scoped collection.
- **Exact-identifier boost:** `hive.gen.exact_index.ExactIdentifierIndex` matches exact technical
  tokens (error codes, dotted keys, API paths, table/symbol names) by strict normalized equality,
  weighting card-own identifiers (`8.0`) above identifiers propagated from cited records (`6.0`).
  Cited-record propagation runs only when the query contains exact identifiers and indexes only
  the records cited by the scoped candidate cards.
- **Date and status filtering:** Skips project notes in `draft`/`pending` status or outside their
  `since` (inclusive) / `until` (exclusive) date bounds, and every
  [replaced or retired card](#replaced-and-retired-cards). The dates and any other status of a
  live shared concept card are not read.
- **Stopwords:** Queries made solely of English function words return `[]`.

## Records

Exact extracted source records live under `RECORDS_DIR/<product>/` (shared) and
`CLIENTS_DIR/<client>/` (client-scoped, with `documents/`, `mappings/`, `tables/` and `diagrams/` directly under it). Record IDs have the form
`<namespace>/<doc|mapping|table|diagram>/<name>@<version>[#<element>]`.

- `find_records` searches record text and metadata within the active scope.
- **Bulk table cap (`10,000` rows):** A `table` record whose row count in `record.yaml` is above
  `10,000` (`BULK_TABLE_ROWS`) is indexed by its `record.yaml` summary only (sheet names,
  headers, row count, and source files); its `rows.jsonl` is never read into the search index.
  Table records with `10,000` or fewer rows keep full row-level indexing.
- `get_record(record_id, client=None, offset=0, mode="auto", sections=None, table_format="markdown")`:
  - **`mode="auto"` (default):** On whole document records, returns the full body plus
    `sections`/`tables`/`figures` outline (`inline_full: true`) in one call when the body is
    `<= 16,384` bytes (16 KB); otherwise returns the outline (`inline_full: false`) with
    `text_bytes` and a hint to request `mode="full"` or `sections=[...]`.
  - **Bulk table records (`> 10,000` rows):** Returns the `record.yaml` summary (`summary_only: true`,
    `row_count`, `sheets` with their headers, and `source_files`) without loading `rows.jsonl` or inlining
    every row.
  - **`mode="full"` / `mode="outline"`:** Forces paged full text (`offset`, up to `MAX_CHARS`) or
    outline only.
  - **`sections=["sec-a", "t1"]`:** Fetches multiple named sections or tables in requested order
    within `MAX_CHARS`, reporting overflow in `truncated_sections`.
  - **`table_format="markdown"` (default):** Renders tables as compact Markdown pipe tables (with
    a leading `row` column holding row IDs) or `- [row id] key: value` lines for 2-column tables.
    Pass `table_format="json"` for the raw JSON row array.
  - Reports `newest_versions` when a newer extracted version exists; `{--text--}` marks a DOCX
    deletion and `{++text++}` marks an insertion.

## Search index

Without an index, the server parses the folders into memory: every card, every database-object
manifest and, for each client that asks, that client's records. `hive index build` does that work
once, ahead of time, and writes one SQLite file of FTS5 postings and exact identifiers, with no
vectors or embeddings. It needs only the base install.

```bash
hive index build --out /path/to/corpus.sqlite   # the corpus settings of hive serve are the defaults
INDEX_PATH=/path/to/corpus.sqlite hive serve
```

- **Cards and a store snapshot.** With `--cards`, `--snapshot` and `--corpus`, the build first
  [puts reviewed cards and a snapshot together](corpus-store.md#serve-cards-and-a-snapshot-together)
  in a new folder, and indexes that folder.
- **Same answers.** The index changes where the words come from. Client, product, kind, date and
  card scoping, and the scoring, are the code that serves without it. `get_card`, `get_record` and
  `resolve` still read the files.
- **Used only while it is current.** The index holds the name, size and SHA-256 of each file it
  was built from. Cards, database objects and each record folder are checked on their own. A part
  whose files were added, removed or changed is searched from the folders, as with no index, and
  the log says which file differs. Build the index again after the corpus changes.
- **Fallback.** A damaged file, or one that another version of Hive built, is not used, and the
  log says why. An `INDEX_PATH` that names no file refuses at startup.
- **Read-only.** The server opens the file read-only and writes nothing beside it, so it can sit
  on a read-only mount. A build writes a new file and renames it into place, and a running server
  takes it up at its next search.
- **Deterministic.** The same files and the same version of Hive, on the same Python and SQLite,
  give the same bytes, wherever the folders are. They can be plain folders or a Git checkout.
- **A record that cannot be read fails the build**, and the index from before stays. A
  [card that cannot be read](#cards-that-cannot-be-read) does not: the build names it and leaves
  it out.
- **Client text.** With `CLIENTS_DIR` set, the file holds client cards and records. Protect it as
  you protect `CLIENTS_DIR`.

## Visual assets

When `ASSETS_DIR` is configured (disjoint from `CONCEPTS_DIR`, `CLIENTS_DIR`, and `RECORDS_DIR`),
`get_card` appends a plain-text list of in-scope asset IDs (`shared/<path>` or
`clients/<client>/<path>`), and `get_asset(asset_id, client=None)` returns metadata JSON plus a
base64 image block.

Guardrails in `src/hive/serve/assets.py`:

- Allowed MIME types verified from file magic bytes: `image/png`, `image/jpeg`, `image/webp`,
  `image/gif`.
- Hard size cap: `3.75 MiB` (`3,932,160` bytes, fitting within 5 MiB base64).
- Path traversal, symlinks escaping `ASSETS_DIR`, client scope mismatches, and any asset listed in
  `held-back.txt` are refused.

## Skills

A corpus ships its own skills, because they name its products and vocabulary.
[`hive corpus skills`](hive-corpus.md#skills) writes the four retrieval skills from the corpus's
settings, and a corpus may add skills of its own. Set `SKILLS_DIR` to the corpus's skills folder and the MCP door serves them with the Skills
extension (`io.modelcontextprotocol/skills`), using the `Skills` class of the `mcp` library:
`server/discover` advertises it, `skills/list` and `skills/get` return each skill's frontmatter and a
manifest of its files with SHA-256 digests and sizes, each file is a `skill://<name>/<path>`
resource read with `resources/read`, and `resources/directory/read` lists a skill's folders. An
assistant that supports the extension, such as Claude, loads a skill only when it needs it.

- One subfolder per skill, holding a `SKILL.md` whose frontmatter `name` equals the folder name and
  which has a `description`. Files directly in `SKILLS_DIR`, such as a README, are not served, and
  neither are names starting with a dot or `__pycache__` folders inside a skill.
- A folder with no skill, a subfolder with no `SKILL.md`, a skill that fails a check (name,
  description, frontmatter the library refuses, such as YAML aliases or tags, over 512 files or
  16 MiB), a symbolic link anywhere, or a file or folder it cannot read refuses at startup, naming
  `SKILLS_DIR` and the file. The file count and size are taken before any file is read.
- Frontmatter values are typed by the YAML 1.2 core schema, as a client verifying the entry types
  them, so an unquoted date such as `since: 2026-10-09` is served as the text `"2026-10-09"`.
- Skills are read once at startup and served from that snapshot, so a changed skill takes effect on
  the next restart. Empty `SKILLS_DIR` serves no skills and advertises no extension.

The retrieval skills in the repository's [`skills/`](../../skills/README.md) folder are written from
the [example settings](../../skills/example-settings.yaml). Its `author-a-course`, `contribute` and `review` skills belong to the Hive App connector,
which serves them itself.

## Semantic layer (optional, off by default)

Controlled solely by `TYPESAFE_API_KEY`. When empty, serving makes zero network calls. When set,
`hive serve` consults the model-neutral System One contract (`src/hive/gen/systemone.py`) to reorder
the deterministic candidate union on `find_concepts`:

- **Privacy projection:** Only denylist-redacted query text (`SYSTEMONE_QUERY_DENYLIST`) and
  `title` + `description` of cards attested `shareable: true` leave the host. Client-scoped card
  text is refused structurally; card bodies, IDs, and caller identities never leave.
- **Calibration posture gate:** `jev-1.13.0` carries the built-in compatibility posture. Any other
  `SYSTEMONE_MODEL` degrades to the labelled deterministic fallback (`ranking: "deterministic_fallback"`)
  until declared in `SYSTEMONE_CALIBRATED_MODELS` after calibration. The wire label `"jev"` is
  preserved for compatibility.
- **Fail-open resilience:** Caching (`SYSTEMONE_CACHE_TTL_S`), timeouts, and a circuit breaker
  (`SYSTEMONE_BREAKER_THRESHOLD` / `SYSTEMONE_BREAKER_COOLDOWN_S`) fall back to deterministic
  order on errors. `parse_response` treats any answer set not matching the exact questions asked
  as malformed and degrades safely.

### One request per read

Relevance judgments for a read go in **one byte-bounded HTTP request** (`SYSTEMONE_BATCH_MAX_BYTES`,
default `64000`, minimum `1024`), splitting into the minimum number of bounded batches only for
unusually wide unions. Optional facet routing (`FACET_TAXONOMY_PATH`) adds one request per query.
Calibrate `SYSTEMONE_RELEVANCE_FLOOR` with [Calibrating the semantic layer](../guides/calibrating-the-semantic-layer.md).

## The ledger

Postgres (`LEDGER_DSN`) stores the `objective`, `entry`, and `memory` tables keyed by `owner`. There is
no SQLite or local file fallback: `TOOL_PROFILE=full` refuses to start when `LEDGER_DSN` is empty.
The server does not open a connection at startup.

## The evaluation harness

`hive serve` provides two offline evaluation tools documented in
[Evaluating a corpus](../guides/evaluating-a-corpus.md): single-turn `python -m hive.serve.run_eval`
and multi-turn raw-source `hive eval-deep`.

### A model that returns nothing fails the run

In both `run_eval` and `eval-deep`, an empty reply from any model role (`select`, `answer`, or
`judge`) is treated as a missing measurement, never as a zero score. Both harnesses persist their
output reports with the failing role recorded, print a diagnostic naming the setting, and exit `1`.
