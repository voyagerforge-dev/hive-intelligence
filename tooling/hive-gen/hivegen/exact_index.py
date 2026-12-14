"""Deterministic exact-identifier extractor and in-memory inverted index.

Shared by `hive-gen` and `hive-serve` so concept-card retrieval (`find_concepts`) and
source-record retrieval (`find_records`) normalize, extract, and look up technical
identifiers with one pure-stdlib contract (zero ML dependencies, zero external state).

Key invariants:
- **Spaced-identifier repair:** Defensively repairs PDF-export horizontal spaces inserted
  around underscores and double colons (for example `SVC _ EXPORT _ PRINT` ->
  `SVC_EXPORT_PRINT`, `ERR :: 1010` -> `ERR::1010`) without corrupting Markdown emphasis
  (`_italic_`), horizontal rules (`___`), or ordinary prose.
- **Strict token boundaries:** Dotted configuration keys (`a.b`, `a.b.c+`) enforce strict
  word and dot boundaries on both sides, and index lookup checks exact normalized token
  equality. `pkg.loop` never falsely matches `pkg.loopPublish`, and
  `svc.param.nonexistent` never falsely matches `svc.param`.
- **Colon-delimited hook paths:** `A:B:C:Tail` indexes both the full normalized hook path
  and its trailing segment (`Tail`) so callers querying either form reach the owner.
"""
from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from hivegen.records import strip_frontmatter

_MIN_TOKEN_LEN = 4
_MAX_TOKEN_LEN = 128

_DELETED = re.compile(r"\{--.*?--\}", re.DOTALL)
_INSERTED = re.compile(r"\{\+\+(.*?)\+\+\}", re.DOTALL)
_MARKDOWN_ANCHOR = re.compile(r"\{#[^{}\s]+\}")
_MD_ROW_ID = re.compile(r"^\|\s*(?:row|t\d+\.r\d+)\s*(?=\|)")
_URL_ORIGIN = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^/\s]+")
_ROW_TOKEN = re.compile(r"^t\d+\.r\d+$", re.IGNORECASE)
_FIGURE_OCR_PREFIXES = ("[[figure ", "Text in the picture:", "Diagram:")

# Markdown emphasis spans (`_word_`, `_italic phrase_`, `__bold__`, `___both___`) on one line.
_MD_EMPHASIS_RE = re.compile(
    r"(?<![A-Za-z0-9_])(_{1,3})(?=[^\s_])(?:[^_\n]*?[^\s_])?\1(?![A-Za-z0-9_])"
)
# Alphanumeric chains joined by single underscores with optional horizontal spaces.
_SPACED_UNDERSCORE_CHAIN_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z0-9]+(?:[ \t]*(?<!_)_(?!_)[ \t]*[A-Za-z0-9]+)+(?![A-Za-z0-9_])"
)
_UNDERSCORE_SEP_RE = re.compile(r"([ \t]*_[ \t]*)")
# Spaced double-colon identifiers (`ERR :: 1010`, `pkg :: sub :: Item`).
_SPACED_COLON_RE = re.compile(
    r"(?<![A-Za-z0-9_:])([A-Za-z][A-Za-z0-9_]{1,24})"
    r"((?:[ \t]*(?<!:)::(?!:)[ \t]*[A-Za-z0-9_.*-]+)+)"
)
_COLON_SEP_RE = re.compile(r"[ \t]*::[ \t]*")

_NON_CONFIG_SUFFIXES = (
    ".com", ".org", ".net", ".io", ".gov", ".edu", ".html", ".htm",
    ".pdf", ".docx", ".xlsx", ".pptx", ".json", ".jsonl", ".yaml", ".yml",
    ".xml", ".csv", ".txt", ".md", ".py", ".js", ".ts", ".css", ".sql",
    ".sh", ".log", ".env", ".toml", ".ini", ".cfg", ".conf", ".lock",
    ".zip", ".tar", ".gz", ".jar", ".war", ".class", ".java",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg",
)

_UPPER_HEADING_STOPWORDS = frozenset({
    "ABSTRACT", "ADDITIONAL", "APPENDICES", "APPENDIX", "ARCHITECTURE", "BACKGROUND",
    "BEHAVIOR", "BEHAVIOUR", "CATALOGUE", "CHECKLIST", "COMMANDS", "COMMENTS",
    "COMPONENTS", "CONCLUSION", "CONDITIONS", "CONFIDENTIAL", "CONFIGURATION",
    "CONTENTS", "COPYRIGHT", "DEFAULTS", "DEFINITION", "DEFINITIONS", "DEPLOYMENT",
    "DESCRIPTION", "DETAILS", "DISCLAIMER", "DOCUMENT", "DOCUMENTATION", "DOCUMENTS",
    "ELEMENTS", "ENDPOINTS", "ENVIRONMENT", "EVALUATION", "EXAMPLES", "EXCEPTIONS",
    "FEATURES", "FUNCTIONAL", "GUIDANCE", "GUIDELINES", "HANDLING", "HISTORY",
    "IMPORTANT", "IMPLEMENTATION", "INFORMATION", "INSTRUCTIONS", "INTEGRATION",
    "INTERFACE", "INTERNAL", "INTRODUCTION", "LIMITATIONS", "MAINTENANCE", "MANAGEMENT",
    "METADATA", "MIGRATION", "MONITORING", "OPERATIONS", "OPTIONAL", "OVERVIEW",
    "PARAMETERS", "PERFORMANCE", "PERMISSIONS", "PREREQUISITES", "PROCEDURE",
    "PROCEDURES", "PROCESSING", "PROPERTIES", "REFERENCE", "REFERENCES", "REQUIRED",
    "REQUIREMENTS", "RESPONSE", "RESTRICTIONS", "SECURITY", "SETTINGS", "SOLUTION",
    "SPECIFICATION", "STANDARD", "STRATEGY", "STRUCTURE", "SUMMARY", "TEMPLATE",
    "TROUBLESHOOTING", "VALIDATION", "VERIFICATION", "WARNINGS", "WORKFLOW",
})

_TAIL_STOPWORDS = frozenset({
    "and", "the", "for", "with", "from", "that", "this", "not", "all", "any",
    "yes", "true", "false", "null", "none", "default", "value", "string",
})

# Patterns ordered from highest structural specificity to lowest; claimed spans prevent
# lower-specificity rules from emitting partial sub-tokens out of a composite identifier.
_EXACT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("double_colon", re.compile(
        r"(?<![A-Za-z0-9_:])[A-Za-z][A-Za-z0-9_]{1,24}(?:::[A-Za-z0-9_.*-]+)+"
        r"(?![A-Za-z0-9_:])"
    )),
    ("rest_path", re.compile(
        r"(?<![A-Za-z0-9_.:/-])/(?:[A-Za-z0-9_.-]+/){1,10}[A-Za-z0-9_.{}-]+"
        r"(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_-])"
    )),
    ("colon_hook", re.compile(
        r"(?<![A-Za-z0-9_:])[A-Za-z][A-Za-z0-9_.-]*(?:(?<!:):(?!:)[A-Za-z0-9_.-]+){2,}"
        r"(?![A-Za-z0-9_:])"
    )),
    ("colon_code", re.compile(
        r"(?<![A-Za-z0-9_:])[A-Z]{2,8}:\d{2,5}(?![A-Za-z0-9_:])"
    )),
    ("dotted_3plus", re.compile(
        r"(?<![A-Za-z0-9_./-])[A-Za-z][A-Za-z0-9_-]*(?:\.[A-Za-z0-9][A-Za-z0-9_-]*){2,}"
        r"(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_-])"
    )),
    ("dotted_2", re.compile(
        r"(?<![A-Za-z0-9_./-])[a-z][a-z0-9_-]{1,}\."
        r"(?:[a-z][A-Za-z0-9_-]{1,}|[A-Z][a-z0-9]+[A-Z][A-Za-z0-9_-]*|[A-Z][A-Z0-9_]{2,})"
        r"(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_-])"
    )),
    ("screaming_snake", re.compile(
        r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+(?![A-Za-z0-9_])"
    )),
    ("multi_underscore", re.compile(
        r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+){2,}(?![A-Za-z0-9_])"
    )),
    ("pascal_3plus", re.compile(
        r"(?<![A-Za-z0-9_])(?:[A-Z]{2,}(?=[A-Z][a-z])(?:[A-Z][a-z0-9]+){2,}|"
        r"(?:[A-Z][a-z0-9]+){3,})(?![A-Za-z0-9_])"
    )),
    ("camel_case", re.compile(
        r"(?<![A-Za-z0-9_.-])[a-z]{2,}[A-Z][A-Za-z0-9]+(?![A-Za-z0-9_])"
    )),
    ("long_all_caps", re.compile(
        r"(?<![A-Za-z0-9_-])[A-Z][A-Z0-9]{7,39}(?![A-Za-z0-9_-])"
    )),
)


def _is_upper_ident(segment: str) -> bool:
    return len(segment) >= 2 and any(ch.isalpha() for ch in segment) and segment == segment.upper()


def _is_ident_right(segment: str) -> bool:
    return bool(segment) and (segment.isdigit() or any(ch.isupper() for ch in segment))


def _is_identifier_segment(segment: str) -> bool:
    inner_capital = any(ch.isupper() for ch in segment[1:]) and any(ch.islower() for ch in segment)
    return (
        _is_upper_ident(segment)
        or inner_capital
        or "_" in segment
        or any(ch.isdigit() for ch in segment)
    )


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
        match.string[start - 2].isalnum() or match.string[start - 2] == "_"
    )
    named = [_is_identifier_segment(segment) for segment in segments]
    named[0] = named[0] or dotted

    def joined(index: int) -> bool:
        return (index > 0 and collapse[index - 1]) or (index < len(seps) and collapse[index])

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
    if len(names) == 2 and not (
        _is_identifier_segment(names[0]) and _is_identifier_segment(names[1])
    ):
        return match.group(0)
    return match.group(1) + _COLON_SEP_RE.sub("::", tail)


def normalize_spaced_identifiers(text: str) -> str:
    """Repair PDF-export spaces around `_` and `::` in technical identifiers."""
    if not text or ("_" not in text and "::" not in text):
        return text or ""
    lines: list[str] = []
    for line in text.split("\n"):
        if "_" in line:
            line = _normalize_spaced_underscores_line(line)
        if "::" in line:
            line = _SPACED_COLON_RE.sub(_repair_spaced_colons, line)
        lines.append(line)
    return "\n".join(lines)


def normalize_identifier(token: str) -> str:
    """Canonical lookup form for one exact identifier token."""
    cleaned = normalize_spaced_identifiers(token.strip()).rstrip(".,;:!?)")
    return cleaned.casefold()


def _accept_tracked(text: str) -> str:
    return _INSERTED.sub(r"\1", _DELETED.sub("", text))


def _validate_match(kind: str, raw: str) -> list[str]:
    """Validate one regex match and return normalized exact token(s) to emit."""
    token = raw.rstrip(".,;:!?)")
    if not _MIN_TOKEN_LEN <= len(token) <= _MAX_TOKEN_LEN:
        return []
    low = token.casefold()
    if _ROW_TOKEN.fullmatch(token) or low in ("front-matter", "redacted", "masked"):
        return []

    if kind == "double_colon":
        parts = token.split("::")
        if len(parts) < 2 or any(not part for part in parts):
            return []
        return [low]

    if kind == "rest_path":
        if "//" in token or low.endswith(_NON_CONFIG_SUFFIXES):
            return []
        segments = [seg for seg in token.split("/") if seg]
        if len(segments) < 2 or not any(any(ch.isalpha() for ch in seg) for seg in segments):
            return []
        if any(seg.startswith(".") for seg in segments):
            return []
        return [low]

    if kind == "colon_hook":
        parts = token.split(":")
        if len(parts) < 3 or any(not part for part in parts):
            return []
        if all(part.isdigit() for part in parts):
            return []
        out = [low]
        tail = parts[-1].strip()
        tail_low = tail.casefold()
        if (
            len(tail) >= 3
            and any(ch.isalpha() for ch in tail)
            and tail_low not in _TAIL_STOPWORDS
            and tail_low != low
        ):
            out.append(tail_low)
        return out

    if kind in ("dotted_3plus", "dotted_2"):
        if low.endswith(_NON_CONFIG_SUFFIXES):
            return []
        segments = token.split(".")
        if any(not seg for seg in segments):
            return []
        if kind == "dotted_3plus" and all(seg.isdigit() for seg in segments[1:]):
            return []
        return [low]

    if kind == "screaming_snake":
        if sum(1 for ch in token if ch.isalpha()) < 2:
            return []
        return [low]

    if kind == "multi_underscore":
        if len(token) < 5 or sum(1 for ch in token if ch.isalpha()) < 2:
            return []
        return [low]

    if kind == "long_all_caps":
        if token in _UPPER_HEADING_STOPWORDS:
            return []
        if sum(1 for ch in token if ch.isupper()) < 6:
            return []
        return [low]

    return [low]


def _scan_line(line: str, found: set[str]) -> None:
    """Scan one cleaned line, claiming higher-specificity spans before lower ones."""
    cleaned = normalize_spaced_identifiers(_URL_ORIGIN.sub(" ", line))
    claimed: list[tuple[int, int]] = []
    for kind, pattern in _EXACT_PATTERNS:
        for match in pattern.finditer(cleaned):
            start, end = match.span()
            if any(start < c_end and end > c_start for c_start, c_end in claimed):
                continue
            emitted = _validate_match(kind, match.group())
            if not emitted:
                continue
            claimed.append((start, end))
            found.update(emitted)


def extract_exact_identifiers(
    text: str | None,
    *,
    strip_front_matter: bool = False,
    skip_figure_ocr: bool = False,
) -> frozenset[str]:
    """Extract normalized exact technical identifiers from `text`.

    When `strip_front_matter=True`, strips leading YAML frontmatter, Markdown `{#anchor}`
    syntax, and table row-id prefixes so metadata never leaks as identifiers. Tracked-change
    deletions (`{--...--}`) are removed and insertions (`{++...++}`) are unwrapped.
    """
    if not text:
        return frozenset()
    body = strip_frontmatter(text) if strip_front_matter else text
    body = _accept_tracked(body)
    found: set[str] = set()
    for raw_line in body.splitlines():
        if skip_figure_ocr and raw_line.lstrip().startswith(_FIGURE_OCR_PREFIXES):
            continue
        line = _MARKDOWN_ANCHOR.sub("", raw_line)
        line = _MD_ROW_ID.sub("|", line)
        if not line.strip():
            continue
        _scan_line(line, found)
    return frozenset(found)


def extract_table_row_identifiers(rows: Sequence[Mapping[str, Any]] | None) -> frozenset[str]:
    """Extract normalized exact identifiers from full, untruncated `rows.jsonl` rows."""
    if not rows:
        return frozenset()
    found: set[str] = set()
    for row in rows:
        fields = row.get("fields")
        if not isinstance(fields, Mapping):
            continue
        for key, value in fields.items():
            if key is not None:
                key_text = _accept_tracked(str(key))
                if key_text.strip():
                    _scan_line(key_text, found)
            if value is not None:
                val_text = _accept_tracked(str(value))
                if val_text.strip():
                    for line in val_text.splitlines():
                        if line.strip():
                            _scan_line(line, found)
    return frozenset(found)


class ExactIdentifierIndex:
    """Lightweight in-memory inverted index mapping normalized exact identifiers to doc ids."""

    def __init__(self) -> None:
        self._postings: dict[str, set[str]] = {}
        self._doc_tokens: dict[str, set[str]] = {}

    @property
    def doc_count(self) -> int:
        return len(self._doc_tokens)

    @property
    def token_count(self) -> int:
        return len(self._postings)

    def add(self, doc_id: str, identifiers: Iterable[str]) -> None:
        """Register pre-extracted or raw exact identifiers for `doc_id`."""
        bucket = self._doc_tokens.setdefault(doc_id, set())
        for raw in identifiers:
            tok = normalize_identifier(raw)
            if not tok:
                continue
            bucket.add(tok)
            self._postings.setdefault(tok, set()).add(doc_id)

    def add_text(
        self,
        doc_id: str,
        text: str | None,
        *,
        strip_front_matter: bool = False,
        skip_figure_ocr: bool = False,
    ) -> frozenset[str]:
        """Extract exact identifiers from `text`, register them for `doc_id`, and return them."""
        ids = extract_exact_identifiers(
            text, strip_front_matter=strip_front_matter, skip_figure_ocr=skip_figure_ocr
        )
        self.add(doc_id, ids)
        return ids

    def lookup(self, identifier: str) -> frozenset[str]:
        """Return owning doc ids matching `identifier` by strict normalized token equality."""
        tok = normalize_identifier(identifier)
        if not tok:
            return frozenset()
        return frozenset(self._postings.get(tok, ()))

    def identifiers_for(self, doc_id: str) -> frozenset[str]:
        return frozenset(self._doc_tokens.get(doc_id, ()))

    def doc_freq(self, identifier: str) -> int:
        tok = normalize_identifier(identifier)
        return len(self._postings.get(tok, ()))

    def idf(self, identifier: str) -> float:
        total = max(1, self.doc_count)
        df = self.doc_freq(identifier)
        return math.log((1.0 + total) / (1.0 + df)) + 1.0

    def query(self, query_text: str) -> dict[str, frozenset[str]]:
        """Extract exact identifiers from `query_text` and return `{doc_id: matched_tokens}`."""
        wanted = extract_exact_identifiers(query_text)
        if not wanted:
            return {}
        matches: dict[str, set[str]] = {}
        for tok in wanted:
            for doc_id in self._postings.get(tok, ()):
                matches.setdefault(doc_id, set()).add(tok)
        return {doc_id: frozenset(toks) for doc_id, toks in matches.items()}
