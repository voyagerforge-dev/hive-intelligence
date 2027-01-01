#!/usr/bin/env python3
"""Repository-surface checks for the Hive engine repository.

Stdlib only (runs under plain `python3` in CI, nothing to install). Owns the rules
that keep the surfaces a first-class repository has to stay honest, and is what the
`docs-check` job in `.github/workflows/ci.yml` runs. Keep the rules here, not in the
workflow YAML.

What it checks, and why each exists:

- **Relative markdown links resolve** (outside fenced code blocks, where a link is
  example text rather than navigation). Docs drift silently otherwise: a renamed or
  deleted page leaves a 404 that nothing but a human click discovers.
- **`vf-hive==<version>` pins in docs agree with the engine version.** The released
  distributions ship as one engine at one version, and a doc that tells a consumer to pin a
  past version is the drift that rots without a reader noticing. Prose mentioning a
  historical version is fine and is not checked; install pins are.
- **The released set is the whole engine and nothing else.** Re-stated from
  `tools/released-packages.sh` (the one place it is stated): every name there has a
  pyproject (`hive` at the root, the rest under `tooling/` or `oldnames/`), all carry the same
  version, and no other folder holds one. A distribution people install is advertised in the
  README and offered in both issue-form dropdowns; the last release of an old name is listed in
  `docs/deprecated.md`. One added to the release path without those surfaces would be built,
  shipped and un-discoverable.
- **Per-package pyproject metadata is complete.** Name, version, license expression,
  licence files, README, project URLs and a wheel target; a wheel that ships without
  `LICENSE`/`NOTICE` is an unlicensed artefact, and the build already refuses it - this
  catches the metadata being *silently missing* before a release run cares.
- **Mermaid blocks are structurally sound and follow the house style.** GitHub renders
  Mermaid natively, so a syntax error surfaces only when someone views the page; here we
  refuse empty blocks and unbalanced fences, which are the failures a rename or an edit
  actually produces. Every block must also start with the canonical style header
  (`tools/mermaid-header.yaml`, byte-equal, in its classic or hand-drawn variant), carry
  `accTitle` and `accDescr`, spell top-to-bottom as `TB`, use no arrow or circled-digit
  glyphs, put no `subgraph` in a hand-drawn block, and - for a flowchart - define exactly
  the canonical node-role classes and reference no other. The rules and why each exists
  are in `docs/reference/diagram-style.md`; `tools/restyle-diagrams.py` writes the header
  and class definitions, and `tools/render-diagrams.py` is the render pass that this
  static check cannot replace.
- **No example env file carries an absolute path under a home directory.** Those files are
  what a new operator copies, and a dead path there is invisible until it produces
  nothing; the packages' own rules say so, and this is the cheap tripwire.
- **Package READMEs are link-checked** (both relative paths and self-repository GitHub
  blob URLs), so broken `docs/` references on PyPI or GitHub fail CI.
- **Active docs stay isolated from deprecated tools.** Guides and concepts cannot link to
  removed legacy package docs, and deprecated tool headings belong only in
  `docs/deprecated.md` (and the `README.md` table).
- **Page-size budgets warn against sprawl.** Files under `docs/` warn above 350 lines and
  `README.md` warns above 160 lines. A warning never changes the exit status.

Exit status is non-zero with a one-line-per-problem report. Run from the repository root:

    python3 tools/check-docs.py
"""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Markdown files that are product documentation. Test fixtures are not: the synthetic
# corpus's index.md contains card-graph links that intentionally point at card ids, not
# files in this repository, and the OKF card model treats them as data.
SCANNED_MD = sorted(
    [p for p in (ROOT / "docs").rglob("*.md") if ".venv" not in p.parts]
    + [p for p in ROOT.glob("*.md") if p.name != "CLAUDE.md"]
    + [p for p in (ROOT / "skills").rglob("*.md")]
)

_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]*)\)")
_SELF_REPO_BLOB_PREFIX = "https://github.com/voyagerforge-dev/hive-intelligence/blob/main/"
_VERSION_PIN_RE = re.compile(r"vf-hive(?:-[a-z]+)?(?:\[[a-z,-]+\])?==(\d+\.\d+\.\d+)")
_RELEASED_RE = re.compile(r"^RELEASED_PACKAGES=\((.*)\)$", re.MULTILINE)
# Soft page-size budgets to catch PR-by-PR doc sprawl early.
DOCS_LINE_BUDGET = 350
README_LINE_BUDGET = 160
# Active-vs-deprecated isolation patterns.
_REMOVED_DEPRECATED_DOCS = ("hive-prep.md", "hive-author.md", "hive-zendesk.md", "issue-journal.md")
_DEPRECATED_TOOL_HEADING_RE = re.compile(r"\b(?:hive-?(?:prep|author|zendesk))\b", re.IGNORECASE)
# Standalone self-hosted container services under tooling/ that run from a Docker image
# rather than shipping as PyPI wheels. Each must live under tooling/, carry a Dockerfile
# and a test/lint-only pyproject.toml (no [project] table), and be listed in README.md.
STANDALONE_SERVICES = frozenset({"hive-reader"})
_CODE_FENCE_RE = re.compile(r"^```.*$", re.MULTILINE)
_ATX_HEADING_RE = re.compile(r"^(#+)\s+(.+?)\s*#*\s*$")

# The diagram house style (docs/reference/diagram-style.md). The header file beside this
# script is the ONE copy of the front-matter every block starts with; the hand-drawn variant
# is that file with the two `look` lines inserted directly under `config:`. It is a sibling
# of the script rather than a document under ROOT because it is the tool's own data, and
# tools/restyle-diagrams.py reads it through `mermaid_headers()` below so the two can never
# disagree about what canonical means.
MERMAID_HEADER_FILE = Path(__file__).resolve().parent / "mermaid-header.yaml"
_HAND_DRAWN_LINES = ("  look: handDrawn", "  handDrawnSeed: 7")
MERMAID_ROLES = ("gate", "model", "store", "boundary", "actor")
# One line per role, compared verbatim after stripping indentation. Unclassed nodes are
# deterministic code on purpose: a model or a gate has to be marked to appear as one.
MERMAID_CLASSDEFS = (
    "classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f",
    "classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f",
    "classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f",
    "classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f",
    "classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f",
)
_DIAGRAM_TYPE_RE = re.compile(r"^\s*(flowchart|graph)\b(?:\s+(\S+))?")
_TD_RE = re.compile(r"^\s*(flowchart|graph)\s+TD\b")
_ACC_TITLE_RE = re.compile(r"^\s*accTitle\s*:\s*\S")
_ACC_DESCR_RE = re.compile(r"^\s*accDescr\s*(?::\s*\S|\{)")
_SUBGRAPH_RE = re.compile(r"^\s*subgraph\b")
_CLASSDEF_RE = re.compile(r"^\s*classDef\s+(\S+)")
_CLASS_STMT_RE = re.compile(r"^\s*class\s+[^\s,]+(?:\s*,\s*[^\s,]+)*\s+(\w+)\s*$")
_CLASS_INLINE_RE = re.compile(r":::(\w+)")
# Arrows (U+2190-21FF, 27F0-27FF, 2900-297F, 2B00-2BFF), enclosed alphanumerics such as
# circled digits (U+2460-24FF), and the emoji planes. `·`, the middle dot, is the one
# separator the style allows and is deliberately outside every range here.
_GLYPH_RE = re.compile(
    "[\u2190-\u21ff\u2460-\u24ff\u2600-\u27bf\u27f0-\u27ff\u2900-\u297f\u2b00-\u2bff"
    "\U0001f000-\U0001faff]"
)


def _github_anchor(heading: str) -> str:
    """The anchor GitHub renders for a markdown heading (ATX only).

    Matches the slug GitHub's renderer produces: keep the word characters (which include the
    underscore), hyphens and spaces; drop everything else; spaces become hyphens, one for
    one, without collapsing the runs that `Foo - Bar` leaves behind (it anchors to
    `foo---bar`). This is why `CONCEPTS_DIR` has no default anchors to
    concepts_dir-has-no-default (underscore kept, backticks dropped), which is what a
    reader clicking the link actually lands on.
    """
    cleaned = re.sub(r"[^\w\- ]", "", heading.lower(), flags=re.ASCII).strip()
    return cleaned.replace(" ", "-")


def _heading_anchors(md: Path) -> set[str]:
    anchors = {""}
    for line in md.read_text().splitlines():
        m = _ATX_HEADING_RE.match(line)
        if m:
            anchor = _github_anchor(m.group(2))
            if anchor:
                anchors.add(anchor)
    return anchors


def _without_fenced_blocks(text: str) -> str:
    """Blank out fenced code blocks so links inside them are not treated as navigation.

    A card example or a shell transcript can legitimately show a markdown link that
    points at a card path or a host that has never existed here; those are data being
    described, not links being used. Only a link sitting in the prose is a link. The
    fenced lines are blanked rather than deleted so the caller's line numbers still
    point at the same lines of the original file.
    """
    lines = text.splitlines(keepends=True)
    inside = False
    out: list[str] = []
    for line in lines:
        if _CODE_FENCE_RE.match(line.rstrip("\n")):
            inside = not inside
            out.append("\n" if line.endswith("\n") else "")
        elif not inside:
            out.append(line)
        else:
            out.append("\n" if line.endswith("\n") else "")
    return "".join(out)


def _package_dir(pkg: str) -> Path:
    """The folder holding a released name's pyproject.toml, as `package_dir` in
    tools/released-packages.sh gives it."""
    if pkg == "hive":
        return ROOT
    old = ROOT / "oldnames" / pkg
    return old if old.is_dir() else ROOT / "tooling" / pkg


def _is_old_name(pkg: str) -> bool:
    return _package_dir(pkg).parent.name == "oldnames"


def _engine_version(packages: list[str]) -> str:
    versions = set()
    for pkg in packages:
        pyproject = tomllib.loads((_package_dir(pkg) / "pyproject.toml").read_text())
        versions.add(pyproject["project"]["version"])
    if len(versions) != 1:
        raise SystemExit(
            "error: released packages disagree on the version. "
            "They ship as one engine; run tools/set-release-version.sh."
        )
    return versions.pop()


def _released_packages() -> list[str]:
    text = (ROOT / "tools" / "released-packages.sh").read_text()
    m = _RELEASED_RE.search(text)
    if not m:
        raise SystemExit("error: could not read RELEASED_PACKAGES from tools/released-packages.sh")
    return m.group(1).split()


def _link_scanned_md() -> list[Path]:
    """Product docs plus the package READMEs under `tooling/` and `oldnames/`."""
    seen = set(SCANNED_MD)
    out = list(SCANNED_MD)
    for folder in ("tooling", "oldnames"):
        for readme in sorted((ROOT / folder).glob("*/README.md")):
            if readme not in seen:
                out.append(readme)
                seen.add(readme)
    return out


def check_links() -> list[str]:
    problems: list[str] = []
    for md in _link_scanned_md():
        text = md.read_text()
        for i, line in enumerate(_without_fenced_blocks(text).splitlines(), 1):
            for target in _LINK_RE.findall(line):
                target = target.strip()
                if not target:
                    continue
                if target.startswith(_SELF_REPO_BLOB_PREFIX):
                    rel_target = target.removeprefix(_SELF_REPO_BLOB_PREFIX)
                    path_part, sep, anchor = rel_target.partition("#")
                    resolved = (ROOT / path_part).resolve()
                elif target.startswith(("http://", "https://", "mailto:", "#", "{{")):
                    continue
                else:
                    path_part, sep, anchor = target.partition("#")
                    resolved = (md.parent / path_part).resolve()
                if not resolved.exists():
                    problems.append(
                        f"{md.relative_to(ROOT)}:{i}: broken link `{target}` -> {resolved}"
                    )
                    continue
                if sep and anchor and resolved.suffix == ".md" and anchor not in _heading_anchors(resolved):
                    # GitHub renders Mermaid/HTML files, but heading anchors only exist in
                    # markdown; a wrong anchor is a navigation dead end exactly like a wrong
                    # file, and it is the failure the file-existence check used to miss.
                    problems.append(
                        f"{md.relative_to(ROOT)}:{i}: broken anchor `{target}` "
                        f"(no heading `{anchor}` in {resolved.relative_to(ROOT)})"
                    )
    return problems


def check_version_pins(packages: list[str], version: str) -> list[str]:
    problems: list[str] = []
    for md in SCANNED_MD:
        for i, line in enumerate(md.read_text().splitlines(), 1):
            for pinned in _VERSION_PIN_RE.findall(line):
                if pinned != version:
                    problems.append(
                        f"{md.relative_to(ROOT)}:{i}: install pin names version {pinned}, "
                        f"engine is {version}. Docs must tell consumers to pin the current "
                        f"version; a historical version is prose, not a pin."
                    )
    return problems


def check_released_set(packages: list[str], version: str) -> list[str]:
    problems: list[str] = []
    readme = (ROOT / "README.md").read_text()
    bug_form = (ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml").read_text()
    feature_form = (ROOT / ".github" / "ISSUE_TEMPLATE" / "feature_request.yml").read_text()
    deprecated_page = ROOT / "docs" / "deprecated.md"
    deprecated = deprecated_page.read_text() if deprecated_page.is_file() else ""

    for pkg in packages:
        dist = f"vf-{pkg}"
        pyproject_path = _package_dir(pkg) / "pyproject.toml"
        if not pyproject_path.exists():
            problems.append(f"released package {pkg} has no pyproject.toml")
            continue
        pyproject = tomllib.loads(pyproject_path.read_text())
        if pyproject["project"]["version"] != version:
            problems.append(
                f"{pkg} is at {pyproject['project']['version']}, engine is {version}"
            )
        # Whole-name matches: `vf-hive` is a prefix of every other name.
        named = re.compile(re.escape(dist) + r"(?![-\w])")
        if _is_old_name(pkg):
            if not named.search(deprecated):
                problems.append(f"docs/deprecated.md does not name the old distribution {dist}")
            continue
        if not re.search("pip install [\"']?" + named.pattern, readme):
            problems.append(f"README does not advertise `pip install {dist}`")
        for form, name in ((bug_form, "bug_report.yml"), (feature_form, "feature_request.yml")):
            if not re.search(r"^\s*- " + named.pattern, form, re.MULTILINE):
                problems.append(f"{name} distribution dropdown is missing {dist}")

    if problems:
        return problems

    # The set the release path builds and the projects in the tree must match.
    # Standalone container services (STANDALONE_SERVICES) are accounted for separately.
    discovered = [d.parent.name for folder in ("tooling", "oldnames")
                  for d in (ROOT / folder).glob("*/pyproject.toml")]
    if (ROOT / "pyproject.toml").is_file():
        discovered.append("hive")
    standalone = sorted(STANDALONE_SERVICES & set(discovered))
    for svc in standalone:
        svc_dir = ROOT / "tooling" / svc
        if not (svc_dir / "Dockerfile").is_file():
            problems.append(f"standalone service {svc} has no tooling/{svc}/Dockerfile")
        pyproject = tomllib.loads((svc_dir / "pyproject.toml").read_text())
        if "project" in pyproject:
            problems.append(
                f"standalone service {svc} declares [project] in pyproject.toml; "
                "add it to tools/released-packages.sh instead of STANDALONE_SERVICES"
            )
        if f"tooling/{svc}" not in readme:
            problems.append(f"README does not list standalone service `tooling/{svc}`")

    pypi_discovered = sorted(name for name in discovered if name not in STANDALONE_SERVICES)
    if pypi_discovered != sorted(packages):
        problems.append(
            "the tree holds projects the release set does not (, and vice versa): "
            f"released={sorted(packages)} tree={pypi_discovered}"
        )
    return problems


def check_package_metadata(packages: list[str]) -> list[str]:
    problems: list[str] = []
    for pkg in packages:
        path = _package_dir(pkg) / "pyproject.toml"
        data = tomllib.loads(path.read_text())
        project = data.get("project", {})
        for key in ("name", "version", "license", "readme", "requires-python", "classifiers"):
            if key not in project:
                problems.append(f"{pkg}: pyproject.project is missing {key}")
        if "license-files" not in project:
            problems.append(f"{pkg}: pyproject.project is missing license-files")
        urls = project.get("urls", {})
        for key in ("Homepage", "Documentation", "Issues", "Release notes"):
            if key not in urls:
                problems.append(f"{pkg}: project.urls is missing {key}")
        wheel = data.get("tool", {}).get("hatch", {}).get("build", {}).get("targets", {}).get("wheel", {})
        if not wheel.get("packages"):
            problems.append(f"{pkg}: no [tool.hatch.build.targets.wheel] packages")
    return problems


def mermaid_headers() -> tuple[list[str], list[str]]:
    """The canonical (classic, hand-drawn) header lines, from tools/mermaid-header.yaml."""
    classic = MERMAID_HEADER_FILE.read_text().splitlines()
    if len(classic) < 3 or classic[0] != "---" or classic[-1] != "---" or "config:" not in classic:
        raise SystemExit(
            f"error: tools/{MERMAID_HEADER_FILE.name} is not a front-matter block "
            "(`---`, `config:`, keys, `---`)"
        )
    at = classic.index("config:") + 1
    hand_drawn = classic[:at] + list(_HAND_DRAWN_LINES) + classic[at:]
    return classic, hand_drawn


def mermaid_blocks(lines: list[str]) -> list[tuple[int, int]]:
    """(open, close) line indexes of every ```mermaid block, so the body is lines[open+1:close].

    Scans EVERY ```mermaid ... ``` pair, not just the first: a second broken diagram after a
    good one breaks the page exactly like a first one. The matching close is the NEXT fence
    line (whatever its info string, per the same fence rule `_without_fenced_blocks` uses),
    so prose after the close never counts as diagram body. A block whose close is missing
    is skipped here; the caller has already reported the file's fences as unbalanced.
    """
    out: list[tuple[int, int]] = []
    for i, line in enumerate(lines):
        if line.strip() != "```mermaid":
            continue
        close = next(
            (j for j in range(i + 1, len(lines)) if _CODE_FENCE_RE.match(lines[j])),
            None,
        )
        if close is not None:
            out.append((i, close))
    return out


def _check_mermaid_block(where: str, body: list[str]) -> list[str]:
    """The house-style rules for one block body (the lines between the fences)."""
    classic, hand_drawn = mermaid_headers()
    if body[: len(hand_drawn)] == hand_drawn:
        rest, look = body[len(hand_drawn):], "handDrawn"
    elif body[: len(classic)] == classic:
        rest, look = body[len(classic):], "classic"
    else:
        # Nothing below is worth reporting until the header is right: restyle-diagrams.py
        # writes it, and it also writes the class definitions the flowchart rules want.
        return [
            (
                f"{where}: mermaid block does not start with the canonical header "
                f"(tools/{MERMAID_HEADER_FILE.name}); run tools/restyle-diagrams.py"
            )
        ]
    problems: list[str] = []
    first = next((l for l in rest if l.strip()), "")
    kind = _DIAGRAM_TYPE_RE.match(first)
    if not any(_ACC_TITLE_RE.match(l) for l in rest):
        problems.append(f"{where}: mermaid block has no accTitle (the one question it answers)")
    if not any(_ACC_DESCR_RE.match(l) for l in rest):
        problems.append(f"{where}: mermaid block has no accDescr (what a reader without the picture needs)")
    if _TD_RE.match(first):
        problems.append(f"{where}: flowchart direction is TD; the style spells it TB (they are synonyms)")
    for n, line in enumerate(rest, 1):
        m = _GLYPH_RE.search(line)
        if m:
            problems.append(
                f"{where}: glyph U+{ord(m.group()):04X} on diagram line {n}; labels are words, "
                f"and the middle dot is the only separator"
            )
            break
    if look == "handDrawn" and any(_SUBGRAPH_RE.match(l) for l in rest):
        problems.append(
            f"{where}: subgraph inside a hand-drawn block; territories are drawn in the classic "
            f"look (a hand-drawn cluster stripes every node inside it on a dark page)"
        )
    if kind:
        defined = {l.strip() for l in rest if _CLASSDEF_RE.match(l)}
        canonical = set(MERMAID_CLASSDEFS)
        if defined != canonical:
            problems.append(
                f"{where}: flowchart classDef lines are not the canonical five "
                f"(missing {len(canonical - defined)}, foreign {len(defined - canonical)}); "
                f"run tools/restyle-diagrams.py"
            )
        used: set[str] = set()
        for line in rest:
            m = _CLASS_STMT_RE.match(line)
            if m:
                used.add(m.group(1))
            used.update(_CLASS_INLINE_RE.findall(line))
        for name in sorted(used - set(MERMAID_ROLES)):
            problems.append(
                f"{where}: `{name}` is not a node role; the six are unclassed code, "
                f"{', '.join(MERMAID_ROLES)}"
            )
    return problems


def check_mermaid() -> list[str]:
    problems: list[str] = []
    for md in SCANNED_MD:
        text = md.read_text()
        if text.count("```") % 2 != 0:
            problems.append(f"{md.relative_to(ROOT)}: unbalanced code fences")
            continue
        lines = text.splitlines()
        for i, close in mermaid_blocks(lines):
            where = f"{md.relative_to(ROOT)}:{i + 1}"
            body = lines[i + 1 : close]
            # Emptiness is bounded by the closing fence: a closed empty block followed by
            # prose is still an empty block, and there is nothing else to say about it.
            if not any(l.strip() for l in body):
                problems.append(f"{where}: empty mermaid block")
                continue
            problems.extend(_check_mermaid_block(where, body))
    return problems


def check_env_examples() -> list[str]:
    problems: list[str] = []
    examples = sorted((ROOT / "examples").glob("*.env.example"))
    examples += sorted((ROOT / "tooling").glob("*/.env.example"))
    examples.append(ROOT / "corpus-profile.example.yaml")
    for example in examples:
        for i, line in enumerate(example.read_text().splitlines(), 1):
            if "/home/" in line or "/Users/" in line:
                problems.append(
                    f"{example.relative_to(ROOT)}:{i}: absolute path under a home directory "
                    f"would not exist for a new operator"
                )
    return problems


def check_deprecated_isolation() -> list[str]:
    """Keep active guides/concepts isolated from removed deprecated package docs and headings."""
    problems: list[str] = []
    docs_dir = ROOT / "docs"
    if not docs_dir.is_dir():
        return problems

    for folder in ("guides", "concepts"):
        sub = docs_dir / folder
        if not sub.is_dir():
            continue
        for md in sorted(sub.glob("*.md")):
            text = _without_fenced_blocks(md.read_text())
            for i, line in enumerate(text.splitlines(), 1):
                for target in _LINK_RE.findall(line):
                    path_part = target.strip().partition("#")[0]
                    if path_part.endswith(_REMOVED_DEPRECATED_DOCS):
                        problems.append(
                            f"{md.relative_to(ROOT)}:{i}: active doc links to removed deprecated "
                            f"page `{target}`; point to `docs/deprecated.md` instead"
                        )

    deprecated_page = (docs_dir / "deprecated.md").resolve()
    for md in sorted(docs_dir.rglob("*.md")):
        if ".venv" in md.parts or md.resolve() == deprecated_page:
            continue
        text = _without_fenced_blocks(md.read_text())
        for i, line in enumerate(text.splitlines(), 1):
            m = _ATX_HEADING_RE.match(line)
            if m and _DEPRECATED_TOOL_HEADING_RE.search(m.group(2)):
                problems.append(
                    f"{md.relative_to(ROOT)}:{i}: deprecated tool heading `{m.group(2)}` belongs "
                    f"in `docs/deprecated.md`, not in active docs"
                )
    return problems


def check_doc_budgets() -> list[str]:
    """Soft line-count budgets for `README.md` (160) and `docs/**/*.md` (350)."""
    warnings: list[str] = []
    targets: list[tuple[Path, int]] = []
    readme = ROOT / "README.md"
    if readme.is_file():
        targets.append((readme, README_LINE_BUDGET))
    docs_dir = ROOT / "docs"
    if docs_dir.is_dir():
        for md in sorted(docs_dir.rglob("*.md")):
            if ".venv" in md.parts:
                continue
            targets.append((md, DOCS_LINE_BUDGET))
    for md, limit in targets:
        count = len(md.read_text().splitlines())
        if count > limit:
            warnings.append(
                f"{md.relative_to(ROOT)}: {count} lines exceeds budget of {limit} lines"
            )
    return warnings


def main() -> int:
    packages = _released_packages()
    version = _engine_version(packages)
    checks = {
        "links": check_links(),
        "version pins": check_version_pins(packages, version),
        "released set": check_released_set(packages, version),
        "package metadata": check_package_metadata(packages),
        "mermaid": check_mermaid(),
        "env examples": check_env_examples(),
        "deprecated isolation": check_deprecated_isolation(),
    }
    failures = 0
    for name, problems in checks.items():
        if problems:
            failures += len(problems)
            print(f"{name}:")
            for p in problems:
                print(f"  - {p}")
    budget_warnings = check_doc_budgets()
    if budget_warnings:
        print("doc budget warnings (non-fatal):")
        for w in budget_warnings:
            print(f"  - {w}")
    if failures:
        print(f"\n{'-' * 60}\n{failures} repository-surface problem(s) - fix before this is green.")
        return 1
    print(
        "repository surfaces ok: links, version pins, released set, metadata, "
        "mermaid structure and house style, env examples, deprecated isolation"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())