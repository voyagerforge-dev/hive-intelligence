"""The cards and records of a corpus, read for the gap map and for placement. Never written.

A scope is a client or a product. The scope of a client is the cards of that client only, so
client content is never placed on a shared card, and no shared card counts as holding it. The
scope of a product is the cards under `concepts/<product>/`. The ids are those of `hive-serve`.
"""
from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

import yaml
from hivegen.records import RECORD, TEXT, Library, Root, locations, parse_id, record_roots

from hiveingest.names import shown
from hiveingest.placement import identifiers

CONCEPTS, CLIENTS, SOURCES = "concepts", "clients", "sources"
MEMORY, ISSUES = "memory", "issues"
CORRECTION = "correction"

_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_FRONT_MATTER = re.compile(
    r"\A﻿?---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.MULTILINE | re.DOTALL)
_SCOPE = re.compile(r"[^/\\.\x00][^/\\\x00]*")
# What a card writes where it does not know something.
_OPEN_QUESTION = re.compile(r"(?i:\bopen questions?\b|\bto be confirmed\b|\bnot documented\b)"
                            r"|\bTODO\b")


class PlacementError(ValueError):
    """A request about a corpus or a record that is refused. Nothing changed."""


@dataclass(frozen=True)
class Scope:
    name: str
    client: bool


@dataclass(frozen=True)
class Card:
    id: str
    path: Path
    # The client of a client card, else None; and the product folder of a shared card.
    client: str | None
    product: str | None
    front: dict
    body: str

    @property
    def folder(self) -> str:
        return f"{CLIENTS}/{self.client}" if self.client else str(self.product)

    @property
    def kind(self) -> str:
        return str(self.front.get("type") or "concept")

    @property
    def title(self) -> str:
        return " ".join(str(self.front.get("title") or self.id).split())

    @property
    def description(self) -> str:
        return " ".join(str(self.front.get("description") or "").split())

    @cached_property
    def text(self) -> str:
        """The title, the description and the body: what the card says."""
        return f"{self.title}\n{self.description}\n{self.body}"

    @cached_property
    def words(self) -> frozenset[str]:
        return identifiers.words(self.text)

    @cached_property
    def cited(self) -> list[tuple[str, str | None]]:
        """(record, element anchor or None) of each record id that `sources:` cites."""
        sources = self.front.get("sources")
        items = sources if isinstance(sources, list) else [sources]
        refs = (item.get("ref") if isinstance(item, dict) else item for item in items)
        found = (parse_id(ref.strip()) for ref in refs if isinstance(ref, str))
        return [(i.record, i.anchor) for i in found if i is not None]

    @property
    def open_question(self) -> bool:
        return bool(self.front.get("open_items")) or bool(_OPEN_QUESTION.search(self.text))


def read_card(path: Path, card_id: str, client: str | None, product: str | None) -> Card:
    try:
        text = path.read_text(encoding="utf-8")
        found = _FRONT_MATTER.match(text)
        front = yaml.load(found[1], Loader=_LOADER) if found else None
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
        raise PlacementError(
            f"the card {shown(path)} cannot be read: {type(error).__name__}") from error
    if not isinstance(front, dict):
        return Card(card_id, path, client, product, {}, text)
    return Card(card_id, path, client, product, front, text[found.end():])  # type: ignore[union-attr]


def _folders(directory: Path) -> list[str]:
    if not directory.is_dir():
        return []
    return sorted(p.name for p in directory.iterdir() if p.is_dir() and not p.name.startswith("."))


def corpus_record_roots(root: Path, client: str | None) -> list[Root]:
    """The records roots of the corpus at `root` that the context of `client` sees."""
    shared = root / SOURCES
    return record_roots(shared if shared.is_dir() else "", root / CLIENTS, client)


class Corpus:
    """A corpus folder, as it is on disk."""

    def __init__(self, path: str):
        given = str(path).strip()
        if not given:
            raise PlacementError("the corpus folder is empty: name the root of the corpus")
        root = Path(given).expanduser()
        if not root.is_dir():
            raise PlacementError(f"the corpus folder {given!r} is not a directory")
        self.root = root.resolve()
        self.clients = _folders(self.root / CLIENTS)
        self.products = _folders(self.root / CONCEPTS)
        self.cards = sorted((*self._concepts(), *self._memory()), key=lambda c: c.id)
        if not self.cards:
            raise PlacementError(
                f"the corpus folder {given!r} holds no card. Name the folder that holds "
                f"{CONCEPTS}/ and {CLIENTS}/<client>/{MEMORY}/")

    def _concepts(self) -> Iterator[Card]:
        base = self.root / CONCEPTS
        for path in base.rglob("*.md") if base.is_dir() else ():
            relative = path.relative_to(base)
            if (path.name in ("index.md", "log.md") or "db" in relative.parts[:-1]
                    or (path.name == TEXT and (path.parent / RECORD).is_file())
                    or not path.resolve().is_relative_to(base)):
                continue
            product = relative.parts[0] if len(relative.parts) > 1 else None
            card = read_card(path, relative.with_suffix("").as_posix(), None, product)
            if card.front.get("status") != "draft":
                yield card

    def _memory(self) -> Iterator[Card]:
        base = self.root / CLIENTS
        for client in self.clients:
            for folder in (MEMORY, ISSUES):
                for path in (base / client / folder).rglob("*.md"):
                    if path.name in ("index.md", "log.md") or not path.resolve().is_relative_to(
                            base):
                        continue
                    card_id = f"{CLIENTS}/{path.relative_to(base).with_suffix('').as_posix()}"
                    card = read_card(path, card_id, client, None)
                    if card.front.get("status") != "draft":
                        yield card

    def scope(self, name: str) -> Scope:
        given = str(name).strip()
        client, product = given in self.clients, given in self.products
        if not _SCOPE.fullmatch(given) or client == product:
            why = "is both a client and a product" if client and product else "is not known"
            raise PlacementError(
                f"the scope {given!r} {why}. A scope is a client (a folder of {CLIENTS}/: "
                f"{', '.join(self.clients) or 'none'}) or a product (a folder of {CONCEPTS}/: "
                f"{', '.join(self.products) or 'none'})")
        return Scope(given, client)

    def cards_of(self, scope: Scope) -> list[Card]:
        if scope.client:
            return [c for c in self.cards if c.client == scope.name]
        return [c for c in self.cards if c.client is None and c.product == scope.name]

    def record_roots(self, client: str | None) -> list[Root]:
        """The records roots of the corpus that the context of `client` sees."""
        return corpus_record_roots(self.root, client)

    def library(self, client: str | None) -> Library:
        return Library(self.record_roots(client))

    def records(self, client: str | None) -> Iterator[tuple[str | None, object]]:
        """(client or None, location) of each record of the corpus that `client` sees."""
        for root in self.record_roots(client):
            for location in locations(root):
                yield root.client, location
