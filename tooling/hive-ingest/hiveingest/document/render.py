"""The text of a record as markdown, with the anchors that cards cite."""
from __future__ import annotations

import re
from collections.abc import Sequence

from hiveingest.document.text import collapse


def _plain(text: str) -> str:
    """A line of source text that starts with `#` is not a heading of the record."""
    return "\n".join(f"\\{line}" if line.startswith("#") else line for line in text.split("\n"))


def heading(level: int, number: str, title: str, anchor: str) -> str:
    shown = f"{number} {title}" if number else title
    return f"{'#' * min(level + 1, 6)} {shown} {{#{anchor}}}"


def fenced(text: str, language: str = "") -> str:
    """A code block that no run of backticks in the text can close."""
    longest = max(map(len, re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    lang = language.strip()
    return f"{fence}{lang}\n{text}\n{fence}"


def paragraph(label: str, text: str, language: str = "") -> str:
    return fenced(text, language) if label == "code" else _plain(text)


def item(text: str, marker: object, depth: int) -> str:
    bullet = str(marker) if marker and str(marker)[:1].isalnum() else "-"
    return f"{'  ' * max(0, depth - 1)}{bullet} {collapse(text)}"


def document(blocks: Sequence[tuple[str, bool]]) -> str:
    """Blocks apart by an empty line, except the items of one list."""
    parts: list[str] = []
    listed_before = False
    for text, listed in blocks:
        if not text:
            continue
        if parts:
            parts.append("\n" if listed and listed_before else "\n\n")
        parts.append(text)
        listed_before = listed
    return "".join(parts) + "\n" if parts else ""


def note(kind: str, text: str) -> str:
    return f"> {kind.capitalize()}: {collapse(text)}"


def _cell(text: str) -> str:
    return collapse(text).replace("|", "\\|")


def table(anchor: str, grid: Sequence[Sequence[str]], caption: str) -> str:
    title = f"Table {anchor} {{#{anchor}}}" + (f": {collapse(caption)}" if caption else "")
    lines = [title, "", "| row | " + " | ".join(map(_cell, grid[0])) + " |",
             "|---" * (len(grid[0]) + 1) + "|"]
    lines += [f"| {anchor}.r{n} | " + " | ".join(map(_cell, row)) + " |"
              for n, row in enumerate(grid[1:], 1)]
    return "\n".join(lines)


def marked(text: str, anchor: str, diagram: object) -> str:
    """The text with the line that names the diagram record under the marker of a figure."""
    marker = re.compile(rf"^(\[\[figure {re.escape(anchor)}\]\])(\nDiagram: [^\n]*)?$",
                        re.MULTILINE)
    return marker.sub(
        lambda m: m.group(1) + (f"\nDiagram: {diagram}" if diagram else ""), text, count=1)


def figure(anchor: str, caption: object, labels: Sequence[str]) -> str:
    lines = [f"[[figure {anchor}]]"]
    if caption:
        lines.append(f"Caption: {collapse(str(caption))}")
    if labels:
        lines.append("Text in the picture: " + "; ".join(collapse(label) for label in labels))
    return "\n".join(lines)
