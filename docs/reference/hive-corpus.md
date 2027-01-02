# hive corpus

A corpus repository keeps its cards, and it states its layout, its rules and its skill settings as
data. The code that applies them is in `vf-hive`, so a corpus keeps no copy of a script or a skill.

| Command | What it does |
|---|---|
| `hive corpus check` | Check card fields, client boundaries, provenance and record citations |
| `hive corpus eval-refs` | Check that every card an evaluation question expects is in the corpus |
| `hive corpus schema` | Check that this Hive supports the schema of a corpus manifest |
| `hive corpus pin` | Check that the corpus pins one published Hive version |
| `hive corpus install` | Build a virtualenv that holds the pinned version |
| `hive corpus skills` | Write the four assistant skills from the corpus's settings |

`pip install vf-hive` is enough for all of them. Each takes the corpus folder from `--root`, or else
from the `CORPUS_DIR` environment variable. Neither has a default: an unset, empty or missing folder
refuses and names the setting.

## The files in a corpus

Each file is at the top of the corpus repository. Copy the example and edit it.

| File | Example | Read by |
|---|---|---|
| `corpus-manifest.yaml` | [example](../../examples/corpus-manifest.yaml) | `check`, `eval-refs`, `schema`, `hive serve` |
| `corpus-policy.yaml` | [example](../../examples/corpus-policy.yaml) | `check`, `eval-refs` |
| `corpus-profile.yaml` | [example](../../corpus-profile.example.yaml) | `check` |
| `corpus-skills.yaml` | [example](../../examples/corpus-skills.yaml) | `skills` |
| `pyproject.toml` | [below](#pin-and-install) | `pin`, `install` |

An unknown key in the manifest, the policy or the skill settings refuses, so that a spelling mistake
cannot switch a rule off.

## The manifest and the schema number

```yaml
schema: 1
folders:
  concepts: concepts   # required
  clients: clients
  records: sources
  eval: eval
```

A folder is a relative path inside the corpus. A folder that the manifest names must exist. Git keeps
no empty folder, so leave a folder out of the manifest until it holds a file.

The schema number is how a corpus and an engine agree. Any Hive version that supports the number
serves the corpus, so the corpus's version pin and the deployed version do not have to be equal.
This Hive supports schema `1`. Another number refuses.

- `hive serve` with `CORPUS_DIR` set needs a supported manifest in that folder.
- `hive serve` without `CORPUS_DIR` reads a manifest beside the `CONCEPTS_DIR` folder, if there is
  one.
- A deployment script can judge a manifest alone, before it serves a new revision:
  `git show <rev>:corpus-manifest.yaml | hive corpus schema --manifest -`.

`hive serve` does not take its folders from the manifest. Set `CONCEPTS_DIR`, `CLIENTS_DIR` and
`RECORDS_DIR` as before, because a deployment may lay the folders out differently.

## Check the cards

```bash
hive corpus check --root .
hive corpus eval-refs --root .
```

`check` also needs a `corpus-profile.yaml`, which declares the corpus's products in `facets.product`
and its clients in `clients`:

```yaml
facets:
  product: [widgets]
clients: [acme]
```

[The example policy](../../examples/corpus-policy.yaml) lists every rule with its default. Three rules
need more explanation.

**Card status.** A card may be `approved`, `draft`, `superseded` or `retired`. A policy that gives its
own `statuses`, such as a copy of an earlier example, replaces that list: add `retired` under
`products` and `clients`, because Hive App writes it when it retires a card.

**Client folders.** With `clients.strict_layout: false`, only the Markdown files under
`<client>/memory/` are cards, and a client folder may hold other files. With `true`, every file under
`clients/` must be a memory card of a declared client.

**Provenance.** `clients.provenance` says how a client card proves that a person reviewed it. A card
passes by one of the routes that the policy names:

- `approved_note`: the card has an `approved-note` source under that prefix. The prefix holds
  `{client}`.
- `hive_review`: the commit that added the card is its own Hive app publication. This route reads
  git history, so the checkout needs the full history (`fetch-depth: 0` in GitHub Actions).
  `--rev` names the commit whose history counts.

A workflow that checks a change from a contributor who is not trusted must take
`corpus-manifest.yaml`, `corpus-policy.yaml` and `corpus-profile.yaml` from the base branch.
Otherwise the change can relax the rules that judge it.

## Pin and install

The corpus's `pyproject.toml` states the engine version in one place, the `engine` dependency group:

```toml
[project]
name = "widget-corpus"
version = "0"
dependencies = []

[dependency-groups]
engine = ["vf-hive==X.Y.Z"]

[tool.uv]
package = false
```

`pin` refuses anything else that could change where the engine comes from: a version range, a Git
or URL source, a second dependency group, a `uv.toml`, or a `[tool.uv]` key that it does not know.
The group may also name `vf-hive-prep` at the same version.

```bash
hive corpus pin --root .                                   # check the file
hive corpus pin --root . --requirements                    # print the pinned requirement lines
hive corpus pin --root . --installed .venv/bin/python      # check an environment too
```

`install` checks the pin, builds a new virtualenv, installs the pinned lines and then proves that
the environment holds them. It removes a virtualenv that is already there, and nothing else. A CI job
has no engine yet, so it runs the command from the newest release:

```bash
pipx run --spec vf-hive hive corpus install --root .       # builds .engine-venv
```

Under GitHub Actions, `install` also sets `ENGINE_PYTHON` for the later steps of the job. Run the
other commands with the pinned version, beside that interpreter:

```bash
"$(dirname "$ENGINE_PYTHON")/hive" corpus check --root .
```

## Skills

```bash
hive corpus skills --root . --out skills
```

The command writes `hive`, `diagnose-an-issue`, `learn-a-topic` and `plan-an-implementation`, each
as `<out>/<name>/SKILL.md`. Point `SKILLS_DIR` at the folder, and `hive serve`
[serves them](hive-serve.md#skills). Commit the result, and run the command again after you change
the settings or the Hive version. It writes over those four files and leaves other skills alone.

[The example settings](../../examples/corpus-skills.yaml) show every key. `product` is the only
required one. Set the others to match what the corpus serves.

| Setting | Effect when off or changed |
|---|---|
| `issue_journal: false` | No text about client `issue` cards |
| `records: false` | No text about `find_records` and `get_record` |
| `schema_cards: false` | No text about `find_db_objects` |
| `assets: true` | Text about `get_asset`, for a server with `ASSETS_DIR` |
| `regimes: <a sentence>` | The skills forbid blending configuration regimes; without it they name product and platform only |
| `tracking: notes` | A short note on a diagnosis or a plan, in the work ledger |
| `tracking: courses` | No notes |
| `tracking: none` | A read-only connector with no work ledger: the skills say to call no objective tool |

Whatever `tracking` says, `learn-a-topic` saves progress only where the connector serves the
[study tools of Hive App](hive-learn.md#study-tools), and otherwise saves nothing.

A corpus that needs more than the shared text adds it in `skills.<name>.extra`, as Markdown files
beside the settings, and may give a skill its own `description`. Do not edit a written `SKILL.md`,
because the next run replaces it.

The skills in this repository's [`skills/`](../../skills/README.md) folder are written from
[`skills/example-settings.yaml`](../../skills/example-settings.yaml).
