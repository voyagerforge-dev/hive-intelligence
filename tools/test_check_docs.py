"""Regression tests for the repository-surface checker (tools/check-docs.py).

Run locally (not part of a tooling package suite):

    python -m pytest tools/test_check_docs.py -v

Each test mirrors one row of the independent review's mutation battery for the makeover
commit: the failure modes that were probed by hand must stay locked here, so a future
edit that reintroduces any of them is caught by a test instead of by a human noticing.
`tools/check-docs.py` is hyphenated, so it cannot be imported by name; this file loads it
with importlib, matching how CI invokes it (plain `python3`). Every test runs against a
scratch root under `tmp_path`, never the real tree.
"""
from __future__ import annotations

import importlib.util
import time
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
CHECKER = TOOLS_DIR / "check-docs.py"


def _load_checker():
    spec = importlib.util.spec_from_file_location("check_docs", CHECKER)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def checker(tmp_path):
    """A fresh module per test, pointed at a scratch root so problem messages resolve."""
    module = _load_checker()
    module.ROOT = tmp_path
    return module


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def _pyproject(dist: str, version: str = "0.7.0", license_files: bool = True) -> str:
    license_files_line = 'license-files = ["LICENSE", "NOTICE"]\n' if license_files else ""
    return (
        f'[project]\n'
        f'name = "{dist}"\n'
        f'version = "{version}"\n'
        f'description = "test fixture"\n'
        f'license = "Apache-2.0"\n'
        f"{license_files_line}"
        'readme = "README.md"\n'
        'requires-python = ">=3.12"\n'
        'classifiers = ["Programming Language :: Python :: 3"]\n'
        'urls = { Homepage = "https://example.invalid", Documentation = "https://example.invalid/docs", '
        'Issues = "https://example.invalid/issues", "Release notes" = "https://example.invalid/releases" }\n'
        "\n"
        "[tool.hatch.build.targets.wheel]\n"
        'packages = ["hiveprep"]\n'
    )


# --- Mermaid blocks ---------------------------------------------------------


def test_mermaid_empty_first_block_flagged(checker, tmp_path):
    """A deleted diagram body left as the only block in a file is caught."""
    _write(tmp_path, {"probe.md": "```mermaid\n```\n"})
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    problems = checker.check_mermaid()
    assert any("empty mermaid block" in p for p in problems)


def test_mermaid_empty_second_block_after_good_flagged(checker, tmp_path):
    """The false negative the review found: an empty diagram after a good one in the
    same file must fail, not be hidden by the first block passing."""
    _write(
        tmp_path,
        {"probe.md": "```mermaid\ngraph TD\n  A --> B\n```\n\n```mermaid\n```\n"},
    )
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    problems = checker.check_mermaid()
    assert any("empty mermaid block" in p for p in problems)


def test_mermaid_empty_then_prose_flagged(checker, tmp_path):
    """A closed empty block followed immediately by prose is still an empty block:
    emptiness is bounded by the closing fence, not by what comes after it."""
    _write(
        tmp_path,
        {"probe.md": "```mermaid\ngraph TD\n  A --> B\n```\n\n```mermaid\n```\nProse right after.\n"},
    )
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    problems = checker.check_mermaid()
    assert any("empty mermaid block" in p for p in problems)


def test_mermaid_zero_blank_body_then_prose_flagged(checker, tmp_path):
    """The no-blank-body variant: opener and closer on adjacent lines, prose after."""
    _write(tmp_path, {"probe.md": "```mermaid\n```\nprose\n"})
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    problems = checker.check_mermaid()
    assert any("empty mermaid block" in p for p in problems)


def test_mermaid_unbalanced_fence_flagged(checker, tmp_path):
    """Unbalanced fences keep the file-level check that predates the empty-block rule."""
    _write(tmp_path, {"probe.md": "```mermaid\ngraph TD\n"})
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    problems = checker.check_mermaid()
    assert any("unbalanced code fences" in p for p in problems)


def test_mermaid_good_block_is_clean(checker, tmp_path):
    """Baseline after every mutation: a real diagram in the house style, with prose either
    side of it, raises nothing."""
    block = _mermaid_block(checker, _FLOW)
    _write(tmp_path, {"probe.md": "# Title\n\n" + block + "\ntrailing prose\n"})
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    assert checker.check_mermaid() == []


# --- Mermaid house style (docs/reference/diagram-style.md) ----------------------------


def _mermaid_block(checker, body: str, *, look: str = "classic", classdefs: bool = True) -> str:
    """A fenced block carrying the canonical header, the canonical class definitions and
    `body`, so each test below can break exactly one rule and nothing else."""
    classic, hand = checker.mermaid_headers()
    header = "\n".join(hand if look == "handDrawn" else classic)
    defs = ("\n" + "\n".join("    " + d for d in checker.MERMAID_CLASSDEFS)) if classdefs else ""
    return f"```mermaid\n{header}\n{body}{defs}\n```\n"


_FLOW = (
    "flowchart TB\n"
    "    accTitle: A probe\n"
    "    accDescr: One probe node.\n"
    "    a[\"A\"] --> b{{\"B\"}}\n"
    "    class b gate"
)


def test_mermaid_classic_house_style_block_is_clean(checker, tmp_path):
    _write(tmp_path, {"probe.md": _mermaid_block(checker, _FLOW)})
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    assert checker.check_mermaid() == []


def test_mermaid_hand_drawn_house_style_block_is_clean(checker, tmp_path):
    _write(tmp_path, {"probe.md": _mermaid_block(checker, _FLOW, look="handDrawn")})
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    assert checker.check_mermaid() == []


def test_mermaid_sequence_block_needs_no_classdefs(checker, tmp_path):
    """Only flowcharts carry node roles; a sequence diagram is header plus accessibility."""
    body = "sequenceDiagram\n    accTitle: A call\n    accDescr: One call.\n    A->>B: hi"
    _write(tmp_path, {"probe.md": _mermaid_block(checker, body, classdefs=False)})
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    assert checker.check_mermaid() == []


def test_mermaid_missing_header_flagged(checker, tmp_path):
    """A block without the front-matter header renders in Mermaid's default palette, which
    is exactly the drift the house style exists to end."""
    _write(tmp_path, {"probe.md": "```mermaid\n" + _FLOW + "\n```\n"})
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    problems = checker.check_mermaid()
    assert any("canonical header" in p for p in problems)


def test_mermaid_altered_header_flagged(checker, tmp_path):
    """One colour changed by hand is the same failure as no header: byte-equality is the rule,
    and tools/restyle-diagrams.py is how a header is written."""
    block = _mermaid_block(checker, _FLOW).replace("#f3ead6", "#ffffff")
    _write(tmp_path, {"probe.md": block})
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    problems = checker.check_mermaid()
    assert any("canonical header" in p for p in problems)


def test_mermaid_missing_acc_title_flagged(checker, tmp_path):
    block = _mermaid_block(checker, _FLOW.replace("    accTitle: A probe\n", ""))
    _write(tmp_path, {"probe.md": block})
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    problems = checker.check_mermaid()
    assert any("accTitle" in p for p in problems)


def test_mermaid_missing_acc_descr_flagged(checker, tmp_path):
    block = _mermaid_block(checker, _FLOW.replace("    accDescr: One probe node.\n", ""))
    _write(tmp_path, {"probe.md": block})
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    problems = checker.check_mermaid()
    assert any("accDescr" in p for p in problems)


def test_mermaid_td_direction_flagged(checker, tmp_path):
    """`TD` and `TB` are synonyms; the style uses one spelling so a grep finds every
    top-to-bottom diagram."""
    block = _mermaid_block(checker, _FLOW.replace("flowchart TB", "flowchart TD"))
    _write(tmp_path, {"probe.md": block})
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    problems = checker.check_mermaid()
    assert any("TD" in p and "TB" in p for p in problems)


def test_mermaid_glyph_in_label_flagged(checker, tmp_path):
    """Circled digits and arrow glyphs carry information a screen reader and a search do
    not see; the rule is words, with the middle dot as the only separator."""
    for glyph in ("\u2460", "\u2192", "\u21c4"):
        block = _mermaid_block(checker, _FLOW.replace('a["A"]', f'a["A {glyph} B"]'))
        _write(tmp_path, {"probe.md": block})
        checker.SCANNED_MD = [tmp_path / "probe.md"]
        problems = checker.check_mermaid()
        assert any("glyph" in p for p in problems), glyph


def test_mermaid_hand_drawn_subgraph_flagged(checker, tmp_path):
    """On a dark page a hand-drawn cluster's hachure fill stripes every node inside it, so a
    territory is drawn in the classic look or not at all."""
    body = _FLOW.replace('    a["A"] --> b', '    subgraph s["S"]\n        a["A"]\n    end\n    a --> b')
    block = _mermaid_block(checker, body, look="handDrawn")
    _write(tmp_path, {"probe.md": block})
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    problems = checker.check_mermaid()
    assert any("subgraph" in p and "hand-drawn" in p for p in problems)


def test_mermaid_non_canonical_classdef_flagged(checker, tmp_path):
    """A role's colour is defined once; a block that redefines it has left the palette."""
    block = _mermaid_block(checker, _FLOW).replace("classDef gate fill:#fbeecf", "classDef gate fill:#ff0000")
    _write(tmp_path, {"probe.md": block})
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    problems = checker.check_mermaid()
    assert any("classDef" in p for p in problems)


def test_mermaid_missing_classdefs_flagged(checker, tmp_path):
    """`class b gate` with no `classDef gate` renders b as plain code: the role is lost
    silently, which is the one failure Mermaid itself never reports."""
    _write(tmp_path, {"probe.md": _mermaid_block(checker, _FLOW, classdefs=False)})
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    problems = checker.check_mermaid()
    assert any("classDef" in p for p in problems)


def test_mermaid_unknown_role_flagged(checker, tmp_path):
    """Six roles exist. A seventh invented in one diagram is not a house style."""
    block = _mermaid_block(checker, _FLOW.replace("class b gate", "class b vip"))
    _write(tmp_path, {"probe.md": block})
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    problems = checker.check_mermaid()
    assert any("vip" in p and "role" in p for p in problems)


def test_class_stmt_regex_terminates_on_pathological_input(checker):
    """CodeQL flagged the `class`-statement pattern for exponential backtracking: `\\S+`
    also matched the comma, so `class !,!,!,...` with no trailing role forced the engine to
    re-partition the node list every way. The role check runs this pattern over every diagram
    line, so a crafted (or fat-fingered) block would hang the docs job. The node-token class is
    now disjoint from the comma, keeping the match linear - the vulnerable pattern never returns
    here, the fixed one does so instantly and still sees a role-less statement as no match."""
    evil = "class " + "!," * 60
    start = time.perf_counter()
    assert checker._CLASS_STMT_RE.match(evil) is None
    assert time.perf_counter() - start < 1.0


# --- Relative links ---------------------------------------------------------


def test_links_broken_relative_link_flagged(checker, tmp_path):
    _write(tmp_path, {"guide.md": "See [target](missing.md).\n"})
    checker.SCANNED_MD = [tmp_path / "guide.md"]
    problems = checker.check_links()
    assert any("broken link" in p for p in problems)


def test_links_inside_fence_ignored(checker, tmp_path):
    """A link inside a fenced block is example text, not navigation."""
    _write(
        tmp_path,
        {"guide.md": "Prosse.\n\n```\nSee [target](missing.md).\n```\n"},
    )
    checker.SCANNED_MD = [tmp_path / "guide.md"]
    assert checker.check_links() == []


def test_links_broken_heading_anchor_flagged(checker, tmp_path):
    _write(
        tmp_path,
        {"guide.md": "See [section](other.md#nope).\n", "other.md": "# Real section\n"},
    )
    checker.SCANNED_MD = [tmp_path / "guide.md"]
    problems = checker.check_links()
    assert any("broken anchor" in p for p in problems)


def test_links_underscore_heading_anchor_ok(checker, tmp_path):
    """GitHub keeps underscores in anchors (`CONCEPTS_DIR` -> `#concepts_dir`), so a
    link written against that real anchor must not be flagged."""
    _write(
        tmp_path,
        {"guide.md": "See [env](reference.md#concepts_dir).\n", "reference.md": "# CONCEPTS_DIR\n"},
    )
    checker.SCANNED_MD = [tmp_path / "guide.md"]
    assert checker.check_links() == []


def test_links_hyphenated_heading_anchor_ok(checker, tmp_path):
    """GitHub does not collapse runs of hyphens in anchors (`Foo - Bar` ->
    `#foo---bar`), so a link written against that real anchor must not be flagged."""
    _write(
        tmp_path,
        {"guide.md": "See [h](other.md#foo---bar).\n", "other.md": "# Foo - Bar\n"},
    )
    checker.SCANNED_MD = [tmp_path / "guide.md"]
    assert checker.check_links() == []


def test_links_collapsed_hyphen_anchor_flagged(checker, tmp_path):
    """The collapsed form is what GitHub does NOT generate for a hyphenated heading,
    so `#foo-bar` for `# Foo - Bar` is a broken anchor, not a match."""
    _write(
        tmp_path,
        {"guide.md": "See [h](other.md#foo-bar).\n", "other.md": "# Foo - Bar\n"},
    )
    checker.SCANNED_MD = [tmp_path / "guide.md"]
    problems = checker.check_links()
    assert any("broken anchor" in p for p in problems)


def test_links_reported_line_number_survives_fence(checker, tmp_path):
    """Broken links after a fenced block are reported at their real file line: fenced
    lines are blanked, not deleted, so the line number points at the actual prose."""
    _write(
        tmp_path,
        {
            "guide.md": (
                "Intro prose.\n"
                "\n"
                "```\n"
                "fenced example\n"
                "```\n"
                "\n"
                "See [x](missing.md).\n"
            )
        },
    )
    checker.SCANNED_MD = [tmp_path / "guide.md"]
    problems = checker.check_links()
    assert any(p.startswith("guide.md:7: broken link") for p in problems)


# --- Version pins -----------------------------------------------------------


def test_version_pins_stale_pin_flagged(checker, tmp_path):
    _write(tmp_path, {"probe.md": "Pin to `vf-hive-serve==0.6.0`.\n"})
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    problems = checker.check_version_pins([], "0.7.0")
    assert any("0.6.0" in p and "pin" in p for p in problems)


def test_version_pins_stale_pin_with_extras_flagged(checker, tmp_path):
    """One distribution with extras is pinned as `vf-hive[...]==`, which must not slip past."""
    _write(tmp_path, {"probe.md": 'pip install "vf-hive[serve,app]==0.6.0"\n'})
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    problems = checker.check_version_pins([], "0.7.0")
    assert any("0.6.0" in p and "pin" in p for p in problems)


def test_version_pins_historical_prose_ok(checker, tmp_path):
    """Historical prose mentioning a past version is not an install pin."""
    _write(tmp_path, {"probe.md": "At 0.6.0 this package had another name.\n"})
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    assert checker.check_version_pins([], "0.7.0") == []


# --- Released set -----------------------------------------------------------
# The intent of each: the release is one distribution `vf-hive` beside `vf-hive-prep`, plus the
# last release of each old name under `oldnames/`, and the docs and issue forms say so.

RELEASED = ["hive", "hive-prep", "hive-serve"]


def _forms(*dists: str) -> dict[str, str]:
    options = "".join(f"        - {dist}\n" for dist in dists)
    return {
        ".github/ISSUE_TEMPLATE/bug_report.yml": options,
        ".github/ISSUE_TEMPLATE/feature_request.yml": options,
    }


def _tree(**changes: str) -> dict[str, str]:
    """A release tree of RELEASED that the check passes, with `changes` by short name."""
    files = {
        "README.md": 'pip install "vf-hive[serve]"\npip install vf-hive-prep\n',
        "docs/deprecated.md": "| `vf-hive-serve` | `vf-hive[serve]` |\n",
        "pyproject.toml": _pyproject("vf-hive"),
        "tooling/hive-prep/pyproject.toml": _pyproject("vf-hive-prep"),
        "oldnames/hive-serve/pyproject.toml": _pyproject("vf-hive-serve"),
        **_forms("vf-hive", "vf-hive-prep"),
    }
    names = {"readme": "README.md", "deprecated": "docs/deprecated.md"}
    files.update({names[key]: text for key, text in changes.items()})
    return files


def test_released_set_complete_is_clean(checker, tmp_path):
    _write(tmp_path, _tree())
    assert checker.check_released_set(RELEASED, "0.7.0") == []


def test_released_set_readme_must_advertise_the_engine_by_its_whole_name(checker, tmp_path):
    """`pip install vf-hive-prep` is not advertising `vf-hive`."""
    _write(tmp_path, _tree(readme="pip install vf-hive-prep\n"))
    problems = checker.check_released_set(RELEASED, "0.7.0")
    assert problems == ["README does not advertise `pip install vf-hive`"]


def test_released_set_issue_form_must_offer_the_engine_by_its_whole_name(checker, tmp_path):
    _write(tmp_path, {**_tree(), **_forms("vf-hive-prep")})
    problems = checker.check_released_set(RELEASED, "0.7.0")
    assert "bug_report.yml distribution dropdown is missing vf-hive" in problems
    assert "feature_request.yml distribution dropdown is missing vf-hive" in problems


def test_released_set_old_name_must_be_on_the_deprecated_page(checker, tmp_path):
    _write(tmp_path, _tree(deprecated="# Deprecated packages\n"))
    problems = checker.check_released_set(RELEASED, "0.7.0")
    assert problems == ["docs/deprecated.md does not name the old distribution vf-hive-serve"]


def test_released_set_flags_an_old_name_left_out_of_the_release(checker, tmp_path):
    """A folder under oldnames/ that no release publishes would strand the people on that name."""
    _write(tmp_path, {**_tree(), "oldnames/hive-app/pyproject.toml": _pyproject("vf-hive-app")})
    problems = checker.check_released_set(RELEASED, "0.7.0")
    assert any("the release set does not" in p and "hive-app" in p for p in problems)


def test_released_set_allows_documented_standalone_container_service(checker, tmp_path):
    _write(tmp_path, {
        **_tree(readme='pip install "vf-hive[serve]"\npip install vf-hive-prep\n'
                       "tooling/hive-reader\n"),
        "tooling/hive-reader/pyproject.toml": "[tool.pytest.ini_options]\ntestpaths = ['tests']\n",
        "tooling/hive-reader/Dockerfile": "FROM scratch\n",
    })
    assert checker.check_released_set(RELEASED, "0.7.0") == []


def test_released_set_flags_standalone_service_missing_from_readme(checker, tmp_path):
    _write(tmp_path, {
        **_tree(),
        "tooling/hive-reader/pyproject.toml": "[tool.pytest.ini_options]\ntestpaths = ['tests']\n",
        "tooling/hive-reader/Dockerfile": "FROM scratch\n",
    })
    problems = checker.check_released_set(RELEASED, "0.7.0")
    assert problems == ["README does not list standalone service `tooling/hive-reader`"]


# --- Package metadata -------------------------------------------------------


def test_package_metadata_missing_license_files_flagged(checker, tmp_path):
    """Stripping license-files from a pyproject silently ships an unlicensed wheel."""
    _write(
        tmp_path,
        {"tooling/hive-prep/pyproject.toml": _pyproject("vf-hive-prep", license_files=False)},
    )
    problems = checker.check_package_metadata(["hive-prep"])
    assert any("license-files" in p for p in problems)


def test_package_metadata_complete_is_clean(checker, tmp_path):
    _write(
        tmp_path,
        {"tooling/hive-prep/pyproject.toml": _pyproject("vf-hive-prep")},
    )
    assert checker.check_package_metadata(["hive-prep"]) == []


def test_package_metadata_reads_the_engine_at_the_root(checker, tmp_path):
    _write(tmp_path, {"pyproject.toml": _pyproject("vf-hive", license_files=False)})
    problems = checker.check_package_metadata(["hive"])
    assert any("license-files" in p for p in problems)


# --- Env examples -----------------------------------------------------------


def test_env_examples_home_absolute_path_flagged(checker, tmp_path):
    """`corpus-profile.example.yaml` is read unconditionally, so it must exist for the
    checker to even run - that is part of what is regression-locked here."""
    _write(
        tmp_path,
        {
            "corpus-profile.example.yaml": "profile: fixture\n",
            "tooling/hive-prep/.env.example": "# Copy me\nCARD_CORPUS_ROOT=/home/alice/corpus\n",
        },
    )
    problems = checker.check_env_examples()
    assert any("absolute path under a home directory" in p for p in problems)


def test_env_examples_dotenv_is_clean(checker, tmp_path):
    _write(
        tmp_path,
        {
            "corpus-profile.example.yaml": "profile: fixture\n",
            "tooling/hive-prep/.env.example": "CARD_CORPUS_ROOT=./corpus\n",
        },
    )
    assert checker.check_env_examples() == []


def test_env_examples_under_examples_are_checked(checker, tmp_path):
    """The env examples an operator copies live in examples/."""
    _write(
        tmp_path,
        {
            "corpus-profile.example.yaml": "profile: fixture\n",
            "examples/serve.env.example": "CONCEPTS_DIR=/home/alice/corpus/concepts\n",
        },
    )
    problems = checker.check_env_examples()
    assert any("absolute path under a home directory" in p for p in problems)


# --- Package README link scanning -------------------------------------------


def test_links_package_readme_broken_relative_flagged(checker, tmp_path):
    _write(
        tmp_path,
        {"tooling/hive-reader/README.md": "See [ingest](../../docs/reference/missing.md).\n"},
    )
    checker.SCANNED_MD = []
    problems = checker.check_links()
    assert any("tooling/hive-reader/README.md:1: broken link" in p for p in problems)


def test_links_old_name_readme_broken_relative_flagged(checker, tmp_path):
    """The README of a last release is what someone on the old name reads."""
    _write(tmp_path, {"oldnames/hive-serve/README.md": "See [move](../../docs/missing.md).\n"})
    checker.SCANNED_MD = []
    problems = checker.check_links()
    assert any("oldnames/hive-serve/README.md:1: broken link" in p for p in problems)


def test_links_package_readme_broken_self_blob_and_anchor_flagged(checker, tmp_path):
    base = checker._SELF_REPO_BLOB_PREFIX
    _write(
        tmp_path,
        {
            "docs/reference/hive-ingest.md": "# hive-ingest\n\n## Real heading\n",
            "tooling/hive-ingest/README.md": (
                f"See [missing]({base}docs/reference/hive-prep.md).\n"
                f"See [bad anchor]({base}docs/reference/hive-ingest.md#nope).\n"
            ),
        },
    )
    checker.SCANNED_MD = []
    problems = checker.check_links()
    assert any("broken link" in p and "hive-prep.md" in p for p in problems)
    assert any("broken anchor" in p and "#nope" in p for p in problems)


def test_links_package_readme_valid_links_clean(checker, tmp_path):
    base = checker._SELF_REPO_BLOB_PREFIX
    _write(
        tmp_path,
        {
            "docs/reference/hive-ingest.md": "# hive-ingest\n\n## API specifications\n",
            "tooling/hive-reader/README.md": "See [ingest](../../docs/reference/hive-ingest.md).\n",
            "tooling/hive-apispec/README.md": (
                f"See [api]({base}docs/reference/hive-ingest.md#api-specifications).\n"
            ),
        },
    )
    checker.SCANNED_MD = []
    assert checker.check_links() == []


# --- Active-vs-deprecated isolation -----------------------------------------


def test_deprecated_isolation_blocks_removed_doc_links_in_guides_and_concepts(checker, tmp_path):
    _write(
        tmp_path,
        {
            "docs/guides/building-a-corpus.md": "See [prep](../reference/hive-prep.md).\n",
            "docs/concepts/how-hive-works.md": "See [journal](../guides/issue-journal.md).\n",
        },
    )
    problems = checker.check_deprecated_isolation()
    assert any("building-a-corpus.md:1" in p and "hive-prep.md" in p for p in problems)
    assert any("how-hive-works.md:1" in p and "issue-journal.md" in p for p in problems)


def test_deprecated_isolation_allows_pointer_to_deprecated_md(checker, tmp_path):
    _write(
        tmp_path,
        {
            "docs/guides/building-a-corpus.md": "See [legacy](../deprecated.md#hive-prep).\n",
            "docs/deprecated.md": "# Deprecated\n\n## hive-prep\n\n## hive-author\n\n## hive-zendesk\n",
        },
    )
    assert checker.check_deprecated_isolation() == []


def test_deprecated_isolation_blocks_deprecated_headings_outside_deprecated_md(checker, tmp_path):
    _write(
        tmp_path,
        {
            "docs/reference/configuration.md": "# Configuration\n\n## hive-prep\n",
            "docs/guides/building-a-corpus.md": "# Build\n\n### Running hivezendesk\n",
        },
    )
    problems = checker.check_deprecated_isolation()
    assert any("configuration.md:3" in p and "hive-prep" in p for p in problems)
    assert any("building-a-corpus.md:3" in p and "hivezendesk" in p for p in problems)


# --- Page-size budgets ------------------------------------------------------


def test_doc_budgets_flags_oversized_readme_and_docs(checker, tmp_path):
    _write(
        tmp_path,
        {
            "README.md": "line\n" * 161,
            "docs/guides/big.md": "line\n" * 351,
            "docs/guides/small.md": "line\n" * 100,
        },
    )
    warnings = checker.check_doc_budgets()
    assert any("README.md: 161 lines exceeds budget of 160" in w for w in warnings)
    assert any("docs/guides/big.md: 351 lines exceeds budget of 350" in w for w in warnings)
    assert not any("small.md" in w for w in warnings)
