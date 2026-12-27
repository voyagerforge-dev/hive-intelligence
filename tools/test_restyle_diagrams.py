"""Regression tests for tools/restyle-diagrams.py, the writer behind the diagram house style.

Run locally (not part of a tooling package suite):

    python -m pytest tools/test_restyle_diagrams.py -v

The contract under test is small and worth locking: the script writes exactly what
`tools/check-docs.py` accepts, keeps the variant a block asked for, is idempotent, and never
touches anything but the header and the role class definitions. Both scripts are hyphenated
and loaded by path, matching how CI invokes them (plain `python3`).
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), TOOLS_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def restyler():
    return _load("restyle-diagrams")


@pytest.fixture
def checker(tmp_path):
    module = _load("check-docs")
    module.ROOT = tmp_path
    return module


_BARE = (
    "# Title\n\n"
    "```mermaid\n"
    "flowchart TB\n"
    "    accTitle: A probe\n"
    "    accDescr: One probe node.\n"
    '    a["A"] --> b{{"B"}}\n'
    "    class b gate\n"
    "```\n\n"
    "Prose after.\n"
)


def _check(checker, tmp_path, text: str) -> list[str]:
    (tmp_path / "probe.md").write_text(text)
    checker.SCANNED_MD = [tmp_path / "probe.md"]
    return checker.check_mermaid()


def test_bare_flowchart_gets_classic_header_and_classdefs(restyler, checker, tmp_path):
    out = restyler.restyle_text(_BARE, checker)
    classic, _ = checker.mermaid_headers()
    assert "```mermaid\n" + "\n".join(classic) + "\nflowchart TB" in out
    assert "    class b gate" in out
    assert out.index("classDef gate") < out.index("    class b gate")
    assert _check(checker, tmp_path, out) == []


def test_hand_drawn_variant_is_kept_and_normalised(restyler, checker, tmp_path):
    """A block that asked for the hand-drawn look keeps it, even when the rest of its
    header had drifted; the drifted keys are replaced, not merged."""
    drifted = _BARE.replace(
        "```mermaid\n", "```mermaid\n---\nconfig:\n  look: handDrawn\n  theme: forest\n---\n", 1
    )
    out = restyler.restyle_text(drifted, checker)
    _, hand_drawn = checker.mermaid_headers()
    assert "\n".join(hand_drawn) in out
    assert "forest" not in out
    assert _check(checker, tmp_path, out) == []


def test_idempotent(restyler, checker):
    once = restyler.restyle_text(_BARE, checker)
    assert restyler.restyle_text(once, checker) == once


def test_drifted_classdef_is_replaced_and_foreign_classdef_kept(restyler, checker, tmp_path):
    """A role's colour is not the diagram's to change; a classDef for something that is not
    a role is left alone (the check will then report it, which is the right outcome)."""
    drifted = _BARE.replace(
        "    class b gate\n",
        "    classDef gate fill:#ff0000\n    classDef local fill:#00ff00\n    class b gate\n",
    )
    out = restyler.restyle_text(drifted, checker)
    assert "fill:#ff0000" not in out
    assert out.count("classDef gate ") == 1
    assert "classDef local fill:#00ff00" in out


def test_non_flowchart_gets_header_only(restyler, checker, tmp_path):
    seq = _BARE.replace(
        'flowchart TB\n    accTitle: A probe\n    accDescr: One probe node.\n    a["A"] --> b{{"B"}}\n    class b gate\n',
        "sequenceDiagram\n    accTitle: A call\n    accDescr: One call.\n    A->>B: hi\n",
    )
    out = restyler.restyle_text(seq, checker)
    assert "classDef" not in out
    assert _check(checker, tmp_path, out) == []


def test_prose_and_other_fences_untouched(restyler, checker):
    text = "Intro.\n\n```bash\necho ---\n```\n\n" + _BARE
    out = restyler.restyle_text(text, checker)
    assert out.startswith("Intro.\n\n```bash\necho ---\n```\n\n")
    assert out.endswith("Prose after.\n")


def test_empty_block_left_for_the_check(restyler, checker):
    text = "```mermaid\n```\n"
    assert restyler.restyle_text(text, checker) == text
