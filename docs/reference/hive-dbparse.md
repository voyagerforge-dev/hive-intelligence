# hive-dbparse

Schema DDL and MySQL catalog exports to cards. Package `hivedbparse`, CLI `hivedbparse`. Deterministic and model-free.

Narrative version: [database objects](../guides/database-objects.md).

## Running

```bash
hivedbparse --src <ddl-tree> --out <output-dir> [--product NAME] [--limit-modules N]
hivedbparse --info-schema <export.xlsx> --out <output-dir> [--product NAME] [--snapshot LABEL]
```

| Option | Does |
|---|---|
| `--src` | root of the Oracle and DB2 DDL tree (mutually exclusive with `--info-schema`) |
| `--info-schema` | MySQL `information_schema.COLUMNS` `.xlsx` workbook |
| `--out` | where cards and the manifest go |
| `--product` | card id prefix and `product` facet, default `db`. Set it - see [naming the product](#naming-the-product) |
| `--limit-modules` | cap files per dialect and kind, for a DDL smoke run |
| `--snapshot` | label an `information_schema.COLUMNS` import in card frontmatter, title and tags |

## The flow

```mermaid
---
config:
  theme: base
  fontFamily: "-apple-system, BlinkMacSystemFont, Segoe UI, Noto Sans, Helvetica, Arial, sans-serif"
  themeVariables:
    fontSize: "16px"
    primaryColor: "#f3ead6"
    primaryTextColor: "#1f2a1f"
    primaryBorderColor: "#2f5d50"
    lineColor: "#4f7f70"
    textColor: "#1f2a1f"
    edgeLabelBackground: "#fdfaf3"
    clusterBkg: "#faf6ee"
    clusterBorder: "#8a9a95"
    titleColor: "#1f2a1f"
  sequence:
    actorMargin: 24
    messageMargin: 24
    width: 120
---
flowchart TB
    accTitle: The hive-dbparse flow
    accDescr: parse reads Oracle and DB2 DDL independently, reconcile unions them by object name, and emit writes cards, a manifest and logs. A verification gate fails the run if anything was unparsed or the counts do not match.
    parse["parse<br/><i>Oracle and DB2 independently</i>"]
    parse --> reconcile["reconcile<br/><i>union by object name</i>"]
    reconcile --> emit["emit<br/><i>cards, manifest and logs</i>"]
    emit --> gate{"verification gate<br/>unparsed means fail · counts must match"}
    gate -->|pass| done["successful run"]
    gate -->|fail| failed["nonzero exit<br/><i>generated files remain</i>"]
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
```

Oracle and DB2 are parsed independently, then unioned into one dialect-tagged model per object.
For failure handling, see [the verification gate](#the-verification-gate).

Handles `CREATE TABLE`, `COMMENT ON`, `ALTER`, `CREATE INDEX`, `CREATE SEQUENCE`, and
`CREATE [OR REPLACE]` routine units.

## Why deterministic

Every step is driven by a SQL tokenizer and AST plus exact character-slice arithmetic. The same
input always produces byte-identical cards, and routine bodies are copied verbatim rather than
summarised.

A schema is already structured. A model could only add the possibility of getting a column type
wrong, and a schema card that is subtly wrong is worse than no card, because it is believed.

## The verification gate

**No unparsed construct may be silently dropped.** If the parser meets something it does not
understand, the run fails. The gate is evaluated after generated files are written, so a failed
run exits nonzero but leaves those files in place. Consume output only after a successful exit;
discard a failed run's output before trying again.

This is inconvenient by design. A partial schema corpus answers "does this table have a status
column" with a confident "no" when the truth is that the parser choked on that file. A missing
corpus produces an error that someone fixes; a corpus with holes produces wrong answers that
someone believes.

An unparsed construct is a parser bug to fix, not a file to exclude.

## MySQL information_schema.COLUMNS imports

`hivedbparse --info-schema` converts MySQL `information_schema.COLUMNS` spreadsheets (`.xlsx`) into per-table `dbobject` cards.

The importer uses only the Python standard library (`zipfile` and streaming `xml.etree.ElementTree.iterparse`).
It refuses any XML member that declares `<!DOCTYPE` or exceeds its byte limit.

- **Catalog sheets:** Code scans each worksheet for a header row with `TABLE_SCHEMA`, `TABLE_NAME`, `COLUMN_NAME` and `DATA_TYPE` (case-insensitive).
  Code skips scratch sheets without those columns and lists them in the run summary.
  A workbook with no catalog sheet fails the run.
- **Schema filtering:** Code skips built-in MySQL system schemas (`information_schema`, `mysql`, `performance_schema`, `sys`).
- **Grouping and order:** Code groups columns by `(TABLE_SCHEMA, TABLE_NAME)` and sorts them by `ORDINAL_POSITION`.
  Rows without a numeric `ORDINAL_POSITION` keep their source order.
  Code ignores a row with no schema, table or column name.
  If a column repeats, code keeps the first row and logs the repeat in `conflicts.log`.
- **Metadata:** Cards keep `COLUMN_TYPE`, `IS_NULLABLE`, `COLUMN_KEY`, `COLUMN_DEFAULT`, `EXTRA` and `COLUMN_COMMENT`.
  Without `COLUMN_TYPE`, code uses `DATA_TYPE`. It adds the length for `char` and `binary` types, and the precision for `decimal` and `bit`.
  Columns with `COLUMN_KEY` set to `PRI` populate `## Primary key`.
  Without `IS_NULLABLE`, the Null cell is empty. Without `COLUMN_KEY`, the primary key reads `unknown`.
- **Output and snapshots:** Cards land under `<out>/tables/<schema>/<table>.md` with id `<product>/db/tables/<schema>/<table>`.
  Frontmatter includes `type: dbobject`, `kind: table`, `product`, `schema`, `table`, `platform: [mysql]` and `sources`.
  Pass `--snapshot LABEL` to tag the snapshot in the title, frontmatter, tags and `manifest.jsonl`.
- **One snapshot per corpus:** A corpus holds one active catalog snapshot per table. The label is not part of the card id or path.
  If you import a newer snapshot into the same `--out`, it replaces the cards of the previous snapshot in place. Card ids stay stable across catalog upgrades.
  The importer does not delete the card of a table that the newer export no longer holds.

## Modules

| Module | Purpose |
|---|---|
| `model.py` | the dataclasses carrying parsed state: `Column`, `Table`, `PlsqlObject` |
| `parse_tables.py` | `CREATE TABLE` to `Table` via AST, with token-level fallbacks for storage and constraint noise |
| `parse_aux.py` | attach comments, foreign keys, indexes and sequences onto existing tables |
| `parse_plsql.py` | slice routine units by tokenizer boundary detection; bodies captured verbatim |
| `parse_info_schema.py` | stream MySQL `information_schema.COLUMNS` `.xlsx` workbooks into `Table` models |
| `reconcile.py` | union the two dialect runs into one dialect-tagged model per object |
| `emit.py` | render cards and manifest lines |
| `run.py` | walk, parse, reconcile, write, gate |

## Internals

Module-level detail for the walk, parsers, reconciliation and verification gate.

### What the walk actually covers

Three locations per dialect, and the third is the one that is easy to miss:

| Location | Holds |
|---|---|
| `DBScripts/Product/*.sql` | module files, **non-recursive** |
| `DBScripts/Seed/Product/<module>/` | the base-schema catalogs, where the bulk of the classic tables are declared |
| `DBScripts/Product/PLSQL_Objects/*.sql` | dedicated PL/SQL units |

Subdirectories under `Product/` (`Seed/`, `Archive/`, `Upgrade/`, `CreateSchema/`) and the
non-`Product` `Seed/` subtrees (`Archive/`, `Merges/`, `Shared/`) are **never walked**. Under
`Seed/Product`, per-table INSERT seed-data files carrying no object DDL are skipped by content.

> **Pointing this at only `Product/*.sql` produces a corpus that looks complete.** The base-schema
> catalogs are disjoint from the module files, so omitting them drops many tables while
> every gate passes: a gate that verifies completeness against its own input cannot tell you the
> input was incomplete.

`module` comes from the source filename stem for `Product/*.sql` and `PLSQL_Objects/*.sql`, and
from the `<module>` directory name under `Seed/Product/<module>/`. `source_files` records the
actual path each object was read from, which is what makes a PL/SQL card's `sources:` point at its
real file rather than a synthesised module name.

### The gate, precisely

**The gate is hard on exactly one thing: unparsed objects.** That is the only case that silently
drops unique content.

The run always finishes the full walk before raising, so the error can report exactly what did and
did not work. `parse_tables` and `parse_plsql` log a warning with a source snippet rather than
skipping quietly, including a `CREATE OR REPLACE` whose object-kind keyword matches no known
PL/SQL kind. Warnings are captured per file, so each is attributed to where it came from.

**Same-name duplicates within a dialect do not fail the run.** A duplicate is at worst two
near-identical definitions where one gets carded, which is not a drop of unique content. Each is
deduped keeping the first seen, **both** source files are recorded on the survivor, and a line
naming the object, the files, and whether they are identical or differ is appended to
`conflicts.log`. Visible, never silent, never fatal.

Two things are *not* logged as duplicates because they are legitimate merges: a cross-dialect match
of the same name, and a package spec paired with its body.

The emitted-equals-parsed count check is a **cheap consistency assertion, not the primary
protection**.

> **The gate counts; it does not diff.** A change that rewrites existing cards passes it cleanly.
> Require an additive-only git diff on any re-run.

### `parse_tables.py`

sqlglot with a dialect map. **sqlglot has no native DB2 dialect**, so DB2 DDL is parsed with the
generic ANSI dialect; the logical label is kept for tagging regardless of what parsed it.

Where sqlglot bails on physical-storage clauses (`TABLESPACE`, `STORAGE (...)`, `PCTFREE`), a
token-level **fragment fallback** extracts the parseable `CREATE TABLE` head by paren matching.
Oracle's inline `USING INDEX TABLESPACE` needs separate handling because it sits *inside* the
parens, where paren-matching cannot trim it.

### `parse_aux.py`, `parse_plsql.py`

`parse_aux` overlays the out-of-line facts: `COMMENT ON` kept **verbatim** as the human
description, foreign keys, indexes, sequences.

`parse_plsql` captures each unit's signature and **full body as a verbatim character slice**, so
nothing is paraphrased or normalised. Unit boundaries come from the tokenizer:

> **A `/` terminates a unit only when it stands alone on its line.** That is the SQL\*Plus
> terminator. Treating every `/` as a boundary truncates any body containing a division.

Units are captured from both the dedicated PL/SQL files and inline in the module files. Most
triggers and views live inline, so skipping inline capture drops a large fraction of the tier.

### `reconcile.py`

Matches objects across dialects by name. Oracle is the structural base; DB2 contributes `type_db2`
on matching columns. PL/SQL bodies are unioned by name with a **whitespace-normalised** body
comparison, so an identical body renders as "identical" rather than as two copies. Package spec and
body are merged into one unit.

### `emit.py`

One card and one `manifest.jsonl` line per object, with a **deterministic `card_id`**, so a re-run
over unchanged DDL produces byte-identical output and an empty diff. Frontmatter is written through
safe YAML.

## Tests

Fakes, DDL fixtures and generated workbooks only. No database is needed, because the parsers read files. Use
`uv run pytest --collect-only -q` in `tooling/hive-dbparse/` for the current inventory rather
than a count written down here.

## Output

One markdown card per object, plus `manifest.jsonl` recording what was parsed, plus (when
non-empty) `conflicts.log` recording objects defined more than once across source files and
`unattached.log` recording out-of-line comments, keys or indexes whose target table was not parsed.

Cards land under `<out>/tables/` and `<out>/plsql/` (typically pointed at
`concepts/<product>/db/`). They are excluded from the concept index and reached through
`find_db_objects` or by id.

Foreign keys render as links to the referenced table's card, so the schema graph is navigable
rather than a flat listing.

The job atomically replaces `.hive-schema.run.json` in the output directory. The version 1
record names `database_schema`, gives UTC start and finish times and the product, and counts actual
card writes. For `--src`, `input` also holds the DDL root, the module limit and, as `item_count`,
the number of files read. For `--info-schema`, `input` holds the workbook path,
`mode: information_schema`, the snapshot label or null and, as `item_count`, the number of sheets
scanned. A failed verification gate or a failed import still writes a `failed` record, with reason
counts but no SQL snippets, and raises the original error. A record that cannot be written is logged
as a warning and skipped; it never fails the job.

## Re-running

Idempotent. Re-run when the schema changes and diff the output: because nothing was paraphrased,
the diff is exactly the schema change, which makes it a usable review artifact in a way a
model-generated diff never is.

There is no service and no deployment directory. This runs once, or when the schema changes.

## Naming the product

`--product` sets the card id prefix and the `product` facet, defaulting to the neutral `db`.

The value threads through everything rendered, not just the ids: foreign-key links, trigger links
and the facet. A schema parsed under the wrong product produces cards whose links point at ids that
do not exist, so set it explicitly.
