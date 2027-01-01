"""The records that hive-ingest writes, read from a corpus: ids, client scope, elements and what a
newer version changed.

One reader for both users of a record: `get_record` and `find_records` of hive-serve, and the
citation lint (`hive cards citation-lint`). Neither calls a model.

A records root is a folder that holds the records of one product or one client in this layout:

    documents/<name>/<version>/            record.yaml, text.md, rows.jsonl, ledger.jsonl
    mappings/<name>/<version>/             record.yaml, rows.jsonl, ledger.jsonl
    tables/<name>/<version>/               record.yaml, rows.jsonl, ledger.jsonl
    diagrams/<name>@<version>.yaml

Shared roots are `<RECORDS_DIR>/<folder>/`. The root of a client is `<CLIENTS_DIR>/<client>/`, and
only a reader in the context of that client sees it. Scope comes from the folder, never from the
namespace of an id.

Ids are `[<namespace>/]<doc|mapping|table|diagram>/<name>@<version>[#<element>]`.
"""
from __future__ import annotations

import glob
import json
import re
from collections import Counter
from collections.abc import Hashable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any, Protocol

import yaml

from hive.core.corpus import within

DOC, MAPPING, TABLE, DIAGRAM = "doc", "mapping", "table", "diagram"
KINDS = {DOC: "documents", MAPPING: "mappings", TABLE: "tables", DIAGRAM: "diagrams"}
RECORD, TEXT, ROWS, LEDGER = "record.yaml", "text.md", "rows.jsonl", "ledger.jsonl"
FRONT_MATTER = "front-matter"
# Document records with fewer frontmatter-stripped body bytes are treated as stubs/index pages.
MIN_SUBSTANTIVE_DOC_BYTES = 400

# libyaml reads a few thousand record headers in a moment; the pure parser does not.
_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

_PART = r"[^/@#\s]+"
_ID = re.compile(
    rf"(?P<record>(?:{_PART}/)*(?P<kind>doc|mapping|table|diagram)/(?P<name>{_PART}))"
    rf"@(?P<version>{_PART})(?:#(?P<anchor>\S+))?")
# `v1`, `v1.2`, and `v1.2~0a1b2c3d` for one of two files that state the same version.
_NUMBERED = re.compile(r"v(\d+(?:\.\d+)*)(?:~[0-9a-f]+)?")
_CLIENT = re.compile(r"[^/\\.\x00][^/\\\x00]*")
_HEADING = re.compile(r"#{1,6} .*\{#(?P<anchor>[^{}\s]+)\}\s*")
_TABLE_TITLE = re.compile(r"Table (t\d+) \{#\1\}(.*)")
_ROW_LINE = re.compile(r"\| (?:row|t\d+\.r\d+) (?=\|)")
_FIGURE_LINE = re.compile(r"\[\[figure (fig\d+)\]\]")
_DIAGRAM_LINE = re.compile(r"(Diagram: [^\s@]+)@\S+")
_LIST_NUMBER = re.compile(r"^(\s*)\d+[.)] ")
_ROW_ANCHOR = re.compile(r"(t\d+)\.r0")
_YAML_FRONTMATTER = re.compile(
    r"\A\ufeff?---[ \t]*\r?\n(?:.*?\r?\n)?---[ \t]*(?:\r?\n|\Z)\r?\n?", re.DOTALL
)
_DELETED = re.compile(r"\{--.*?--\}", re.DOTALL)
_INSERTED = re.compile(r"\{\+\+(.*?)\+\+\}", re.DOTALL)
_MARKDOWN_ANCHOR = re.compile(r"\{#[^{}\s]+\}")
_MD_ROW_ID = re.compile(r"^\|\s*(?:row|t\d+\.r\d+)\s*(?=\|)")
_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S+")
_SPACED_UNDERSCORE_L = re.compile(r"(?<=[A-Za-z0-9])[ \t]+_[ \t]*(?=[A-Za-z0-9])")
_SPACED_UNDERSCORE_R = re.compile(r"(?<=[A-Za-z0-9])[ \t]*_[ \t]+(?=[A-Za-z0-9])")
_SPACED_UNDERSCORE_UPPER_L = re.compile(r"(?<=[A-Z0-9])\s+_\s*(?=[A-Za-z0-9])")
_SPACED_UNDERSCORE_UPPER_R = re.compile(r"(?<=[A-Za-z0-9])\s*_\s+(?=[A-Z0-9])")
_SPACED_DOUBLE_COLON = re.compile(r"(?<=[A-Za-z0-9])\s*::\s*(?=[A-Za-z0-9])")
_INLINE_CODE_SPAN = re.compile(r"`[^`\n]+`")
_MD_EMPHASIS_SPAN = re.compile(
    r"(?<![A-Za-z0-9_])_(?:[^ \t\n_`|]|[^ \t\n_`|][^\n_`|]*?[^ \t\n_`|])_(?![A-Za-z0-9_])"
)
_ROW_TOKEN = re.compile(r"^t\d+\.r\d+$", re.IGNORECASE)
_FIGURE_OCR_PREFIXES = ("[[figure ", "Text in the picture:", "Diagram:")
_NON_CONFIG_SUFFIXES = (
    ".com", ".org", ".net", ".io", ".gov", ".edu", ".html", ".htm",
    ".pdf", ".docx", ".xlsx", ".pptx", ".json", ".yaml", ".yml",
    ".xml", ".csv", ".txt", ".md", ".png", ".jpg", ".jpeg", ".gif",
    ".webp", ".svg",
)
_UPPER_HEADING_STOPWORDS = frozenset({
    "ADDITIONAL", "APPENDICES", "BACKGROUND", "CONCLUSION", "CONDITIONS",
    "CONFIDENTIAL", "CONFIGURATION", "COPYRIGHT", "DEFINITION", "DEFINITIONS",
    "DESCRIPTION", "DISCLAIMER", "DOCUMENTATION", "ENVIRONMENT", "EVALUATION",
    "EXCEPTIONS", "IMPLEMENTATION", "INFORMATION", "INSTRUCTIONS", "INTRODUCTION",
    "LIMITATIONS", "MAINTENANCE", "MANAGEMENT", "OPERATIONS", "PARAMETERS",
    "PERFORMANCE", "PERMISSIONS", "PREREQUISITES", "PROCEDURES", "PROCESSING",
    "REFERENCES", "REQUIREMENTS", "RESTRICTIONS", "SPECIFICATION", "TROUBLESHOOTING",
})
_ANCHOR_PATTERNS: tuple[tuple[int, str, re.Pattern[str]], ...] = (
    (4, "double_colon", re.compile(
        r"(?<![A-Za-z0-9_:])[A-Za-z][A-Za-z0-9_]{1,20}::[A-Za-z0-9_.*-]{1,40}(?![A-Za-z0-9_:])"
    )),
    (4, "path", re.compile(
        r"(?<![A-Za-z0-9_.:/-])/(?:[A-Za-z0-9_.-]+/){1,8}[A-Za-z0-9_.{}-]+"
    )),
    (4, "dotted", re.compile(
        r"(?<![A-Za-z0-9_./-])[a-z][A-Za-z0-9_-]*(?:\.[A-Za-z][A-Za-z0-9_-]*){2,}"
        r"(?![A-Za-z0-9_./-])"
    )),
    (4, "dotted_camel", re.compile(
        r"(?<![A-Za-z0-9_./-])[a-z][a-z0-9_-]*\.[a-z]+[A-Z][A-Za-z0-9_]*(?![A-Za-z0-9_./-])"
    )),
    (3, "colon_code", re.compile(
        r"(?<![A-Za-z0-9_:])[A-Z]{2,8}:\d{2,6}(?![A-Za-z0-9_:])"
    )),
    (3, "screaming_snake", re.compile(
        r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+(?![A-Za-z0-9_])"
    )),
    (3, "multi_underscore", re.compile(
        r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+){2,}(?![A-Za-z0-9_])"
    )),
    (2, "camel", re.compile(
        r"(?<![A-Za-z0-9_])[a-z]{2,}[A-Z][A-Za-z0-9]{2,}(?![A-Za-z0-9_])"
    )),
    (2, "pascal", re.compile(
        r"(?<![A-Za-z0-9_])(?:[A-Z][a-z0-9]+){3,}(?![A-Za-z0-9_])"
    )),
    (2, "all_caps", re.compile(
        r"(?<![A-Za-z0-9_-])[A-Z]{10,36}(?![A-Za-z0-9_-])"
    )),
)


def strip_frontmatter(text: str) -> str:
    """Return record markdown without its leading YAML frontmatter block."""
    match = _YAML_FRONTMATTER.match(text)
    return text[match.end():] if match is not None else text


def is_concept_card(front: Mapping[str, Any], client: str | None) -> bool:
    """Whether a card is a concept card: its `type`, or, with none, whether it is outside a client."""
    raw_type = front.get("type")
    if isinstance(raw_type, str) and raw_type.strip():
        return raw_type.strip().casefold() == "concept"
    return client is None


def doc_body_bytes(version: Version) -> int:
    """UTF-8 byte length of a document record's frontmatter-stripped body."""
    if version.kind != DOC:
        return 0
    header_bytes = version.header.get("text_bytes")
    if isinstance(header_bytes, int) and not isinstance(header_bytes, bool) and header_bytes >= 0:
        return header_bytes
    return len(version.body_text.encode("utf-8"))


def _repair_spaced_underscores(text: str, protect_emphasis: bool) -> str:
    prev = ""
    while text != prev:
        prev = text
        text = _SPACED_UNDERSCORE_UPPER_L.sub("_", text)
        text = _SPACED_UNDERSCORE_UPPER_R.sub("_", text)
    if not protect_emphasis:
        prev = ""
        while text != prev:
            prev = text
            text = _SPACED_UNDERSCORE_L.sub("_", text)
            text = _SPACED_UNDERSCORE_R.sub("_", text)
        return text
    prev = ""
    while text != prev:
        prev = text
        text = _sub_outside_emphasis(_SPACED_UNDERSCORE_L, text)
        text = _sub_outside_emphasis(_SPACED_UNDERSCORE_R, text)
    return text


def _sub_outside_emphasis(pattern: re.Pattern[str], text: str) -> str:
    delimiters: set[int] = set()
    for emph in _MD_EMPHASIS_SPAN.finditer(text):
        delimiters.update((emph.start(), emph.end() - 1))

    def _repair(match: re.Match[str]) -> str:
        underscore = match.start() + match.group().index("_")
        return match.group() if underscore in delimiters else "_"

    return pattern.sub(_repair, text)


def _normalize_spaced_identifiers(text: str) -> str:
    """Repair PDF-export spaces inserted around `_` and `::` in technical identifiers."""
    if "_" in text:
        parts: list[str] = []
        pos = 0
        for code_match in _INLINE_CODE_SPAN.finditer(text):
            before = text[pos : code_match.start()]
            if before:
                parts.append(_repair_spaced_underscores(before, protect_emphasis=True))
            parts.append(_repair_spaced_underscores(code_match.group(), protect_emphasis=False))
            pos = code_match.end()
        tail = text[pos:]
        if tail:
            parts.append(_repair_spaced_underscores(tail, protect_emphasis=True))
        text = "".join(parts)
    if "::" in text:
        text = _SPACED_DOUBLE_COLON.sub("::", text)
    return text


def _accept_tracked(text: str) -> str:
    return _INSERTED.sub(r"\1", _DELETED.sub("", text))


def _clean_anchor_candidate(kind: str, raw: str) -> str | None:
    token = raw.rstrip(".,;:!?)")
    if not 4 <= len(token) <= 64:
        return None
    low = token.lower()
    if _ROW_TOKEN.fullmatch(token) or low in ("front-matter", "redacted", "masked"):
        return None
    if kind == "path":
        if "//" in token or low.endswith(_NON_CONFIG_SUFFIXES):
            return None
        segments = [seg for seg in token.split("/") if seg]
        if len(segments) < 2 or not any(any(ch.isalpha() for ch in seg) for seg in segments):
            return None
        if any(seg.startswith(".") for seg in segments):
            return None
    elif kind in ("dotted", "dotted_camel"):
        if low.endswith(_NON_CONFIG_SUFFIXES):
            return None
    elif kind == "all_caps" and token in _UPPER_HEADING_STOPWORDS:
        return None
    return token


def _scan_anchor_chunk(chunk: str, *, boost: int, stats: dict[str, list[Any]]) -> None:
    """Scan one cleaned text chunk, claiming higher-specificity spans first."""
    cleaned = _normalize_spaced_identifiers(_URL.sub(" ", chunk))
    claimed: list[tuple[int, int]] = []
    for weight, kind, pattern in _ANCHOR_PATTERNS:
        for match in pattern.finditer(cleaned):
            start, end = match.span()
            if any(start < c_end and end > c_start for c_start, c_end in claimed):
                continue
            token = _clean_anchor_candidate(kind, match.group())
            if token is None:
                continue
            claimed.append((start, end))
            key = token.casefold()
            entry = stats.get(key)
            if entry is None:
                # [canonical_token, count, best_weight, first_order, case_counts]
                stats[key] = [token, 1, weight + boost, len(stats), Counter({token: 1})]
            else:
                entry[1] += 1
                entry[2] = max(entry[2], weight + boost)
                entry[4][token] += 1
                entry[0] = entry[4].most_common(1)[0][0]


def extract_record_anchors(
    body_text: str,
    rows: Sequence[Mapping[str, Any]] | None = None,
    *,
    max_anchors: int = 8,
) -> list[str]:
    """Extract up to `max_anchors` normalized technical anchors from a document record.

    Always strips leading YAML frontmatter, markdown `{#anchor}` attributes, deleted tracked
    changes, and raw figure OCR lines (`[[figure ...]]`, `Text in the picture:`, `Diagram:`) so
    extraction metadata and uncorroborated OCR noise never leak as document anchors.
    """
    if max_anchors <= 0:
        return []
    body = _accept_tracked(strip_frontmatter(body_text))
    stats: dict[str, list[Any]] = {}
    for raw_line in body.splitlines():
        stripped = raw_line.lstrip()
        if stripped.startswith(_FIGURE_OCR_PREFIXES):
            continue
        line = _MARKDOWN_ANCHOR.sub("", raw_line)
        line = _MD_ROW_ID.sub("|", line)
        if not line.strip():
            continue
        _scan_anchor_chunk(line, boost=0, stats=stats)
    if rows:
        for row in rows:
            fields = row.get("fields")
            if not isinstance(fields, Mapping):
                continue
            for value in fields.values():
                if value is None:
                    continue
                cell = _accept_tracked(str(value))
                if cell.strip():
                    _scan_anchor_chunk(cell, boost=1, stats=stats)
    ranked = sorted(
        stats.values(),
        key=lambda item: (-(item[2] * 10 + min(item[1], 5)), item[3]),
    )
    return [str(item[0]) for item in ranked[:max_anchors]]


class RecordError(ValueError):
    """A record on disk cannot be read as hive-ingest writes it."""


class Unresolved(LookupError):
    """A record id names nothing that this context holds. The message says why."""


@dataclass(frozen=True)
class RecordId:
    record: str
    kind: str
    name: str
    version: str
    anchor: str | None = None

    @property
    def cite(self) -> str:
        return f"{self.record}@{self.version}"

    def __str__(self) -> str:
        return self.cite if self.anchor is None else f"{self.cite}#{self.anchor}"


def parse_id(text: str) -> RecordId | None:
    """The parts of a record id, or None for a text that is not one."""
    found = _ID.fullmatch(text)
    if found is None:
        return None
    return RecordId(found["record"], found["kind"], found["name"], found["version"],
                    found["anchor"])


def ids_in(text: str) -> list[str]:
    """What reads like a record id anywhere in `text`. A URL is not one."""
    return [found.group() for word in text.split() if "://" not in word
            if (found := _ID.search(word))]


# -- roots and locations ----------------------------------------------------------------------

@dataclass(frozen=True)
class Root:
    path: Path
    # None for a shared root.
    client: str | None


def _setting_path(value: object) -> Path | None:
    """The path that a setting names, or None when it is empty. Empty is off: `Path("")` is
    the working directory, which nobody set."""
    given = "" if value is None else str(value).strip()
    return Path(given).expanduser() if given else None


def _setting_dir(value: object, setting: str) -> Path | None:
    """The directory that a setting names, or None when it is empty. Any other value that is not
    a directory is refused."""
    path = _setting_path(value)
    if path is None:
        return None
    if not path.is_dir():
        raise ValueError(f"{setting} must name an existing directory or be empty")
    return path.resolve()


def _own_folder(parent: Path, name: str) -> Path | None:
    """The folder `name` of `parent`, if it is a folder of its own and not a link elsewhere."""
    folder = parent / name
    return folder if folder.is_dir() and folder.resolve() == folder else None


def record_roots(records_dir: object = "", clients_dir: object = "",
                 client: str | None = None) -> list[Root]:
    """The records roots that one reading context sees: the shared ones, and the one of `client`."""
    roots: list[Root] = []
    shared = _setting_dir(records_dir, "RECORDS_DIR")
    if shared is not None:
        for entry in sorted(shared.iterdir()):
            folder = None if entry.name.startswith(".") else _own_folder(shared, entry.name)
            if folder is not None and any((folder / d).is_dir() for d in KINDS.values()):
                roots.append(Root(folder, None))
    if client is not None:
        # As for memory cards, a CLIENTS_DIR that names no directory holds nothing of a client. A
        # read does not refuse it, so shared records stay readable; `hive serve` refuses it at
        # startup.
        clients = _setting_path(clients_dir)
        if clients is not None and clients.is_dir() and _CLIENT.fullmatch(client):
            folder = _own_folder(clients.resolve(), client)
            if folder is not None:
                roots.append(Root(folder, client))
    return roots


def require_shared_records(records_dir: object, setting: str = "RECORDS_DIR") -> None:
    """Refuse at startup a shared records setting that holds no record. Empty is off."""
    if _setting_dir(records_dir, setting) is not None and not any(
            next(locations(root), None) for root in record_roots(records_dir)):
        raise ValueError(f"{setting}={records_dir} holds no record. Name the directory that holds "
                         f"<product>/{'|'.join(KINDS.values())}/ folders, or leave it empty")


@dataclass(frozen=True)
class Location:
    root: Root
    kind: str
    name: str
    version: str
    # The record.yaml of the record, or the file of a diagram record.
    path: Path

    def files(self) -> list[Path]:
        """The files that hold the record."""
        if self.kind == DIAGRAM:
            return [self.path]
        names = (RECORD, TEXT, ROWS, LEDGER) if self.kind == DOC else (RECORD, ROWS, LEDGER)
        return [self.path.with_name(name) for name in names]


def locations(root: Root, kind: str | None = None, name: str | None = None) -> Iterator[Location]:
    """The records under one root, of one kind or name if asked. A record that is being written,
    and a file that leads out of the root, are not records of it."""
    if name is not None and (name.startswith(".") or "/" in name):
        return
    wanted = "*" if name is None else glob.escape(name)
    for each in KINDS if kind is None else (kind,):
        base = root.path / KINDS[each]
        if each == DIAGRAM:
            found = [(path, *path.name[: -len(".yaml")].rpartition("@")[::2])
                     for path in sorted(base.glob(f"{wanted}@*.yaml"))]
        else:
            found = [(path, path.parent.parent.name, path.parent.name)
                     for path in sorted(base.glob(f"{wanted}/*/{RECORD}"))]
        for path, record_name, version in found:
            if record_name.startswith(".") or version.startswith("."):
                continue
            if within(path, root.path):
                yield Location(root, each, record_name, version, path)


# -- elements ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class Element:
    # `record`, `section`, `table`, `column row`, `row`, `figure`, `change`, `sheet`,
    # `sheet row`, `note`, `node`, `edge`, `label` or `diagram row`.
    type: str
    anchor: str | None
    data: dict[str, Any]


def _same(text: object) -> str:
    """A text as two versions are compared: white space does not count, and neither does where a
    reader cut one tracked change into two."""
    return " ".join(str(text).replace("++}{++", "").replace("--}{--", "").split())


def _cells(fields: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """The filled cells of a row, whatever the order of the columns."""
    return tuple(sorted((_same(k), _same(v)) for k, v in fields.items() if _same(v)))


class Version:
    """One version of one record, read from disk when asked."""

    def __init__(self, location: Location):
        self.location = location
        self.kind, self.version = location.kind, location.version
        self.client = location.root.client

    def __repr__(self) -> str:
        return f"Version({str(self.location.path)!r})"

    def _broken(self, file: Path, why: object) -> RecordError:
        return RecordError(f"{file} cannot be read as a record: {why}")

    def _read(self, file: Path) -> str:
        try:
            return file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise self._broken(file, type(error).__name__) from error

    def _lines(self, name: str) -> list[dict[str, Any]]:
        file = self.location.path.with_name(name)
        try:
            # Only a newline ends a line: a value may hold a line separator of its own.
            with file.open(encoding="utf-8") as handle:
                lines = [json.loads(line) for line in handle if line.strip()]
        except (OSError, ValueError) as error:
            raise self._broken(file, type(error).__name__) from error
        if not all(isinstance(line, dict) and "id" in line for line in lines):
            raise self._broken(file, "a line is not an object with an id")
        return lines

    @cached_property
    def header(self) -> dict[str, Any]:
        path = self.location.path
        try:
            header = yaml.load(self._read(path), Loader=_LOADER)
        except yaml.YAMLError as error:
            raise self._broken(path, type(error).__name__) from error
        if not isinstance(header, dict):
            raise self._broken(path, "it holds no mapping")
        found = parse_id(str(header.get("cite", "")))
        if (found is None or found.anchor is not None or found.record != header.get("id")
                or (found.kind, found.name, found.version)
                != (self.kind, self.location.name, self.version)):
            raise self._broken(path, f"it names the record {header.get('cite')!r}, which is not "
                                     f"the record of its place")
        return header

    @property
    def record(self) -> str:
        return str(self.header["id"])

    @property
    def cite(self) -> str:
        return str(self.header["cite"])

    def listed(self, key: str) -> list[dict[str, Any]]:
        """A list of the header, such as `sections`, `sheets` or `edges`."""
        value = self.header.get(key) or []
        if not (isinstance(value, list)
                and all(isinstance(item, dict) and "id" in item for item in value)):
            raise self._broken(self.location.path, f"{key!r} is not a list of entries with ids")
        return value

    def _anchored(self, key: str, anchor: str) -> dict[str, Any] | None:
        return next((item for item in self.listed(key) if str(item["id"]) == anchor), None)

    @cached_property
    def rows(self) -> list[dict[str, Any]]:
        return [] if self.kind == DIAGRAM else self._lines(ROWS)

    @cached_property
    def ledger(self) -> list[dict[str, Any]]:
        return [] if self.kind == DIAGRAM else self._lines(LEDGER)

    def anchor_of(self, entry: dict[str, Any]) -> str:
        return str(entry["id"]).removeprefix(f"{self.cite}#")

    def _row(self, anchor: str) -> dict[str, Any] | None:
        wanted = f"{self.cite}#{anchor}"
        return next((row for row in self.rows if row["id"] == wanted), None)

    # -- the text of a document ---------------------------------------------------------------

    @cached_property
    def body_text(self) -> str:
        """The document text without its leading YAML frontmatter."""
        if self.kind != DOC:
            return ""
        return strip_frontmatter(self._read(self.location.path.with_name(TEXT)))

    @cached_property
    def _segments(self) -> dict[str, list[str]]:
        """{section anchor: the lines from its heading to the next heading}, of the sections that
        the text holds. `front-matter` is what stands before the first heading."""
        text = self.body_text
        known = {str(section["id"]) for section in self.listed("sections")}
        segments: dict[str, list[str]] = {}
        current = segments.setdefault(FRONT_MATTER, [])
        for line in text.split("\n"):
            heading = _HEADING.fullmatch(line)
            if heading and heading["anchor"] in known and heading["anchor"] not in segments:
                current = segments.setdefault(heading["anchor"], [])
            current.append(line)
        if not any(line.strip() for line in segments[FRONT_MATTER]):
            del segments[FRONT_MATTER]
        return segments

    def subsections(self, anchor: str) -> list[dict[str, Any]]:
        """The sections under a section, in reading order."""
        inside, found = {anchor}, []
        for section in self.listed("sections"):
            if section.get("parent") in inside:
                inside.add(str(section["id"]))
                found.append(section)
        return found

    def _under(self, anchor: str, subsections: bool) -> list[str]:
        below = [str(s["id"]) for s in self.subsections(anchor)] if subsections else []
        return [a for a in (anchor, *below) if a in self._segments]

    def section_text(self, anchor: str, subsections: bool = True) -> str:
        """A section as `text.md` shows it, with the sections under it."""
        parts = ("\n".join(self._segments[a]).strip("\n") for a in self._under(anchor, subsections))
        return "\n\n".join(part for part in parts if part)

    def section_title(self, anchor: object) -> str:
        section = self._anchored("sections", str(anchor))
        return str(section.get("title", "")) if section else ""

    @cached_property
    def _figure_images(self) -> dict[str, str]:
        return {str(f["id"]): str((f.get("image") or {}).get("sha256", ""))
                for f in self.listed("figures")}

    def _compared_lines(self, lines: list[str]) -> tuple[str, ...]:
        """The lines under a heading, without the numbers that move when something is added
        elsewhere: those of tables, rows, figures and list items."""
        found = []
        for line in lines:
            if table := _TABLE_TITLE.fullmatch(line):
                line = f"Table{table[2]}"
            elif row := _ROW_LINE.match(line):
                line = line[row.end():]
            elif figure := _FIGURE_LINE.fullmatch(line):
                line = f"figure {self._figure_images.get(figure[1], '')}"
            elif diagram := _DIAGRAM_LINE.fullmatch(line):
                line = diagram[1]
            else:
                line = _LIST_NUMBER.sub(r"\1- ", line)
            if line := _same(line):
                found.append(line)
        return tuple(found)

    def _compared_segment(self, anchor: str) -> tuple[str, tuple[str, ...]]:
        lines = self._segments[anchor]
        if anchor == FRONT_MATTER:
            return "", self._compared_lines(lines)
        # The heading line shows the number of the section: its title is compared instead.
        return _same(self.section_title(anchor)), self._compared_lines(lines[1:])

    # -- resolution ---------------------------------------------------------------------------

    def element(self, anchor: str | None) -> Element:
        """The element that `anchor` names, or the whole record for None."""
        if anchor is None:
            return Element("record", None, self.header)
        found = (self._document_element(anchor) if self.kind == DOC
                 else self._diagram_element(anchor) if self.kind == DIAGRAM
                 else self._sheet_element(anchor))
        if found is not None:
            return found
        entry = next((e for e in self.ledger if e["id"] == f"{self.cite}#{anchor}"), None)
        if entry is None:
            raise Unresolved(f"the record {self.cite} has no element #{anchor}")
        if entry.get("state") != "recorded":
            raise Unresolved(
                f"the element #{anchor} of {self.cite} is {entry.get('state')}: "
                f"{entry.get('reason')}")
        raise Unresolved(f"#{anchor} of {self.cite} is a {entry.get('kind')}, which has no id "
                         f"of its own in the record: cite its section")

    def _document_element(self, anchor: str) -> Element | None:
        section = self._anchored("sections", anchor)
        if section is not None or (anchor == FRONT_MATTER and anchor in self._segments):
            if anchor not in self._segments:
                self._refuse_absent(anchor)
            return Element("section", anchor, section or {"id": anchor, "title": "", "level": 0})
        if table := self._anchored("tables", anchor):
            return Element("table", anchor, table)
        if column_row := _ROW_ANCHOR.fullmatch(anchor):
            table = self._anchored("tables", column_row[1])
            return Element("column row", anchor, table) if table else None
        if figure := self._anchored("figures", anchor):
            return Element("figure", anchor, figure)
        if row := self._row(anchor):
            return Element("row", anchor, row)
        change = next((e for e in self.ledger if e["id"] == f"{self.cite}#{anchor}"
                       and e.get("kind") == "tracked change" and e.get("state") == "recorded"), None)
        return Element("change", anchor, change) if change else None

    def _refuse_absent(self, anchor: str) -> None:
        entry = next((e for e in self.ledger if e["id"] == f"{self.cite}#{anchor}"), None)
        why = (f": {entry.get('state')}: {entry.get('reason')}"
               if entry and entry.get("state") != "recorded" else "")
        raise Unresolved(f"the section #{anchor} of {self.cite} is not in the text of the "
                         f"record{why}")

    def _sheet_element(self, anchor: str) -> Element | None:
        if sheet := self._anchored("sheets", anchor):
            return Element("sheet", anchor, sheet)
        if row := self._row(anchor):
            return Element("sheet row", anchor, row)
        wanted = f"{self.cite}#{anchor}"
        note = next((n for n in self.listed("notes") if n["id"] == wanted), None)
        return Element("note", anchor, note) if note else None

    def _diagram_element(self, anchor: str) -> Element | None:
        for key, kind in (("nodes", "node"), ("edges", "edge"), ("labels", "label"),
                          ("rows", "diagram row")):
            if item := self._anchored(key, anchor):
                return Element(kind, anchor, self.edge(item) if kind == "edge" else item)
        return None

    def edge(self, edge: dict[str, Any]) -> dict[str, Any]:
        """An edge with the labels of the nodes that it joins."""
        labels = {str(n["id"]): str(n.get("label", "")) for n in self.listed("nodes")}
        return {**edge, "from_label": labels.get(str(edge.get("from")), ""),
                "to_label": labels.get(str(edge.get("to")), "")}

    # -- comparison ---------------------------------------------------------------------------

    def elements(self, kind: str) -> Iterator[Element]:
        """Every element of one type."""
        if kind == "record":
            yield self.element(None)
        elif kind == "section":
            for anchor in self._segments:
                yield self._document_element(anchor)  # type: ignore[misc]
        elif kind in ("table", "column row", "figure"):
            suffix = ".r0" if kind == "column row" else ""
            for item in self.listed("figures" if kind == "figure" else "tables"):
                yield Element(kind, f"{item['id']}{suffix}", item)
        elif kind in ("row", "sheet row"):
            for row in self.rows:
                yield Element(kind, self.anchor_of(row), row)
        elif kind == "change":
            for entry in self.ledger:
                if entry.get("kind") == "tracked change" and entry.get("state") == "recorded":
                    yield Element(kind, self.anchor_of(entry), entry)
        elif kind == "sheet":
            for sheet in self.listed("sheets"):
                yield Element(kind, str(sheet["id"]), sheet)
        elif kind == "note":
            for note in self.listed("notes"):
                yield Element(kind, self.anchor_of(note), note)
        else:
            key = "rows" if kind == "diagram row" else f"{kind}s"
            for item in self.listed(key):
                yield Element(kind, str(item["id"]), self.edge(item) if kind == "edge" else item)

    @cached_property
    def _sheet_rows(self) -> dict[str, list[dict[str, Any]]]:
        """{sheet anchor: its rows}"""
        found: dict[str, list[dict[str, Any]]] = {}
        for row in self.rows:
            found.setdefault(self.anchor_of(row).rpartition(".r")[0], []).append(row)
        return found

    def rows_of_sheet(self, anchor: str) -> list[dict[str, Any]]:
        return self._sheet_rows.get(anchor, [])

    def rows_of_table(self, anchor: str) -> list[dict[str, Any]]:
        return [row for row in self.rows if row.get("table") == anchor]

    def signature(self, element: Element) -> Hashable:
        """What the element says, without its id: two versions that say it alike hold one
        signature. A row is compared in its section or its sheet, wherever it stands there."""
        data = element.data
        match element.type:
            case "section":
                return tuple(self._compared_segment(a)
                             for a in self._under(str(element.anchor), subsections=True))
            case "column row" | "table":
                columns = tuple(map(_same, data.get("columns") or ()))
                title = _same(self.section_title(data.get("section")))
                if element.type == "column row":
                    return title, columns
                rows = tuple(_cells(r.get("fields") or {})
                             for r in self.rows_of_table(str(data["id"])))
                return title, columns, rows
            case "row":
                return (_same(self.section_title(data.get("section"))),
                        _cells(data.get("fields") or {}))
            case "figure":
                return (_same(self.section_title(data.get("section"))),
                        self._figure_images.get(str(data["id"]), ""),
                        _same(data.get("caption") or ""),
                        tuple(map(_same, data.get("text") or ())))
            case "change":
                return (_same(self.section_title(data.get("section"))), data.get("change"),
                        _same(data.get("text") or ""), data.get("author"), str(data.get("date")))
            case "sheet":
                return (_same(data.get("name", "")),
                        tuple(self.signature(Element("sheet row", None, row))
                              for row in self.rows_of_sheet(str(element.anchor))))
            case "sheet row":
                comments = tuple((_same(c.get("column")), _same(c.get("text")))
                                 for c in data.get("comments") or ())
                return (self.anchor_of(data).rpartition(".r")[0],
                        _same(data.get("section") or ""), _cells(data.get("fields") or {}),
                        comments, _cells(data.get("links") or {}))
            case "note":
                return data.get("sheet"), data.get("kind"), _same(data.get("text") or "")
            case "node":
                return (_same(data.get("label", "")), tuple(map(_same, data.get("detail") or ())),
                        _rejected(data))
            case "edge":
                return (_same(data["from_label"]), _same(data["to_label"]),
                        _same(data.get("label", "")), data.get("arrow"),
                        tuple(map(_same, data.get("detail") or ())), _rejected(data))
            case "label":
                return _same(data.get("text", "")), data.get("role"), _rejected(data)
            case "diagram row":
                return tuple(map(_same, data.get("cells") or ())), _rejected(data)
            case _:
                return self._whole()

    def _whole(self) -> Hashable:
        """What the whole record says."""
        if self.kind == DOC:
            return tuple(self._compared_segment(a) for a in self._segments)
        if self.kind == DIAGRAM:
            return tuple(frozenset(self.signatures(kind).items())
                         for kind in ("node", "edge", "label", "diagram row"))
        return tuple(self.signature(sheet) for sheet in self.elements("sheet"))

    def signatures(self, kind: str) -> Counter[Hashable]:
        """The signatures of every element of one type, each with how often it occurs."""
        return Counter(self.signature(element) for element in self.elements(kind))


def _rejected(item: dict[str, Any]) -> bool:
    return (item.get("review") or {}).get("state") == "rejected"


# -- versions ---------------------------------------------------------------------------------

class Rankable(Protocol):
    """What orders a version among the versions of its record."""

    @property
    def version(self) -> str: ...

    @property
    def header(self) -> Mapping[str, Any]: ...


def _ranks(versions: Sequence[Rankable]) -> list[tuple]:
    """A key for each version of one record that sorts the newer one later. The numbers of the
    file names order them. If one version states no number, the time of extraction orders them
    all. Equal keys mean that the order is not known."""
    numbers = [_NUMBERED.fullmatch(v.version) for v in versions]
    if all(numbers):
        keys = []
        for number in numbers:
            parts = [int(part) for part in number[1].split(".")]  # type: ignore[index]
            while len(parts) > 1 and not parts[-1]:
                parts.pop()
            keys.append(tuple(parts))
        return keys
    times = [str(v.header.get("extracted") or "") for v in versions]
    return [(time,) for time in times] if all(times) else [()] * len(versions)


def in_order(versions: list[Version]) -> list[Version]:
    """The versions of one record, the newest last."""
    ranked = sorted(zip(_ranks(versions), versions, strict=True),
                    key=lambda pair: (pair[0], pair[1].version))
    return [version for _, version in ranked]


def newest[V: Rankable](versions: list[V]) -> list[V]:
    """The newest version of one record: several, if their order is not known."""
    ranks = _ranks(versions)
    return [v for v, rank in zip(versions, ranks, strict=True) if rank == max(ranks)]


class Library:
    """The records that one reading context sees."""

    def __init__(self, roots: list[Root]):
        self.roots = roots
        self._found: dict[tuple[str, str], list[Version]] = {}

    def versions(self, record_id: RecordId) -> list[Version]:
        """Every version of the record of an id, the newest last."""
        key = (record_id.kind, record_id.name)
        if key not in self._found:
            self._found[key] = [Version(location) for root in self.roots
                                for location in locations(root, *key)]
        return in_order([v for v in self._found[key] if v.record == record_id.record])

    def find(self, record_id: RecordId) -> Version:
        versions = self.versions(record_id)
        if not versions:
            raise Unresolved(f"there is no record {record_id.record}")
        found = [v for v in versions if v.version == record_id.version]
        if not found:
            held = ", ".join(dict.fromkeys(v.version for v in versions))
            raise Unresolved(f"the record {record_id.record} has no version {record_id.version}; "
                             f"it has {held}")
        if len(found) > 1:
            raise Unresolved(f"more than one record is {record_id.cite}")
        return found[0]

    def resolve(self, record_id: RecordId) -> tuple[Version, Element]:
        version = self.find(record_id)
        return version, version.element(record_id.anchor)

    def change(self, record_id: RecordId) -> str | None:
        """Why the cited element is no longer as its version says it, in the newest version of the
        record, or None. The same content in another place of its section or sheet is no change."""
        version, element = self.resolve(record_id)
        latest = newest(self.versions(record_id))
        signature = version.signature(element)
        count = version.signatures(element.type)[signature]
        differ = [v.version for v in latest
                  if v.version != version.version and v.signatures(element.type)[signature] < count]
        if not differ:
            return None
        noun = "record" if element.type == "record" else element.type
        names = ", ".join(differ)
        if any(v.version == version.version for v in latest):
            return (f"the cited {noun} differs in {names}, and the order of that version "
                    f"against {version.version} is not known")
        return f"the cited {noun} changed or is gone in {names}"
