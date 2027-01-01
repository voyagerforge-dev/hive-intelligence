# Corpus store

A corpus store is an optional folder outside Git for the files that Hive generates. Name it with
[`CORPUS_STORE_DIR`](configuration.md#corpus_store_dir). [`hive ingest`](hive-ingest.md),
[`hive dbparse`](hive-ingest.md#database-schemas) and
[`hive apispec`](hive-ingest.md#api-specifications) then write there, and `hive store` snapshots
it. A corpus in Git stays fully supported: leave the setting unset.

```bash
mkdir -p <store>
export CORPUS_STORE_DIR=<store>
```

```text
<store>/
  data/                      generated files, laid out like a corpus folder
    concepts/<product>/db/   database cards and manifests (hive dbparse, hive apispec)
    ingest-runs/<job-id>/    ingest jobs: ledgers, decision logs and the records they built
    records/  clients/       records that you copy out of jobs for hive serve
  snapshots/<name>/          dated copies of data/, each with a SHA256SUMS file
```

With the store set, `--jobs-dir`, and the `--out` of `dbparse` and of an `apispec` build, may only
name folders below `<store>/data`. Jobs that already exist in another job folder are not moved:
unset the variable to continue them.

`hive dbparse`, `hive apispec build` and `hive ingest apispec` can omit `--out`. Their output then
goes to `<store>/data/concepts/<product>/db/`, and API record ids start with `<product>`.
`hive apispec check` still needs `--out`.

Ingest builds records inside its job folder, with or without a store. To serve them, copy them to
`<store>/data/records/<product>/` or `<store>/data/clients/<client>/`, then point `RECORDS_DIR` or
`CLIENTS_DIR` at the folder. `hive serve` reads a client's cards and records from the one
`CLIENTS_DIR`. When the cards are in Git,
[put them together with a snapshot](#serve-cards-and-a-snapshot-together).

## Snapshots

| Command | Purpose |
|---|---|
| `hive store build` | Copy `<store>/data` into a new snapshot named by its UTC time, with one SHA-256 line per file |
| `hive store verify <snapshot>` | Read every file again and list the changed, missing and unlisted ones |
| `hive store compare <snapshot> [<other>]` | List added, removed and changed files between two snapshots, or between a snapshot and the data |
| `hive store restore <snapshot> <folder>` | Verify the snapshot, then copy its files into a folder |

`<snapshot>` is a name under `<store>/snapshots/`, or the path of a snapshot folder, such as a
copy on another disk. Each command prints JSON. It exits `1` when it refuses or when `verify`
finds a difference.

- A snapshot holds plain files only. `build` refuses a link, and skips lock files and unfinished
  writes. Run it when no job is writing, so the files belong to one moment.
- A file that did not change is a hard link to the same file in the snapshot before, where the
  filesystem allows it. Snapshot files are read-only: do not edit them.
- `SHA256SUMS` has the format of GNU `sha256sum`, so `sha256sum -c SHA256SUMS` checks a snapshot
  without Hive. The uutils `sha256sum` of Ubuntu 26.04 cannot read the line of a name that holds a
  backslash or a line break: use `gnusha256sum` there.
- `restore` never replaces a file. When the folder holds other content at one of the paths, it
  writes nothing.
- A snapshot in the store is on the same disk as the data. Copy `<store>/snapshots` elsewhere
  for a backup.

## Serve cards and a snapshot together

`hive serve` reads one folder each for cards, client folders and records. To serve reviewed cards
kept in Git with the files of a snapshot, build the [search index](hive-serve.md#search-index) from
both. The command also writes the folder that the server reads:

```bash
hive index build --cards <corpus-checkout> --snapshot <snapshot> --corpus <new-folder> --out <index>

CONCEPTS_DIR=<new-folder>/concepts CLIENTS_DIR=<new-folder>/clients \
RECORDS_DIR=<new-folder>/records INDEX_PATH=<index> hive serve
```

Leave out the variable of a folder that the new folder does not have.

- The command verifies the snapshot, then writes `concepts/`, `clients/` and `records/` of both
  sides into the new folder. It does not copy ingest job folders.
- A path that the two sides hold with different bytes refuses the whole run, and so does a link.
- The new folder must not exist or must be empty, so a card removed since an earlier build cannot
  stay. Build each revision into a new folder.
- Where the cards folder has a `corpus-manifest.yaml`, the new folder keeps its folder names and
  the manifest.
- The output names the snapshot and the SHA-256 of its `SHA256SUMS`. Record them with the revision
  of the cards.
- Only its owner can read the new folder, because it can hold client text. A server that runs as
  another user needs read access.
