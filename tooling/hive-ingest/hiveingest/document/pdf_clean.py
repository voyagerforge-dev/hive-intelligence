"""Deterministic cleaners for browser-printed HTML-to-PDF export artifacts.

Three targeted cleanups run on PDF document text:

1. `PdfGutter` removes consecutive incrementing gutter line numbers (`k, k+1, k+2, ...`)
   merged into code, SQL, JSON, XML or Java blocks during HTML-to-PDF export, while preserving
   ordinary numbered prose lists, Markdown tables, dates and inline numbers. Docling joins the
   lines of a PDF block with a space, so the lines of the text layer say where each one starts.
2. `clean_glyph_artifacts` cleans standalone `/g0` missing-glyph separator tokens rendered between
   wiki tag pills during browser PDF export without altering URLs or filesystem paths.
3. `normalize_spaced_identifiers` repairs spurious horizontal spaces inserted around underscores
   and double colons inside technical identifiers (for example `SVC _ EXPORT _ QUEUE` or
   `ERR :: 1010`). A join needs a token that looks like an identifier (upper case, a digit, a
   capital inside the word, a dotted prefix such as `o.order`, or an existing `_` or `::` in the
   chain), so prose (`The _ is a wildcard`, `Note :: this matters`) and code idioms
   (`for _ in range(10):`) stay as they are. Markdown emphasis (`_word_`, `_italic phrase_`),
   horizontal rules (`___`), and leading-underscore prose references (`Pass _id`) stay too.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass

_MIN_GUTTER_RUN = 3

# Positive line number followed by horizontal whitespace and code, or alone on a blank code line.
# Punctuation immediately after the number (`1.`, `1)`, `1:`, `2025-01-01`) never matches.
_GUTTER_LINE_RE = re.compile(
    r"^(?P<lead>[ \t]*)(?P<num>[1-9]\d{0,4})(?:(?P<sep>[ \t]+)(?P<body>.*)|(?P<empty>[ \t]*))$"
)
_LIST_PUNCT_RE = re.compile(r"^[.):-](?:\s|$)")
_DATE_BODY_RE = re.compile(
    r"^\s*(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+(?:19|20)\d{2}\b",
    re.IGNORECASE,
)
_MD_TABLE_RE = re.compile(r"^\s*\|.*\|\s*$")

# Strong code/SQL/JSON/markup indicators used when the PDF block was not explicitly labeled `code`.
_STRUCTURAL_CODE_RE = re.compile(r"^\s*[{}()\[\];,]+\s*$")
_JSON_PAIR_RE = re.compile(r'^\s*"[^"\n]+"\s*:')
_XML_TAG_RE = re.compile(r"^\s*</?[A-Za-z][\w:.-]*(?:\s+[^>\n]*|/)?>")
_COMMENT_RE = re.compile(r"^\s*(?:--|//|/\*|\*/)")
_SQL_UPPER_RE = re.compile(
    r"^\s*(?:SELECT|FROM|WHERE|AND|OR|INNER|LEFT|RIGHT|FULL|CROSS|OUTER|JOIN|ON|"
    r"GROUP\s+BY|ORDER\s+BY|HAVING|INSERT|INTO|VALUES|UPDATE|SET|DELETE|CREATE|ALTER|DROP|"
    r"UNION|LIMIT|OFFSET|WITH|BEGIN|END|COMMIT|ROLLBACK|CASE|WHEN|THEN|ELSE|DECLARE|"
    r"FETCH|EXEC|CALL|GRANT|REVOKE)\b"
)
_SQL_CLAUSE_RE = re.compile(
    r"^\s*(?:(?i:select\s+\*)|select\s+(?:distinct\b|[\w.`\"]+\s*(?:,|from\b))|"
    r"from\s+[a-zA-Z_][\w.`\"]*(?:\s+[a-zA-Z_]\w*)?\s*$|"
    r"where\s+[a-zA-Z_][\w.`\"]*\s*(?:=|!=|<>|<|>|\bin\b|\bis\b|\blike\b)|"
    r"order\s+by\b|group\s+by\b|inner\s+join\b|left\s+join\b|right\s+join\b|"
    r"insert\s+into\b|delete\s+from\b|"
    r"create\s+(?:or\s+replace\s+)?(?:table|view|index|procedure|function|trigger)\b|"
    r"alter\s+table\b)"
)
_LANG_DECL_RE = re.compile(
    r"^\s*(?:public|private|protected|static|final|class|interface|enum|package|import|export|"
    r"def|async\s+def|function|const|let|var|return|throw|try|catch|finally|elif|endif|switch|"
    r"for\s*\(|while\s*\(|if\s*\(|@[A-Za-z_][\w.]*|curl\s+-|#include\b|"
    r"from\s+[\w.]+\s+import\b)"
)
_TYPED_DECL_RE = re.compile(
    r"^[A-Z]\w*(?:<.*>)?(?:\[\])*\s+[a-z_]\w*\s*(?:=.*;(?:\s*//.*)?|\(.*\)\s*\{)$"
)
_CODE_OP_RE = re.compile(r"(?:==|!=|<>|<=|>=|:=|->|=>|::|&&|\|\|)")
_METHOD_CALL_RE = re.compile(r"\b[A-Za-z_]\w*\.[A-Za-z_]\w*\s*\(")
_ASSIGN_RE = re.compile(r"^[A-Za-z_][\w.]*\s*=\s*(?:['\"\d\[{(]|[A-Za-z_]\w*)")
_QUOTED_DELIM_RE = re.compile(r"""['"][^'"\n]*['"]\s*[,;)\]]+$""")
_BRACES_RE = re.compile(r"[{}]")
_SENTENCE_START_RE = re.compile(r"^[A-Z][A-Za-z'’-]*[,:]?\s")
_PROSE_SENTENCE_RE = re.compile(r"^[A-Z][a-z]+(?:\s+[A-Za-z,'-]+){3,}[.?!]\s*$")
_CODE_SIGNAL_CHARS = frozenset("{}[];=()")

# Standalone `/g0` glyph artifact tokens (never matching URLs or path segments like `/var/g0/x`).
_GLYPH_RUN_RE = re.compile(r"[ \t]*(?:(?<=^)|(?<=[ \t]))/g0(?:[ \t]+/g0)*(?=[ \t]|$)[ \t]*")

# Valid Markdown emphasis spans (`_word_`, `_italic phrase_`, `__bold__`, `___both___`) on one line.
_MD_EMPHASIS_RE = re.compile(
    r"(?<![A-Za-z0-9_])(_{1,3})(?=[^\s_])(?:[^_\n]*?[^\s_])?\1(?![A-Za-z0-9_])"
)
# Candidate alphanumeric chains joined by single underscores with optional horizontal spaces.
_SPACED_UNDERSCORE_CHAIN_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z0-9]+(?:[ \t]*(?<!_)_(?!_)[ \t]*[A-Za-z0-9]+)+(?![A-Za-z0-9_])"
)
_UNDERSCORE_SEP_RE = re.compile(r"([ \t]*_[ \t]*)")
# Spaced double-colon technical identifiers (`ERR :: 1010`, `APP:: 1010`, `pkg :: sub :: Item`).
_SPACED_COLON_RE = re.compile(
    r"(?<![A-Za-z0-9_:])([A-Za-z][A-Za-z0-9_]{1,17})"
    r"((?:[ \t]*(?<!:)::(?!:)[ \t]*[A-Za-z0-9_.-]+)+)"
)
_COLON_SEP_RE = re.compile(r"[ \t]*::[ \t]*")


@dataclass(frozen=True)
class _GutterMatch:
    line: str
    lead: str
    num_str: str
    num: int
    sep: str
    body: str


def _parse_gutter_line(line: str) -> _GutterMatch | None:
    match = _GUTTER_LINE_RE.match(line)
    if match is None:
        return None
    body = match.group("body") or ""
    if body and _LIST_PUNCT_RE.match(body):
        return None
    if body and _MD_TABLE_RE.match(body):
        return None
    return _GutterMatch(
        line=line,
        lead=match.group("lead"),
        num_str=match.group("num"),
        num=int(match.group("num")),
        sep=match.group("sep") or "",
        body=body,
    )


def _looks_like_prose_sentence(body: str) -> bool:
    stripped = body.strip()
    if not stripped or any(ch in _CODE_SIGNAL_CHARS for ch in stripped):
        return False
    return bool(_PROSE_SENTENCE_RE.match(stripped))


def _looks_like_code_line(body: str) -> bool:
    stripped = body.strip()
    if not stripped:
        return False
    if (
        _STRUCTURAL_CODE_RE.match(stripped)
        or _JSON_PAIR_RE.match(stripped)
        or _XML_TAG_RE.match(stripped)
        or _COMMENT_RE.match(stripped)
        or _SQL_UPPER_RE.match(stripped)
        or _SQL_CLAUSE_RE.match(stripped)
        or _LANG_DECL_RE.match(stripped)
        or _TYPED_DECL_RE.match(stripped)
    ):
        return True
    if _SENTENCE_START_RE.match(stripped):
        return False
    if (
        _CODE_OP_RE.search(stripped)
        or _METHOD_CALL_RE.search(stripped)
        or _ASSIGN_RE.match(stripped)
        or _QUOTED_DELIM_RE.search(stripped)
        or _BRACES_RE.search(stripped)
    ):
        return True
    return stripped.endswith(";") and (
        any(ch in stripped for ch in "=(.)_\"'") or len(stripped.split()) <= 6
    )


def _run_is_code_gutter(run: Sequence[_GutterMatch], *, is_code_block: bool) -> bool:
    if len(run) < _MIN_GUTTER_RUN:
        return False
    non_empty = [item for item in run if item.body.strip()]
    if any(_DATE_BODY_RE.match(item.body) for item in non_empty):
        return False
    code_hits = sum(1 for item in non_empty if _looks_like_code_line(item.body))
    if code_hits < 2:
        return False
    if is_code_block:
        return True
    prose_count = sum(1 for item in non_empty if _looks_like_prose_sentence(item.body))
    if prose_count * 4 > len(non_empty):
        return False
    return code_hits * 5 >= len(non_empty) * 3


def _strip_run(run: Sequence[_GutterMatch]) -> list[str]:
    non_empty = [item for item in run if item.body.strip()]
    if all(item.sep.startswith("\t") for item in non_empty):
        return [item.sep[1:] + item.body if item.body.strip() else "" for item in run]

    max_gutter_end = max(len(item.lead) + len(item.num_str) for item in non_empty) + 1
    code_cols = [len(item.lead) + len(item.num_str) + len(item.sep) for item in non_empty]
    min_code_col = min(code_cols)
    if min_code_col >= max_gutter_end:
        return [item.line[min_code_col:] if item.body.strip() else "" for item in run]

    min_sep = min(len(item.sep) for item in non_empty)
    return [item.sep[min_sep:] + item.body if item.body.strip() else "" for item in run]


def strip_code_gutter_lines(lines: Sequence[str], *, is_code_block: bool = False) -> list[str]:
    """Strip consecutive code-block gutter line numbers from `lines`."""
    if len(lines) < _MIN_GUTTER_RUN:
        return list(lines)

    parsed = [_parse_gutter_line(line) for line in lines]
    out = list(lines)
    idx = 0
    total = len(lines)
    while idx < total:
        first = parsed[idx]
        if first is None:
            idx += 1
            continue
        end = idx + 1
        while end < total:
            nxt = parsed[end]
            prev = parsed[end - 1]
            if nxt is None or prev is None or nxt.num != prev.num + 1:
                break
            end += 1
        run = [item for item in parsed[idx:end] if item is not None]
        if _run_is_code_gutter(run, is_code_block=is_code_block):
            out[idx:end] = _strip_run(run)
        idx = end
    return out


def _head(body: str) -> str:
    """The first word of a line, which Docling returns as the text layer has it."""
    match = re.match(r"\W*[^\W_]*", body)
    return match.group().strip() if match else ""


def _gutter_lines(lines: Sequence[str], *, is_code_block: bool) -> list[tuple[int, str]]:
    """(gutter number, first word) of each line that loses its number."""
    cleaned = strip_code_gutter_lines(lines, is_code_block=is_code_block)
    return [
        (item.num, _head(item.body))
        for line, new in zip(lines, cleaned, strict=True)
        if line != new and (item := _parse_gutter_line(line)) is not None
    ]


def _gutter_columns(lines: Sequence[str]) -> list[list[str]]:
    """Gutters that the text layer holds as a column: bare numbers, then as many code lines.
    Each is returned with its numbers put back in front of its lines."""
    columns: list[list[str]] = []
    numbers: list[int] = []
    for at, line in enumerate(lines):
        item = _parse_gutter_line(line)
        bare = item.num if item is not None and not item.body.strip() else None
        if bare is not None and (not numbers or bare == numbers[-1] + 1):
            numbers.append(bare)
            continue
        if len(numbers) >= _MIN_GUTTER_RUN:
            code = lines[at : at + len(numbers)]
            columns.append([f"{number} {body}" for number, body in zip(numbers, code)])
        numbers = [] if bare is None else [bare]
    return columns


def _marker(number: int, head: str) -> re.Pattern[str]:
    # A blank line of code has no word, so the next number must follow its own.
    after = f"(?={re.escape(head)})" if head else rf"(?={number + 1}(?!\S)|$)"
    return re.compile(rf"(?<!\S){number}(?:[ \t]+|$){after}")


class PdfGutter:
    """The code-block gutter numbers of one PDF, found in the lines of its text layer."""

    def __init__(self, lines: Sequence[str]) -> None:
        lines = [unicodedata.normalize("NFKC", line) for line in lines]
        self._lines = {code: _gutter_lines(lines, is_code_block=code) for code in (False, True)}
        self._columns = _gutter_columns(lines)

    def strip(self, text: str, *, is_code_block: bool = False) -> str:
        """`text`, one block as Docling returned it, without its gutter numbers. A line starts
        where a number was. A text that does not start with a gutter number stays as it is."""
        leading = re.match(r"\s*([1-9]\d{0,4})(?!\S)", text)
        if leading is None:
            return text
        for column in self._columns:
            if strip_code_gutter_lines(column, is_code_block=is_code_block) == column:
                continue
            items = [item for line in column if (item := _parse_gutter_line(line)) is not None]
            numbers = r"[ \t]+".join(item.num_str for item in items)
            head = re.escape(_head(items[0].body))
            match = re.match(rf"\s*{numbers}[ \t]+(?={head})", text)
            if match:
                return text[match.end() :]

        lines = self._lines[is_code_block]
        best: list[re.Match[str]] = []
        for at, (number, head) in enumerate(lines):
            if number != int(leading[1]) or not head:
                continue
            first = _marker(number, head).match(text, leading.start(1))
            if first is None:
                continue
            found = [first]
            for later, later_head in lines[at + 1 :]:
                if later != number + len(found):
                    break
                match = _marker(later, later_head).search(text, found[-1].end())
                if match is None:
                    break
                found.append(match)
            if len(found) > len(best):
                best = found
        if not best:
            return text
        ends = [match.start() for match in best[1:]] + [len(text)]
        return "\n".join(
            text[match.end() : end].rstrip() for match, end in zip(best, ends, strict=True)
        )


def _clean_glyph_line(line: str) -> str:
    if "/g0" not in line:
        return line

    def _replace(match: re.Match[str]) -> str:
        start, end = match.span()
        if start == 0 or end == len(line):
            return ""
        left_ch = line[start - 1]
        right_ch = line[end]
        if left_ch in ":,;(-[":
            return " "
        if right_ch in ",;.)]:":
            return ""
        return ", "

    return _GLYPH_RUN_RE.sub(_replace, line)


def clean_glyph_artifacts(text: str) -> str:
    """Replace standalone browser-PDF `/g0` glyph separators between tag pills cleanly."""
    if "/g0" not in text:
        return text
    return "\n".join(_clean_glyph_line(line) for line in text.split("\n"))


def _is_upper_ident(segment: str) -> bool:
    return len(segment) >= 2 and any(ch.isalpha() for ch in segment) and segment == segment.upper()


def _is_ident_right(segment: str) -> bool:
    return bool(segment) and (
        segment.isdigit() or any(ch.isupper() for ch in segment)
    )


def _is_identifier(segment: str) -> bool:
    """Whether a word reads as an identifier: upper case, a digit, a capital inside, or a `_`."""
    inner_capital = any(ch.isupper() for ch in segment[1:]) and any(ch.islower() for ch in segment)
    return (_is_upper_ident(segment) or inner_capital or "_" in segment
            or any(ch.isdigit() for ch in segment))


def _repair_underscore_chain(match: re.Match[str]) -> str:
    raw = match.group(0)
    if " " not in raw and "\t" not in raw:
        return raw
    parts = _UNDERSCORE_SEP_RE.split(raw)
    segments = parts[0::2]
    seps = parts[1::2]
    collapse = [False] * len(seps)
    symmetric = [(sep[0] in " \t") == (sep[-1] in " \t") for sep in seps]

    start = match.start()
    dotted = start >= 2 and match.string[start - 1] == "." and (
        match.string[start - 2].isalnum() or match.string[start - 2] == "_")
    named = [_is_identifier(segment) for segment in segments]
    named[0] = named[0] or dotted

    def joined(index: int) -> bool:
        """Whether the word at `index` stands in a run of words that this chain already joins."""
        return (index > 0 and collapse[index - 1]) or (index < len(seps) and collapse[index])

    # Pass 1: an underscore with no space joins. A symmetric ` _ ` joins only next to a word that
    # reads as an identifier, or next to a run of words that already joined.
    for idx, sep in enumerate(seps):
        if sep.strip(" \t") == sep:
            collapse[idx] = True
    moved = True
    while moved:
        moved = False
        for idx, sep in enumerate(seps):
            if collapse[idx] or not symmetric[idx]:
                continue
            if named[idx] or named[idx + 1] or joined(idx) or joined(idx + 1):
                collapse[idx] = True
                moved = True

    # Pass 2: conservative asymmetric spaces (`A _B` or `A_ B`) in unmistakable identifiers.
    for idx, sep in enumerate(seps):
        if collapse[idx]:
            continue
        left_ws = sep[0] in " \t"
        right_ws = sep[-1] in " \t"
        left_seg = segments[idx]
        right_seg = segments[idx + 1]
        if left_ws and not right_ws:
            if (_is_upper_ident(left_seg) and _is_ident_right(right_seg)) or (
                idx > 0
                and collapse[idx - 1]
                and idx + 1 < len(seps)
                and collapse[idx + 1]
            ):
                collapse[idx] = True
        elif right_ws and not left_ws and (
            (_is_upper_ident(left_seg) and _is_ident_right(right_seg))
            or (idx > 0 and collapse[idx - 1])
            or (idx + 1 < len(seps) and collapse[idx + 1])
        ):
            collapse[idx] = True

    out = [segments[0]]
    for idx, sep in enumerate(seps):
        out.append("_" if collapse[idx] else sep)
        out.append(segments[idx + 1])
    return "".join(out)


def _normalize_spaced_underscores_line(line: str) -> str:
    if "_" not in line or (" " not in line and "\t" not in line):
        return line
    chunks: list[str] = []
    pos = 0
    for em in _MD_EMPHASIS_RE.finditer(line):
        start, end = em.span()
        if start > pos:
            chunks.append(_SPACED_UNDERSCORE_CHAIN_RE.sub(_repair_underscore_chain, line[pos:start]))
        chunks.append(line[start:end])
        pos = end
    if pos < len(line):
        chunks.append(_SPACED_UNDERSCORE_CHAIN_RE.sub(_repair_underscore_chain, line[pos:]))
    return "".join(chunks)


def _repair_spaced_colons(match: re.Match[str]) -> str:
    tail = match.group(2)
    if " " not in tail and "\t" not in tail:
        return match.group(0)
    names = [match.group(1), *(part.strip(".-") for part in _COLON_SEP_RE.split(tail)[1:])]
    # Two or more `::` make a path of names. One needs an identifier on both of its sides.
    if len(names) == 2 and not (_is_identifier(names[0]) and _is_identifier(names[1])):
        return match.group(0)
    return match.group(1) + _COLON_SEP_RE.sub("::", tail)


def _normalize_identifier_line(line: str) -> str:
    if "_" in line:
        line = _normalize_spaced_underscores_line(line)
    if "::" in line:
        line = _SPACED_COLON_RE.sub(_repair_spaced_colons, line)
    return line


def normalize_spaced_identifiers(text: str) -> str:
    """Repair PDF-inserted spaces around `_` and `::` in technical identifiers without altering
    Markdown italic emphasis, horizontal rules, or ordinary prose."""
    if "_" not in text and "::" not in text:
        return text
    return "\n".join(_normalize_identifier_line(line) for line in text.split("\n"))
