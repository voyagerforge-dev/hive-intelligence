"""The Notes draft boundary: parse Hive card files, never render untrusted HTML."""

import re
from dataclasses import dataclass
from datetime import date
from enum import StrEnum

import yaml
from yaml.tokens import AliasToken, AnchorToken, TagToken

MAX_CARD_CHARS = 64_000
PROJECT_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
CARD_ID = re.compile(r"[\w.-]+(?:/[\w.-]+)+")
ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
DRAFT_ID = re.compile(r"[a-f0-9]{32}")


class InvalidDraft(ValueError):
    """A malformed card submitted to Notes."""


class CardType(StrEnum):
    CONCEPT = "concept"
    CORRECTION = "correction"
    DBOBJECT = "dbobject"
    MEMORY = "memory"
    ISSUE = "issue"


class CardState(StrEnum):
    # Drafted in the conversation is not a stored state.
    NEEDS_REVIEW = "draft"
    CURRENT = "approved"
    REPLACED = "superseded"
    RETIRED = "retired"
    DECLINED = "declined"
    # A published change: its card files are in the version history.
    APPLIED = "applied"


STATE_LABELS = dict(zip(CardState, ("Needs review", "Current", "Replaced", "Retired", "Declined",
                                   "Applied")))


@dataclass(frozen=True)
class Draft:
    project: str
    proposed_type: CardType
    title: str
    summary: str
    topics: tuple[str, ...]
    since: date | None
    related: tuple[str, ...]
    replaces: str | None
    card: str


class _HeaderLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        # SafeLoader's default would silently choose the last of duplicate keys.
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in mapping:
                raise ValueError("Use unique text keys in the card header.")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


_HeaderLoader.yaml_implicit_resolvers = {
    key: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()}


def _text(value: object, field: str, maximum: int) -> str:
    if (not isinstance(value, str) or not value.strip() or not value.isprintable()
            or len(value) > maximum):
        raise ValueError(f"{field} must be a non-empty line of at most {maximum} characters.")
    return value.strip()


def _items(header: dict, field: str, maximum: int, length: int) -> tuple[str, ...]:
    values = header.get(field, [])
    if not isinstance(values, list) or len(values) > maximum:
        raise ValueError(f"{field} must be a list of at most {maximum} values.")
    return tuple(_text(value, field, length) for value in values)


def _link(link: str) -> bool:
    return bool(CARD_ID.fullmatch(link)) and not {".", ".."}.intersection(link.split("/"))


def _header(text: str) -> tuple[dict, str]:
    lines = text.splitlines()
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        raise ValueError("Start the card with a YAML header between two --- lines.")
    end = lines.index("---", 1)
    source = "\n".join(lines[1:end])
    try:
        if any(isinstance(token, (AliasToken, AnchorToken, TagToken)) for token in yaml.scan(source)):
            raise ValueError("Use plain YAML without aliases, anchors or explicit tags.")
        header = yaml.load(source, Loader=_HeaderLoader)
    except (yaml.YAMLError, RecursionError, OverflowError):
        raise ValueError("The card header is not valid YAML.") from None
    if not isinstance(header, dict):
        raise InvalidDraft("The card header must be a YAML mapping.")
    return header, "\n".join(lines[end + 1:])


def parse_draft(text: str, *, subject: str) -> Draft:
    if not text or len(text) > MAX_CARD_CHARS or "\x00" in text:
        raise ValueError(f"Provide a card of at most {MAX_CARD_CHARS} characters without NULs.")
    header, body = _header(text)
    if not body.strip():
        raise ValueError("Write the fact in Markdown below the card header.")
    if header.get("status", "draft") != "draft" or header.get("until") not in (None, ""):
        raise ValueError("File with status: draft and leave until empty.")
    if header.get("submitted_by") not in (None, "", subject):
        raise ValueError("Omit submitted_by; Notes records your signed-in identity.")
    try:
        card_type = CardType(_text(header.get("type"), "type", 20))
    except ValueError:
        raise ValueError("Propose memory, issue, correction or concept in type.") from None
    if card_type == CardType.DBOBJECT:
        raise ValueError("Database object cards come from a schema, not Notes.")
    title = _text(header.get("title"), "title", 240)
    summary = _text(header.get("description"), "description", 1000)
    project = _text(header.get("client"), "client", 64)
    if not PROJECT_SLUG.fullmatch(project):
        raise ValueError("Use a project slug in client.")
    try:
        since = header.get("since")
        if since in (None, ""):
            since = None
        else:
            if not isinstance(since, str) or not ISO_DAY.fullmatch(since):
                raise ValueError
            since = date.fromisoformat(since)
    except ValueError:
        raise ValueError("Use a valid YYYY-MM-DD date in since.") from None
    topics = _items(header, "tags", 3, 80)
    related = _items(header, "related", 50, 512)
    if any(not _link(link) or link.startswith("clients/") for link in related):
        raise ValueError("Use shared Hive card ids in related.")
    (replaces,) = _items(header, "supersedes", 1, 512) or (None,)
    if replaces and (not (_link(replaces) or DRAFT_ID.fullmatch(replaces))
                     or (replaces.startswith("clients/")
                         and not replaces.startswith(f"clients/{project}/"))):
        raise ValueError("Use an id in this project or a shared id in supersedes.")
    return Draft(project, card_type, title, summary, topics, since, related, replaces, text)
