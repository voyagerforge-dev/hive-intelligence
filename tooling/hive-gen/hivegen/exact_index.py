"""Deterministic exact-identifier extractor and in-memory inverted index.

Shared by `hive-gen` and `hive-serve` so concept-card retrieval (`find_concepts`) and
source-record retrieval (`find_records`) normalize, extract, and look up technical
identifiers with one pure-stdlib contract (zero ML dependencies, zero external state).

Key invariants:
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


def normalize_identifier(token: str) -> str:
    """Canonical lookup form for one exact identifier token."""
    return token.strip().rstrip(".,;:!?)").casefold()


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
    cleaned = _URL_ORIGIN.sub(" ", line)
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
