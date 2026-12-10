# hive-ingest

Ingest tools for a folder of technical files, over local MCP.

[![PyPI](https://img.shields.io/pypi/v/vf-hive-ingest.svg)](https://pypi.org/project/vf-hive-ingest/)
[![Licence: Apache 2.0](https://img.shields.io/badge/licence-Apache--2.0-blue.svg)](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/LICENSE)

Part of [Hive Intelligence](https://github.com/voyagerforge-dev/hive-intelligence), built as
something different from traditional RAG - simple to understand, operate and create, usable with AI
subscriptions without having to pay for API costs, and based on the
[OKF card format](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/concepts/cards.md).
Hive Intelligence turns a body of documentation into reviewed, git-versioned concept cards and exact
records and serves them to any MCP or REST client - no vector index, no embeddings, and no model call
at serving time by default.

The `decide` and `place` steps need your own TypeSafe Jev key once a question reaches Jev: see
[The Jev key](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/reference/hive-ingest.md#the-jev-key).

`scan_folder` accounts for every file of a folder. Each file gets a handler, the state
`ambiguous`, or the state `unhandled` with a reason. A routing file in the folder and each
credential file - including inside ZIP archives and Office packages - are `excluded` before any handler
sees them. Secrets inside text and tables are masked as `[masked]` before records or model excerpts
are written. `decide` settles the ambiguous files on an escalation ladder: code,
then Jev (TypeSafe's System One model, with your key), then Claude in your own session, then a
person. The scan calls no model. `extract_documents` makes document records from DOCX, PPTX, PDF,
HTML, Markdown and plain text files with Docling, recovering pictures Docling drops. The tracked changes of a Word file are in its
record as CriticMarkup. Page headers and footers are listed as left out, and anything lost is
listed as a gap. Copyright lines, contents entries and repeated pictures are left out and listed too.
`extract_sheets` makes mapping records and table records from XLSX and CSV files, which it reads
itself. Each field of a mapping stays in one row with its mapping values. Where it is unsure of a
header row, or of a row that may be a title, it asks a question on the same ladder.
`extract_diagrams` makes diagram records from Visio and PowerPoint shapes, metafile text and
pictures. Your session transcribes the pictures that code cannot read, and each label is checked
against the files. A transcription becomes a record only after that check and the review of its
edges and texts. `decide` also judges the passages of a document record that may be bloat. A person
restores a left-out element of a document record with `hiveingest restore`. `run_apispec` builds
records from the API specifications of a job with `vf-hive-apispec`. `find_gaps` shows what a
corpus lacks or holds weakly. `place_record` says where each element of a record belongs in a
corpus, and your session writes the proposed change. Neither tool writes into the corpus.

**Full documentation: [docs/reference/hive-ingest.md](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/reference/hive-ingest.md)**, which covers the commands,
the tools, the ledgers, the credential check, the records, bloat removal, tracked changes, the gap
map, placement and the routing file.

## Model calibration and replay

Each Jev decision kind (`handler`, `header-row`, `title-row`, `bloat`, `picture`, `edge`, `text`,
`placement`) uses its own `act` / `lean` floors and `alone` allowlist tied to an exact
model version (default `jev-1.13.0`, overridable via `--model`). The `jev-1.13.0` floors were
measured on spreadsheet routing only, and every kind uses them.
Boilerplate (`bloat`) is keep-only under every model: Jev may settle `keep` alone, never `remove`,
and unsure or `remove` answers settle `keep` under the `bloat-safe-keep` rule. Transcribed
text checks (`text`) never settle `wrong` alone. A model needs a calibration entry for every
decision kind. Other models and floating aliases such as `jev-latest` are refused.

Before adding a new Jev version to the calibration table, replay saved person and Claude decisions
from a published run's `decisions.jsonl`:

```bash
hiveingest replay-calibrate path/to/decisions.jsonl \
  --model jev-1.14.0 \
  --out /tmp/replay-1.14.json \
  --max-spend 15 \
  --max-items-per-kind 3000
```

The command skips credential-bearing records, caches answers in `<out>.cache.jsonl` (or `--cache`)
without storing passage text, prints only counts and proposed floors to stdout, and writes per-kind
agreement, floor precision, and a proposed calibration entry to `--out`. A proposed `act` floor
needs at least 20 decided items with no disagreement, and the output gives the 95% Wilson lower
bound on its precision.

## Install

`vf-hive-ingest` reaches PyPI with its first release.

```bash
pip install vf-hive-ingest                     # talks to a docling-serve
pip install "vf-hive-ingest[local-docling]"    # adds Docling on this machine
hiveingest --help
```

## From source

```bash
cd tooling/hive-ingest
uv sync --extra dev     # install
uv run pytest -q        # test
uv run hiveingest --help
```

This file is deliberately short. Everything else lives in the reference doc, so there is one
place to keep current rather than two that drift apart.
