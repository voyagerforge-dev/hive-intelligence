# Database objects

`hive-dbparse` turns database schemas into `dbobject` cards. No model is involved at any point.

`hive-dbparse` supports two mutually exclusive inputs:

1. **Oracle and DB2 DDL trees (`--src`):** parses SQL files with a dialect-aware AST parser.
   ```bash
   cd tooling/hive-dbparse
   uv run hivedbparse --src /path/to/ddl --out /path/to/output --product <product>
   ```
   Pass `--limit-modules N` to cap files per dialect and kind during a smoke run.
2. **MySQL `information_schema.COLUMNS` `.xlsx` workbooks (`--info-schema`):** streams rows using
   Python's standard library (`zipfile` and `xml.etree.ElementTree.iterparse`). It refuses
   `<!DOCTYPE` and oversized XML members, and writes one `dbobject` card per table under
   `<out>/tables/<schema>/<table>.md`.
   ```bash
   cd tooling/hive-dbparse
   uv run hivedbparse --info-schema /path/to/export.xlsx --out /path/to/output \
     --product <product> --snapshot <label>
   ```
   System schemas (`information_schema`, `mysql`, `performance_schema`, `sys`) and scratch sheets
   without the four required catalog headers (`TABLE_SCHEMA`, `TABLE_NAME`, `COLUMN_NAME`,
   `DATA_TYPE`) are skipped automatically. `--snapshot` tags frontmatter, title, tags, and
   `manifest.jsonl` without changing the card id, so re-importing a newer snapshot updates table
   cards in place. See [the MySQL import reference](../reference/hive-dbparse.md#mysql-information_schemacolumns-imports).

## Automatic routing during `hive-ingest`

When `hiveingest scan` sees an unencrypted `.xlsx` workbook with `TABLE_SCHEMA`, `TABLE_NAME`,
`COLUMN_NAME`, and `DATA_TYPE` headers, it classifies the file as `information-schema-xlsx`. The
`dbobject` handler claims it with `certain`. Run `hivedbparse --info-schema` on those claimed
workbooks to emit the table cards into `concepts/<product>/db/`. Encrypted workbooks stay ordinary
`xlsx` files because `hivedbparse` does not decrypt spreadsheets.

## Why no model

A schema is already structured. A table has a name, columns with types, keys and constraints, and a
model adds nothing except the possibility of getting one of them wrong.

The consequence matters more than the reasoning. **A schema card is either exactly right or the
run failed.** There is no middle state where a column is subtly misdescribed, because nothing ever
paraphrased anything.

## The verification gate

See [the verification gate](../reference/hive-dbparse.md#the-verification-gate) for failure
conditions, why they matter, and safe handling of generated output.

## The on-demand tier

Database-object cards are **excluded from the concept index**. They do not appear in
`GET /concepts` or in `list_concepts`.

A real schema is large: many more database objects than concept cards, so including
them would mean schema rows dominate the index and a search for a business concept returns table
names.

They are reached through `find_db_objects` instead, which searches them directly, and resolved by
id like anything else:

```
GET /card/<product>/db/tables/ORDERS
GET /card/<product>/db/plsql/ORDER_TOTAL
```

The ids are path-derived, as with every card.

## What a schema card carries

Columns with types and nullability, primary and foreign keys, indexes, and for routines the
signature and dependencies. Foreign keys are rendered as links to the referenced table's card, so
the schema graph is navigable rather than a flat list.

## Re-running

The parse is idempotent and deterministic: the same DDL produces the same cards. Re-run it when the
schema changes, and diff the output. Because nothing was paraphrased, the diff is exactly the
schema change, which makes it a usable review artifact in a way an LLM-generated diff never is.

A manifest is written alongside the cards recording what was parsed, and a conflicts log records
duplicate object definitions across source files.

## Naming the product

`--product` sets the card id prefix and the `product` facet:

```
hivedbparse --src <ddl> --out <dir> --product widgets
#   -> widgets/db/tables/ORDERS, product: widgets
```

It defaults to the neutral `db`. Set it: the value threads into foreign-key and trigger links as
well as the ids, so a schema parsed under the wrong product produces cards whose links resolve to
nothing.
