#!/usr/bin/env python3
"""Render every Mermaid block in the documentation and enforce the width rule.

`tools/check-docs.py` can tell that a block carries the house style; it cannot tell that the
block parses, or how wide it comes out. Both are what a reader actually hits: a diagram that
broke renders as an error box on GitHub, and a diagram wider than the column is scaled down
until its labels are unreadable (the README hero was six columns wide and rendered at roughly
8px before the house style). This script is the other half of the drift check
(docs/reference/diagram-style.md): it renders every block in every scanned Markdown file with
mermaid-cli, fails on any render error, reads each SVG's natural width and fails any diagram
over `WIDTH_LIMIT_PX`.

How it renders: mermaid-cli's Markdown mode, one browser launch per file, which is what keeps
the whole tree under a minute. When a file fails, every block in it is re-rendered on its own
so the report names the block by `file:line`, not just the file.

What it needs: Node 20 or newer and a Chromium. `mmdc` on PATH is used if present; otherwise
`npx` fetches `@mermaid-js/mermaid-cli` at `MERMAID_CLI_VERSION`, pinned to the major GitHub
renders with (11) so a local pass predicts the page. Set `MMDC` to override the command, and
`PUPPETEER_EXECUTABLE_PATH` to point at a browser you already have (CI points it at the
runner's Chrome and skips puppeteer's own download).

Stdlib only on the Python side. Run from the repository root:

    python3 tools/render-diagrams.py               # render to a temp dir, report, clean up
    python3 tools/render-diagrams.py --out build/  # keep the SVGs for a before/after review
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import ModuleType

TOOLS_DIR = Path(__file__).resolve().parent
MERMAID_CLI_VERSION = "11.17.0"
WIDTH_LIMIT_PX = 1100

_MAX_WIDTH_RE = re.compile(r"max-width:\s*([\d.]+)px")


def load_checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_docs", TOOLS_DIR / "check-docs.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def mmdc_command() -> list[str]:
    if os.environ.get("MMDC"):
        return shlex.split(os.environ["MMDC"])
    if shutil.which("mmdc"):
        return ["mmdc"]
    for name in ("npx", "npx.cmd"):
        if shutil.which(name):
            return [name, "--yes", "--package", f"@mermaid-js/mermaid-cli@{MERMAID_CLI_VERSION}", "mmdc"]
    raise SystemExit(
        "error: neither `mmdc` nor `npx` is on PATH. Install Node 20+ (npx then fetches "
        f"@mermaid-js/mermaid-cli@{MERMAID_CLI_VERSION}), or set MMDC to a command that runs it."
    )


def _run(cmd: list[str], src: Path, out: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*cmd, "--quiet", "--input", str(src), "--output", str(out)],
        capture_output=True,
        text=True,
        check=False,
    )


def _width(svg: Path) -> float | None:
    m = _MAX_WIDTH_RE.search(svg.read_text())
    return float(m.group(1)) if m else None


def render_file(md: Path, rel: str, blocks: list[tuple[int, int]], lines: list[str], cmd: list[str], out_dir: Path) -> list[str]:
    """Render one Markdown file's blocks; return one problem line per failure."""
    problems: list[str] = []
    stem = rel.replace("/", "__").removesuffix(".md")
    work = out_dir / stem
    work.mkdir(parents=True, exist_ok=True)
    src = work / "source.md"
    src.write_text(md.read_text())
    result = _run(cmd, src, work / "rendered.md")
    if result.returncode != 0:
        # Find the block that broke: one render per block, named by its opening line.
        for open_at, close_at in blocks:
            single = work / f"block-{open_at + 1}.mmd"
            single.write_text("\n".join(lines[open_at + 1 : close_at]) + "\n")
            one = _run(cmd, single, work / f"block-{open_at + 1}.svg")
            if one.returncode != 0:
                tail = "; ".join(l.strip() for l in (one.stderr or one.stdout).splitlines() if l.strip())[-400:]
                problems.append(f"{rel}:{open_at + 1}: mermaid render failed: {tail}")
        if not problems:
            tail = "; ".join(l.strip() for l in (result.stderr or result.stdout).splitlines() if l.strip())[-400:]
            problems.append(f"{rel}: mermaid render failed: {tail}")
        return problems
    for n, (open_at, _close_at) in enumerate(blocks, 1):
        svg = work / f"rendered-{n}.svg"
        if not svg.exists():
            problems.append(f"{rel}:{open_at + 1}: mermaid-cli produced no SVG for this block")
            continue
        width = _width(svg)
        if width is None:
            problems.append(f"{rel}:{open_at + 1}: rendered SVG carries no max-width to measure")
        elif width > WIDTH_LIMIT_PX:
            problems.append(
                f"{rel}:{open_at + 1}: diagram is {width:.0f}px wide at 16px; the width rule is "
                f"{WIDTH_LIMIT_PX}px (lay it out top-to-bottom, or fewer columns)"
            )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, help="keep the rendered SVGs under this directory")
    args = parser.parse_args(argv)
    checker = load_checker()
    cmd = mmdc_command()
    browser = os.environ.get("PUPPETEER_EXECUTABLE_PATH")
    if browser and not Path(browser).exists():
        raise SystemExit(f"error: PUPPETEER_EXECUTABLE_PATH={browser} does not exist")
    print(f"mermaid-cli: {' '.join(cmd)}" + (f" (browser {browser})" if browser else ""))

    tmp = None
    if args.out:
        out_dir = args.out
        out_dir.mkdir(parents=True, exist_ok=True)
    else:
        tmp = tempfile.TemporaryDirectory(prefix="hive-diagrams-")
        out_dir = Path(tmp.name)
    try:
        problems: list[str] = []
        rendered = 0
        for md in checker.SCANNED_MD:
            lines = md.read_text().splitlines()
            blocks = checker.mermaid_blocks(lines)
            if not blocks:
                continue
            rel = md.relative_to(checker.ROOT).as_posix()
            problems.extend(render_file(md, rel, blocks, lines, cmd, out_dir))
            rendered += len(blocks)
            print(f"  {rel}: {len(blocks)} block(s)")
    finally:
        if tmp:
            tmp.cleanup()
    if problems:
        print("diagrams:")
        for p in problems:
            print(f"  - {p}")
        print(f"\n{'-' * 60}\n{len(problems)} diagram problem(s) - fix before this is green.")
        return 1
    print(f"diagrams ok: {rendered} rendered, every one under {WIDTH_LIMIT_PX}px" + (f"; SVGs kept under {out_dir}" if args.out else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
