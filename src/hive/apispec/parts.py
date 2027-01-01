"""Split a record that is too large into parts, without losing or changing a character.

A client reads one record whole, so a record must stay small. The parts hold the whole body in
order. Where a cut falls inside a code block or a table, the part closes it and the next part
opens it again. Those added lines are marked, so the body can be put together again exactly.
"""
from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

LIMIT = 58000  # a record over this many bytes is split
HARD_LIMIT = 60000  # what the gate allows
_OVERHEAD = 4000  # bytes a part keeps for its front matter and heading
_HEAD_MAX = 16000  # how much of its opening a split record repeats beside its list of parts
BEGIN, END = "<!-- part:begin -->", "<!-- part:end -->"
SOURCE_MARK = "<!-- source -->"
_CONTINUED = re.compile(r"<!-- continued:(\d)( join)? -->")
_CUT = re.compile(r"<!-- cut:(\d) -->")
_FENCE = re.compile(r"^(`{3,})")
_RULE = re.compile(r"^\|(?:---\|)+$")


def size(text: str) -> int:
    return len(text.encode("utf-8"))


@dataclass
class _Line:
    text: str
    joins: bool  # continues the line before it, which was cut
    reopen: tuple[str, ...]  # what must be written again if a cut falls before this line
    close: tuple[str, ...]
    preferred: bool  # a good place to cut
    bound: bool  # must stay with the line before it


def _segments(line: str, most: int) -> list[str]:
    if size(line) <= most:
        return [line]
    out, start = [], 0
    while start < len(line):
        end = min(len(line), start + most)
        while size(line[start:end]) > most:
            end = start + (end - start) * most // size(line[start:end])
        out.append(line[start:end])
        start = end
    return out


def _lines(body: str, budget: int) -> list[_Line]:
    raw = body.split("\n")
    out: list[_Line] = []
    fence: tuple[str, str] | None = None  # (ticks, opening line)
    table: tuple[str, str] | None = None
    for number, text in enumerate(raw):
        reopen: tuple[str, ...] = ()
        close: tuple[str, ...] = ()
        preferred = bound = False
        if fence:
            reopen, close = (fence[1],), (fence[0],)
            if text.rstrip() == fence[0]:
                bound = True
                fence = None
        else:
            if table and text.startswith("|"):
                reopen = table
                bound = bool(_RULE.match(text))
            else:
                table = None
                following = raw[number + 1] if number + 1 < len(raw) else ""
                if text.startswith("|") and _RULE.match(following):
                    table = (text, following)
                preferred = text.startswith(('<a id="', "## "))
            opened = _FENCE.match(text)
            if opened:
                fence = (opened.group(1), text)
        previous = out[-1].text if out else ""
        bound = bound or previous == SOURCE_MARK or previous.startswith('<a id="')
        for index, segment in enumerate(_segments(text, budget // 4)):
            if index:
                inner = fence is not None or bool(reopen and close)
                again = (fence[1],) if fence else reopen if close else ()
                shut = (fence[0],) if fence else close
                out.append(_Line(segment, True, again if inner else (), shut if inner else (),
                                 False, False))
            else:
                out.append(_Line(segment, False, reopen, close, preferred, bound))
    return out


def _chunks(lines: list[_Line], budget: int) -> list[tuple[int, int]]:
    chunks, start = [], 0
    while start < len(lines):
        used, end, good = 0, start, 0
        while end < len(lines) and used + size(lines[end].text) + 1 <= budget:
            if end > start and lines[end].preferred and not lines[end].bound and used > budget // 3:
                good = end
            used += size(lines[end].text) + 1
            end += 1
        if end < len(lines):
            if good:
                end = good
            else:
                while end > start + 1 and lines[end].bound:
                    end -= 1
        chunks.append((start, end))
        start = end
    return chunks


def split_body(body: str, budget: int = LIMIT - _OVERHEAD) -> list[str]:
    """The body cut into marked regions, each under `budget` bytes plus its markers."""
    lines = _lines(body, budget)
    chunks = _chunks(lines, budget)
    out = []
    for start, end in chunks:
        region: list[str] = [BEGIN]
        if start:
            first = lines[start]
            joined = " join" if first.joins else ""
            region.append(f"<!-- continued:{len(first.reopen)}{joined} -->")
            region += first.reopen
        for index in range(start, end):
            if lines[index].joins and index > start:
                region[-1] += lines[index].text
            else:
                region.append(lines[index].text)
        if end < len(lines):
            after = lines[end]
            region += after.close
            region.append(f"<!-- cut:{len(after.close)} -->")
        region.append(END)
        out.append("\n".join(region))
    return out


def join_parts(texts: list[str]) -> str:
    """The body that `split_body` cut, from the texts of the parts in order."""
    whole: list[str] = []
    for text in texts:
        lines = text.split("\n")
        try:
            region = lines[lines.index(BEGIN) + 1: len(lines) - 1 - lines[::-1].index(END)]
        except ValueError as error:
            raise ValueError("a part has no marked region") from error
        join = False
        opened = _CONTINUED.fullmatch(region[0]) if region else None
        if opened:
            join = bool(opened.group(2))
            region = region[1 + int(opened.group(1)):]
        cut = _CUT.fullmatch(region[-1]) if region else None
        if cut:
            region = region[:-(1 + int(cut.group(1)))]
        if join and whole and region:
            whole[-1] += region[0]
            region = region[1:]
        whole += region
    return "\n".join(whole)


def head_of(body: str) -> str:
    """The opening of a body, up to its first section, as long as it stays small."""
    kept: list[str] = []
    for line in body.split("\n"):
        if line.startswith(("## ", "<a id=", SOURCE_MARK, "```", "|")):
            break
        kept.append(line)
    text = "\n".join(kept).rstrip()
    return text if size(text) <= _HEAD_MAX else body.split("\n", 1)[0][:2000]


def outside_code(text: str) -> Iterator[str]:
    """The lines of a body, or of one part of it, that no code block holds."""
    lines = text.split("\n")
    opening = _CONTINUED.fullmatch(lines[1]) if lines[0] == BEGIN and len(lines) > 1 else None
    # The rest of a line that was cut starts no line of its own.
    rest = 2 + int(opening.group(1)) if opening and opening.group(2) else -1
    ticks = ""
    for number, line in enumerate(lines):
        if number == rest:
            continue
        if ticks:
            if line.rstrip() == ticks:
                ticks = ""
            continue
        opened = _FENCE.match(line)
        if opened:
            ticks = opened.group(1)
            continue
        yield line


def anchors(text: str) -> int:
    """How many operation sections start in a body or a part."""
    return sum(1 for line in outside_code(text) if line.startswith('<a id="'))


def holds(*regions: str) -> str:
    """What one part, or several in a row, hold, from the headings in them."""
    headings = [line.lstrip("# ") for region in regions for line in outside_code(region)
                if line.startswith(("## ", "### "))]
    if not headings:
        return "continuation"
    if len(headings) == 1:
        return headings[0][:160]
    return f"{headings[0][:100]} .. {headings[-1][:100]} ({len(headings)} sections)"
