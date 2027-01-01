#!/usr/bin/env python3
"""Exercise the released Hive distributions as an INSTALLED consumer sees them.

This script is the answer to "does the release actually work somewhere other than the
machine that built it". It deliberately imports nothing from this repository: every step
below runs against packages resolved out of site-packages, and step 0 refuses if any of
them resolved to a source checkout instead. Run it from a directory that is not this
repository, in an environment that holds no credential for it.

    . tools/released-packages.sh && RELEASED_PACKAGES="${RELEASED_PACKAGES[*]}" \\
        python3 tools/smoke-installed.py --expect-version 0.5.0 --corpus /path/to/okf/corpus

`RELEASED_PACKAGES` names the distributions to check and is not optional: the set is stated
once, in tools/released-packages.sh, and everything on the release path derives it from there
rather than keeping a copy, so this script refuses instead of checking a set of its own.

`--corpus` is a directory holding `concepts/` and optionally `clients/` - an OKF card
corpus, which a consumer supplies and this repository does not contain. The synthetic
fixture corpus under tests/serve/fixtures/corpus stands in for one.

Every step is a real operation with a real result: DDL parsed into cards, atomic markdown
validated, a card bundle resolved across cross-links, a folder of files entered in a ledger,
and the old names reached through their last releases. A step the supplied corpus cannot
exercise is skipped by name, and the verdict printed at the end is
derived from the steps that ran rather than written in advance, so it cannot claim more than
the run did. A released distribution that no step exercised makes that verdict INCOMPLETE and
the exit code non-zero, so the gate above this one cannot pass on it either.

Nothing calls a model or a network service.
"""
from __future__ import annotations

import argparse
import importlib
import importlib.metadata as md
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from released import distributions

failures: list[str] = []


@dataclass
class Step:
    """One step of the proof, and which distributions it puts to work.

    `dists` is what a step EXERCISES, so the verdict can be computed from it. Step 0 lists
    none: it establishes that the released set is installed, which is not the same claim as
    having run it. This binding is the one thing that does NOT follow from
    tools/released-packages.sh - a step has to be written - so a distribution added there
    and nowhere else ends up in `unexercised()` and fails the run.
    """

    title: str
    dists: tuple[str, ...] = field(default_factory=tuple)
    skipped: str = ""


steps: list[Step] = []


def step(title: str, *dists: str) -> None:
    steps.append(Step(title, dists))
    print(f"\n=== {title}", flush=True)


def check(ok: bool, detail: str) -> None:
    print(("  ok   " if ok else "  FAIL ") + detail, flush=True)
    if not ok:
        failures.append(detail)


def skip(reason: str) -> None:
    """A step the supplied corpus cannot exercise. Not a failure, and never silent."""
    steps[-1].skipped = reason
    print("  skip " + reason, flush=True)


def unexercised() -> list[str]:
    """Released distributions that no step which ran put to work.

    Non-empty means the proof did not cover what is about to be published, so it is a
    failure and not a remark: the caller exits non-zero on it.
    """
    exercised = {d for s in steps if not s.skipped for d in s.dists}
    return [d for d in distributions() if d not in exercised]


def verdict() -> str:
    """The one-line result, derived from what ran. No part of it is written in advance."""
    total = len(distributions())
    ran = [s for s in steps if not s.skipped]
    missed = unexercised()
    if failures:
        return f"SMOKE FAILED: {len(failures)} check(s) did not hold"
    if missed:
        was = "was" if len(missed) == 1 else "were"
        return (f"SMOKE INCOMPLETE: {len(ran)} of {len(steps)} steps ran, and "
                f"{', '.join(missed)} {was} never exercised")
    if len(ran) != len(steps):
        return (f"SMOKE PASSED, {len(steps) - len(ran)} step(s) skipped: all "
                f"{total} distributions exercised by the {len(ran)} that ran")
    return (f"SMOKE PASSED: {total} installed distributions, "
            f"{len(steps)} steps, every step a real run")


def run_cli(argv: list[str], **kw) -> subprocess.CompletedProcess:
    """Run an installed console script and echo it, so the transcript is the evidence.

    A bare name is resolved next to `sys.executable` first, so the run exercises the
    scripts THIS interpreter installed rather than whatever an inherited PATH happens to
    shadow them with. That distinction is the whole point of the exercise.
    """
    argv = list(argv)
    candidate = Path(sys.executable).parent / argv[0]
    if candidate.is_file():
        argv[0] = str(candidate)
    print("  $ " + " ".join(argv), flush=True)
    p = subprocess.run(argv, capture_output=True, text=True, check=False, **kw)
    for line in (p.stdout + p.stderr).splitlines():
        print("    | " + line, flush=True)
    return p


def step0_provenance(expect_version: str) -> None:
    step("0. the released distributions are installed, and not from a source tree")
    for dist, module in distributions().items():
        try:
            version = md.version(dist)
        except md.PackageNotFoundError:
            check(False, f"{dist} is not installed")
            continue
        try:
            mod = importlib.import_module(module)
        except ImportError as e:
            check(False, f"{dist} is installed but {module} does not import: {e}")
            continue
        path = Path(mod.__file__).resolve().parent
        check(version == expect_version, f"{dist} {version} (expected {expect_version})")
        # The whole point of the exercise: this must be an installed artefact. A module
        # resolved out of a checkout would make every step below prove nothing at all,
        # and an editable install is a checkout wearing site-packages as a disguise.
        check("site-packages" in path.parts, f"{module} imported from {path}")
        editable = False
        for f in md.distribution(dist).files or []:
            if f.name == "direct_url.json":
                info = json.loads(f.read_text())
                editable = bool(info.get("dir_info", {}).get("editable"))
                break
        check(not editable, f"{dist} is a built artefact, not an editable checkout")


def step1_dbparse(work: Path) -> None:
    step("1. hive dbparse: Oracle + DB2 DDL -> OKF dbobject cards (deterministic, no model)",
         "vf-hive")
    src = work / "ddl"
    (src / "Oracle/DBScripts/Product").mkdir(parents=True)
    (src / "DB2/DBScripts/Product").mkdir(parents=True)
    (src / "Oracle/DBScripts/Product/SALES.sql").write_text(
        'CREATE TABLE "SHIPMENT" ("ID" NUMBER(10,0), "STATUS" VARCHAR2(1), PRIMARY KEY ("ID"));\n'
        "comment on table SHIPMENT is 'one outbound shipment';\n"
        "comment on column SHIPMENT.STATUS is 'S once confirmed';\n"
    )
    (src / "DB2/DBScripts/Product/SALES.sql").write_text(
        'CREATE TABLE "SHIPMENT" ("ID" BIGINT, "STATUS" CHAR(1));\n'
    )
    out = work / "dbcards"
    p = run_cli(["hive", "dbparse", "--src", str(src), "--out", str(out)])
    check(p.returncode == 0, f"hive dbparse exited {p.returncode}")
    card = out / "tables/SHIPMENT.md"
    check(card.is_file(), f"emitted {card.name}")
    if card.is_file():
        text = card.read_text()
        check("one outbound shipment" in text, "the table comment reached the card")
        check((out / "manifest.jsonl").is_file(), "emitted manifest.jsonl")
        print("    --- card head ---", flush=True)
        for line in text.splitlines()[:12]:
            print("    | " + line, flush=True)


ATOMIC = """---
slug: {slug}
doc_type: {doc_type}
status: active
platform: demo
product: widget
version: "1.0"
related:{related}
---

# {title}

{body}
"""


def step2_prep(work: Path) -> None:
    step("2. hive-prep: validate an atomic-markdown corpus (slugs, enums, link targets)",
         "vf-hive-prep")
    atomic = work / "atomic"
    atomic.mkdir()
    (atomic / "picking-overview.md").write_text(ATOMIC.format(
        slug="picking-overview", doc_type="functional-flow", title="Picking overview",
        related="\n  - wave-release", body="How a wave becomes a pick."))
    (atomic / "wave-release.md").write_text(ATOMIC.format(
        slug="wave-release", doc_type="config-guide", title="Wave release",
        related=" []", body="Releasing a wave to the floor."))
    p = run_cli(["hiveprep", "validate-atomic", str(atomic),
                 "--relations-out", str(work / "relations.yaml")])
    check(p.returncode == 0, f"hiveprep validate-atomic exited {p.returncode}")
    check("0 errors" in p.stdout, "the corpus validated with no errors")
    check((work / "relations.yaml").is_file(), "derived relations.yaml")

    # Stamp requires an explicit --atomic destination: inheriting the card tools' ATOMIC_DIR
    # could modify a whole corpus instead of the work output intended for this plan.
    plan = work / "plan.yaml"
    plan.write_text("corpus_root: .\nmodules: []\n")
    env = {**os.environ, "ATOMIC_DIR": ""}
    p = run_cli(["hiveprep", "stamp", "--plan", str(plan)], env=env)
    check(p.returncode != 0, f"hiveprep stamp refused missing --atomic (exit {p.returncode})")
    check("--atomic" in (p.stdout + p.stderr), "the refusal names the required scope option")


def step3_cards(work: Path, expect_version: str) -> None:
    step("3. hive: the one command, the OKF card model and the corpus-root refusal", "vf-hive")
    p = run_cli(["hive", "--version"], cwd=str(work), timeout=30)
    check(p.returncode == 0 and p.stdout.strip() == f"hive {expect_version}",
          "hive reports the engine version")
    from hive.cli import GROUPS, JOBS
    commands = [[name] for name in JOBS] + [[group, name] for group, (_, names) in GROUPS.items()
                                            for name in names]
    for command in commands:
        p = subprocess.run([str(Path(sys.executable).parent / "hive"), *command, "--help"],
                           capture_output=True, text=True, check=False, cwd=str(work))
        check(p.returncode == 0, f"hive {' '.join(command)} --help exits 0 "
              f"({p.returncode}) {p.stderr[-300:]}")

    from hive.gen.card import build_okf_card
    meta = {"okf_version": "0.1", "id": "widget/calibration-routine",
            "title": "Calibration routine", "type": "concept",
            "description": "How a widget is calibrated."}
    card = build_okf_card(meta, "Calibrate before the first pick of a shift.\n")
    check(card.startswith("---"), "build_okf_card emitted frontmatter")
    print("    --- card ---", flush=True)
    for line in card.splitlines()[:10]:
        print("    | " + line, flush=True)
    # What the card tools write is what the server reads back.
    from hive.serve.resolver import parse_frontmatter
    check(parse_frontmatter(card) == meta,
          "the server parses the card back to the same frontmatter")

    # CARD_CORPUS_ROOT unset must refuse and name the setting. This was `parents[3]`
    # arithmetic until 2026-08-29, which pointed at the engine checkout after the corpus
    # became its own repository and proposed a taxonomy over a corpus it could not see.
    env = {k: v for k, v in os.environ.items() if k != "CARD_CORPUS_ROOT"}
    # The other required settings are supplied so the refusal under test is the corpus-root
    # one, not a settings-validation error that would pass this check for the wrong reason.
    env.update(CARD_CORPUS_ROOT="", BIFROST_BASE="http://unused.invalid/v1",
               BIFROST_API_KEY="unused")
    p = run_cli([sys.executable, "-m", "hive.gen.run"], env=env, cwd=str(work))
    check(p.returncode != 0, f"the pipeline refused an unset CARD_CORPUS_ROOT (exit {p.returncode})")
    check("CARD_CORPUS_ROOT" in (p.stdout + p.stderr), "the refusal names the setting")

    # One card tool doing real work: "the command exists" is a weaker claim than the corpus
    # workflows need from it.
    concepts = work / "concepts" / "widget"
    concepts.mkdir(parents=True)
    (concepts / "calibration-routine.md").write_text(card)
    p = run_cli(["hive", "index", "generate", str(work / "concepts")])
    check(p.returncode == 0, f"hive index generate exited {p.returncode}")
    check((work / "concepts" / "index.md").is_file(), "it wrote the root index.md")
    # Also shows that the SQLite of a clean install has FTS5.
    p = run_cli(["hive", "index", "build", "--concepts", str(work / "concepts"),
                 "--clients", "", "--records", "", "--out", str(work / "corpus.sqlite")])
    check(p.returncode == 0, f"hive index build exited {p.returncode}")
    check((work / "corpus.sqlite").is_file(), "it wrote the search index")


def step4_serve(corpus: Path) -> None:
    step("4. hive serve: no-RAG retrieval over a real corpus (index, then cross-link traversal)",
         "vf-hive")
    from hive.serve.resolver import load_index, resolve
    from hive.serve.tools import find_concepts
    concepts, clients = corpus / "concepts", corpus / "clients"
    index = load_index(concepts, clients if clients.is_dir() else None)
    check(len(index) > 0, f"loaded {len(index)} cards from {concepts}")
    for c in index[:6]:
        print(f"    | {c['id']}  {c.get('title', '')}", flush=True)

    hits = find_concepts(concepts, "calibration", clients_dir=clients if clients.is_dir() else None)
    check(len(hits) > 0, f"find_concepts('calibration') matched {len(hits)} cards")
    for h in hits[:3]:
        print(f"    | {h['id']}", flush=True)

    if hits:
        bundle = resolve(concepts, [hits[0]["id"]], depth=1, max_cards=8,
                         clients_dir=clients if clients.is_dir() else None)
        check(bool(bundle), "resolve() returned a bundle")
        print(f"    | bundle: {json.dumps(bundle, default=str)[:200]}...", flush=True)


def step5_app(work: Path, expect_version: str) -> None:
    step("5. hive app: installed command, sign-in page and readiness refusal", "vf-hive")
    from fastapi.testclient import TestClient

    from hive.app.config import Settings
    from hive.app.web import build_http_app

    p = run_cli(["hive", "app", "--version"], cwd=str(work), timeout=15)
    check(p.returncode == 0 and p.stdout.strip() == expect_version,
          "hive app reports the engine version")
    settings = Settings(_env_file=None, database_dsn=f"host={work / 'no-db'} dbname=fixture",
                        public_origin="https://hive.example.invalid",
                        oidc_issuer="https://identity.example.invalid", oidc_client_id="fixture",
                        oidc_client_secret="fixture", admin_group="sample-admins",
                        session_secret="sample-secret-not-used-outside-this-test")
    with TestClient(build_http_app(settings), base_url=settings.public_origin) as client:
        login = client.get("/knowledge")
        check(login.status_code == 200 and login.url.path == "/login"
              and "Continue with single sign-on" in login.text,
              "the installed shell redirects to its rendered sign-in page")
        check(client.get("/static/inter-latin.woff2").content.startswith(b"wOF2"),
              "the installed app serves its bundled font")
        readiness = client.get("/healthz")
        check(readiness.status_code == 503 and readiness.json() == {"ok": False},
              "readiness refuses a missing database without reaching any network service")


def step6_ingest(work: Path, expect_version: str) -> None:
    step("6. hive ingest: every file lands in the ledger, and the ladder runs without Jev",
         "vf-hive")
    p = run_cli(["hive", "ingest", "--version"], cwd=str(work), timeout=30)
    check(p.returncode == 0 and p.stdout.strip() == f"hive ingest {expect_version}",
          "hive ingest reports the engine version")
    folder = work / "ingest"
    (folder / ".hidden").mkdir(parents=True)
    (folder / "notes.md").write_text("# Calibration\n")
    (folder / "label.zpl").write_text("^XA^FDwidget^FS^XZ\n")
    (folder / ".hidden" / "unknown.qqq").write_bytes(bytes(range(256)))
    (folder / "api.json").write_text(json.dumps(
        {"openapi": "3.0.3", "paths": {"/widgets": {"get": {"responses": {}}}}}))
    jobs = str(work / "ingest-jobs")
    p = run_cli(["hive", "ingest", "--jobs-dir", jobs, "scan", str(folder)], cwd=str(work))
    check(p.returncode == 0, f"hive ingest scan exited {p.returncode}")
    if p.returncode != 0:
        return
    summary = json.loads(p.stdout)
    check(summary["states"] == {"claimed": 3, "ambiguous": 0, "unhandled": 1, "excluded": 0},
          f"4 of 4 files accounted for: {summary['states']}")
    p = run_cli(["hive", "ingest", "--jobs-dir", jobs, "coverage", summary["job"]], cwd=str(work))
    check(p.returncode == 0 and json.loads(p.stdout) == summary,
          "coverage reads the same job back")
    # The ingest extra brings no Docling, so with no server it must say what to give it.
    p = run_cli(["hive", "ingest", "--jobs-dir", jobs, "extract", summary["job"]], cwd=str(work))
    check(p.returncode == 1 and "--docling-url" in p.stderr
          and "vf-hive[local-docling]" in p.stderr,
          "extraction with no Docling is refused by name")
    p = run_cli(["hive", "ingest", "--jobs-dir", jobs, "apispec", summary["job"], "--out",
                 str(work / "ingest-api"), "--product", "widgets"], cwd=str(work))
    check(p.returncode == 0 and json.loads(p.stdout)["operations"] == 1,
          f"hive ingest hands the claimed API file to hive apispec (exit {p.returncode})")
    # A header row that code reads, and an unhandled file for the person: neither needs Jev.
    (folder / "fields.csv").write_text("Source Field,Target Field\nwidget,Widget\n")
    p = run_cli(["hive", "ingest", "--jobs-dir", jobs, "scan", str(folder)], cwd=str(work))
    if p.returncode != 0:
        check(False, f"hive ingest scan exited {p.returncode}")
        return
    job = json.loads(p.stdout)["job"]
    p = run_cli(["hive", "ingest", "--jobs-dir", jobs, "decide", job], cwd=str(work))
    check(p.returncode == 0, f"hive ingest decide exited {p.returncode}")
    if p.returncode != 0:
        return
    decided = json.loads(p.stdout)
    check(decided["decided_by"]["nobody"] == 0 and decided["run"]["jev_asked"] == 0,
          f"code decided every open file: {decided['decided_by']}")
    check(decided["ladder"]["person_queue"]["kinds"]["unhandled-file"] == 1,
          "the unknown file waits for a person as a draft note")
    # Spreadsheets are read natively, so this needs no Docling.
    p = run_cli(["hive", "ingest", "--jobs-dir", jobs, "extract-sheets", job], cwd=str(work))
    check(p.returncode == 0, f"hive ingest extract-sheets exited {p.returncode}: {p.stderr[-400:]}")
    if p.returncode != 0:
        return
    sheets = json.loads(p.stdout)
    check((sheets["record_kinds"], sheets["checked"]["pairs"])
          == ({"mapping": 1, "table": 0}, [1, 1]),
          f"the mapping file becomes a record with its pair in one row: {sheets['checked']}")


def step7_apispec(work: Path, expect_version: str) -> None:
    step("7. hive apispec: specifications become records that pass the round-trip check",
         "vf-hive")
    p = run_cli(["hive", "apispec", "--version"], cwd=str(work), timeout=30)
    check(p.returncode == 0 and p.stdout.strip() == f"hive apispec {expect_version}",
          "hive apispec reports the engine version")
    source = work / "specs"
    source.mkdir()
    (source / "widgets.yaml").write_text(
        "openapi: 3.0.3\npaths:\n  /widgets/{id}:\n    get:\n      responses:\n"
        "        '200':\n          description: ok\n          content:\n"
        "            application/json:\n              schema:\n"
        "                $ref: '#/components/schemas/Widget'\n"
        "components:\n  schemas:\n    Widget:\n      type: object\n")
    (source / "orders.xsd").write_text(
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        '<xs:element name="Order" type="xs:string"/></xs:schema>')
    out = str(work / "api")
    p = run_cli(["hive", "apispec", "build", "--src", str(source), "--out", out,
                 "--product", "widgets"], cwd=str(work))
    check(p.returncode == 0, f"hive apispec build exited {p.returncode}: {p.stderr[-400:]}")
    if p.returncode != 0:
        return
    built = json.loads(p.stdout)
    check((built["operations"], built["schemas"], built["round_trip"]) == (1, 2, "passed"),
          f"1 operation and 2 schemas, checked: {built}")
    p = run_cli(["hive", "apispec", "check", "--src", str(source), "--out", out], cwd=str(work))
    check(p.returncode == 0, f"hive apispec check reads the records back (exit {p.returncode})")


# A module of each old import name, and the one it must now be.
OLD_MODULES = {
    "hivegen": ("card", "hive.gen.card"),
    "hiveserve": ("resolver", "hive.serve.resolver"),
    "hiveapp": ("web", "hive.app.web"),
    "hiveingest": ("cli", "hive.ingest.cli"),
    "hivedbparse": ("run", "hive.dbparse.run"),
    "hiveapispec": ("cli", "hive.apispec.cli"),
}
RETIRED = ("hiveauthor", "hivezendesk")


def step8_old_names(work: Path) -> None:
    old = {dist: module for dist, module in distributions().items()
           if module in OLD_MODULES or module in RETIRED}
    step("8. the last releases of the old names: their imports and commands", *old)
    for dist, module in old.items():
        scripts = sorted(ep.name for ep in md.distribution(dist).entry_points
                         if ep.group == "console_scripts")
        check(bool(scripts), f"{dist} installed {len(scripts)} command(s)")
        if module in OLD_MODULES:
            name, now = OLD_MODULES[module]
            check(importlib.import_module(f"{module}.{name}") is importlib.import_module(now),
                  f"{module}.{name} is {now}")
        for script in scripts:
            p = subprocess.run([str(Path(sys.executable).parent / script), "--help"],
                               capture_output=True, text=True, check=False, cwd=str(work))
            if module in RETIRED:
                check(p.returncode != 0 and "is retired" in p.stderr,
                      f"{script} says it is retired: {p.stderr.strip()[:200]}")
            else:
                check(p.returncode == 0,
                      f"{script} --help exits 0 ({p.returncode}) {p.stderr[-300:]}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--expect-version", required=True)
    ap.add_argument("--corpus", required=True, type=Path,
                    help="OKF card corpus: a directory holding concepts/ and optionally clients/")
    ap.add_argument("--verdict-out", type=Path,
                    help="write the derived one-line verdict here, for a harness that reports "
                         "what this run proved rather than asserting it a second time")
    args = ap.parse_args()

    corpus = args.corpus.resolve()
    if not (corpus / "concepts").is_dir():
        print(f"error: {corpus}/concepts is not a directory", file=sys.stderr)
        return 2

    print(f"python {sys.version.split()[0]}  ({sys.executable})")
    step0_provenance(args.expect_version)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        step1_dbparse(work)
        step2_prep(work)
        step3_cards(work, args.expect_version)
        step4_serve(corpus)
        step5_app(work, args.expect_version)
        step6_ingest(work, args.expect_version)
        step7_apispec(work, args.expect_version)
        step8_old_names(work)

    print()
    for s in steps:
        if s.skipped:
            print(f"  SKIPPED  {s.title}")
            print(f"           {s.skipped}")
    line = verdict()
    if args.verdict_out:
        args.verdict_out.write_text(line + "\n")
    # An incomplete run fails as loudly as a wrong one. Everything above this reads the exit
    # code and not the verdict, and a proof that did not cover a distribution must not be
    # able to satisfy the gate that guards an irreversible upload.
    if failures or unexercised():
        print(line, file=sys.stderr)
        for f in failures:
            print("  - " + f, file=sys.stderr)
        return 1
    print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
