#!/usr/bin/env python3
"""Rewrite every Mermaid block's style header to the canonical copy, idempotently.

The diagram house style (docs/reference/diagram-style.md) puts the same front-matter header at
the top of every block and the same five `classDef` lines in every flowchart. Nobody should
hand-edit that boilerplate in 30 places: this script writes it, and `tools/check-docs.py`
refuses a block that differs from what this script would write. A palette change is therefore
one edit to `tools/mermaid-header.yaml` or to `MERMAID_CLASSDEFS` in check-docs.py, then one
run of this script.

What it does to each block, and nothing else:

- Replaces the front-matter (`---` ... `---`) with the canonical header. A block whose
  existing header says `look: handDrawn` keeps the hand-drawn variant; every other block gets
  the classic one. To switch a diagram, write `look: handDrawn` under `config:` (or delete
  it) and run this.
- In a flowchart, removes any `classDef` for one of the five roles and writes the canonical
  five, placed before the first `class` statement so definitions read before uses.

It never touches nodes, edges, labels, `accTitle`/`accDescr` or the diagram's direction: those
are authoring, and the check reports them. Running it twice changes nothing the second time.

Stdlib only. Run from the repository root:

    python3 tools/restyle-diagrams.py            # rewrite in place, list what changed
    python3 tools/restyle-diagrams.py --check    # exit 1 if anything would change
"""
from __future__ import annotations

import argparse
import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

TOOLS_DIR = Path(__file__).resolve().parent

_LOOK_HAND_DRAWN_RE = re.compile(r"^\s*look\s*:\s*handDrawn\b")
_ROLE_CLASSDEF_RE = re.compile(r"^\s*classDef\s+(gate|model|store|boundary|actor)\b")
_CLASS_STMT_RE = re.compile(r"^\s*class\s+\S")
_FLOWCHART_RE = re.compile(r"^\s*(flowchart|graph)\b")
_INDENT = "    "


def load_checker() -> ModuleType:
    """tools/check-docs.py is hyphenated, so it is loaded by path; it owns the canonical
    header, the class definitions and the block scanner, and this script reuses all three."""
    spec = importlib.util.spec_from_file_location("check_docs", TOOLS_DIR / "check-docs.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _split_front_matter(body: list[str]) -> tuple[list[str], list[str]]:
    """(front-matter lines without the fences, the rest). No front-matter: ([], body)."""
    if body and body[0].strip() == "---":
        for j in range(1, len(body)):
            if body[j].strip() == "---":
                return body[1:j], body[j + 1 :]
    return [], body


def restyle_body(body: list[str], checker: ModuleType) -> list[str]:
    """The canonical form of one block body (the lines between the fences)."""
    classic, hand_drawn = checker.mermaid_headers()
    front, rest = _split_front_matter(body)
    header = hand_drawn if any(_LOOK_HAND_DRAWN_RE.match(l) for l in front) else classic
    while rest and not rest[0].strip():
        rest.pop(0)
    while rest and not rest[-1].strip():
        rest.pop()
    first = next((l for l in rest if l.strip()), "")
    if _FLOWCHART_RE.match(first):
        rest = [l for l in rest if not _ROLE_CLASSDEF_RE.match(l)]
        defs = [_INDENT + d for d in checker.MERMAID_CLASSDEFS]
        at = next((i for i, l in enumerate(rest) if _CLASS_STMT_RE.match(l)), len(rest))
        rest = rest[:at] + defs + rest[at:]
    return header + rest


def restyle_text(text: str, checker: ModuleType) -> str:
    lines = text.splitlines()
    # Rewrite from the bottom up so earlier block indexes stay valid while bodies change size.
    for open_at, close_at in reversed(checker.mermaid_blocks(lines)):
        body = lines[open_at + 1 : close_at]
        if not any(l.strip() for l in body):
            continue  # an empty block is a check failure, not something to dress up
        lines[open_at + 1 : close_at] = restyle_body(body, checker)
    out = "\n".join(lines)
    return out + "\n" if text.endswith("\n") else out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="report files that would change and exit 1 if any")
    args = parser.parse_args(argv)
    checker = load_checker()
    changed: list[Path] = []
    for md in checker.SCANNED_MD:
        before = md.read_text()
        after = restyle_text(before, checker)
        if after != before:
            changed.append(md)
            if not args.check:
                md.write_text(after)
    for md in changed:
        print(f"{'would restyle' if args.check else 'restyled'}: {md.relative_to(checker.ROOT)}")
    if not changed:
        print("every mermaid block already carries the canonical header and class definitions")
    return 1 if (args.check and changed) else 0


if __name__ == "__main__":
    sys.exit(main())
