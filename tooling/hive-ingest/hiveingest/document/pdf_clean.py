"""Deterministic cleaners for browser-printed HTML-to-PDF export artifacts.

Two targeted cleanups run on PDF document text:

1. `strip_code_gutter` removes consecutive incrementing gutter line numbers (`k, k+1, k+2, ...`)
   merged onto the front of code, SQL, JSON, XML or Java lines during HTML-to-PDF export, while
   preserving ordinary numbered prose lists, Markdown tables, dates and inline numbers.
2. `clean_glyph_artifacts` cleans standalone `/g0` missing-glyph separator tokens rendered between
   wiki tag pills during browser PDF export without altering URLs or filesystem paths.
"""
from __future__ import annotations

import re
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


def strip_code_gutter(text: str, *, is_code_block: bool = False) -> str:
    """Strip consecutive leading gutter line numbers from a multi-line text block."""
    if "\n" not in text:
        return text
    lines = text.split("\n")
    cleaned = strip_code_gutter_lines(lines, is_code_block=is_code_block)
    return "\n".join(cleaned)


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
