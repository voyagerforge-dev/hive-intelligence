"""Export the approved shared cards of a corpus as plain linked notes (`hive cards export-notes`).

The notes are Markdown with `[[wikilinks]]` and one `index.md`, so that a map or progress tool can
read a corpus without knowing Hive. Only `concepts/` is ever read, which is what keeps client
cards out. The same corpus gives the same bytes: nothing here depends on the clock, the working
directory or the order the file system lists files in.

Usage: hive cards export-notes <corpus_dir> <notes_dir>
"""
from __future__ import annotations

import argparse
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from hive.core.corpus import CONCEPTS, require_dir, split_card, within
from hive.gen.links import extract_typed_links
from hive.gen.records import RECORD, TEXT

_EXPORTED_TYPES = ("concept", "correction")
# The `## Related` list that `hive cards conformance-pass` writes from the same frontmatter the
# notes link from. Only a section of nothing but card links matches, so written prose stays.
_GENERATED_RELATED = re.compile(
    r"^## Related[ \t]*\n(?:[ \t]*\n|- \[.*\]\(\.?/[^)\n]*\.md\)[ \t]*\n)*(?=#{1,2} |\Z)",
    re.MULTILINE)
# Each of these ends or redirects a [[link]] in one reader or another.
_UNLINKABLE = frozenset("[]|#^")
_LISTED = 20


@dataclass
class _Card:
    id: str
    front: dict
    body: str
    path: str = ""
    heading: str = ""
    links: dict[str, list[str]] = field(default_factory=dict)  # {target card id: link kinds}

    @property
    def title(self) -> str:
        return " ".join(str(self.front.get("title") or self.id.rsplit("/", 1)[-1]).split())

    def wikilink(self) -> str:
        label = self.title.replace("[", "(").replace("]", ")")
        return f"[[{self.path.removesuffix('.md')}|{label}]]"


def _read_card(path: Path, card_id: str) -> _Card:
    try:
        return _Card(card_id, *split_card(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
        raise SystemExit(f"{CONCEPTS}/{card_id}.md cannot be read: {error}") from None


def _concept_files(concepts: Path) -> list[tuple[str, Path]]:
    """(card id, file) of every card under concepts/, the `db` tier included, in id order."""
    root = concepts.resolve()
    found = []
    for folder, _, names in os.walk(concepts):
        for name in names:
            path = Path(folder, name)
            if (not name.endswith(".md") or name in ("index.md", "log.md")
                    or not within(path, root)
                    or (name == TEXT and (path.parent / RECORD).is_file())):
                continue
            found.append((path.relative_to(concepts).with_suffix("").as_posix(), path))
    return sorted(found)


def _exported(card: _Card) -> bool:
    return (card.front.get("type", "concept") in _EXPORTED_TYPES
            and card.front.get("status") == "approved")


def _corrected(card: _Card) -> str | None:
    """The card id a correction corrects, or None."""
    if card.front.get("type") == "correction" and card.front.get("corrects"):
        return str(card.front["corrects"]).strip()
    return None


def _areas(corpus: Path, products: set[str]) -> dict[str, str]:
    """{card id, or `*/<name>` for any product: area} from the corpus's approved taxonomies.

    `taxonomy.<product>.<area>.yaml` covers one product and `taxonomy.<area>.yaml` covers all.
    A card that two taxonomies list takes the first by file name.
    """
    areas: dict[str, str] = {}
    root = corpus.resolve()
    for path in sorted(corpus.glob("taxonomy.*.yaml")):
        parts = path.name.split(".")[1:-1]
        # An empty part would make the area a folder such as `..`.
        if "draft" in parts or "" in parts or not path.is_file() or not within(path, root):
            continue
        product = parts[0] if parts and parts[0] in products else "*"
        area = ".".join(parts[1:] if product != "*" else parts)
        if not area:
            continue
        try:
            held = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            names = [str(concept["id"]) for concept in held.get("concepts") or ()]
        except (OSError, UnicodeDecodeError, yaml.YAMLError, AttributeError, KeyError,
                TypeError) as error:
            raise SystemExit(f"the taxonomy {path.name} cannot be read: "
                             f"{type(error).__name__}") from None
        for name in names:
            areas.setdefault(f"{product}/{name}", area)
    return areas


def _place(card: _Card, areas: dict[str, str], corrected: str | None) -> None:
    """Set the note's path and its index section."""
    product, nested, rest = card.id.partition("/")
    if not nested:
        card.path, card.heading = f"{CONCEPTS}/{card.id}.md", "general"
        return
    # A correction belongs with the card it corrects.
    listed = corrected or card.id
    area = areas.get(listed) or areas.get(f"*/{listed.partition('/')[2]}", "")
    card.path = "/".join(part for part in (CONCEPTS, product, area, f"{rest}.md") if part)
    card.heading = f"{product} / {area}" if area else product


def _note(card: _Card, cards: dict[str, _Card]) -> str:
    meta: dict[str, object] = {"id": card.id, "title": card.title,
                               "type": card.front.get("type", "concept")}
    description = " ".join(str(card.front.get("description") or "").split())
    for key, value in (("description", description), ("product", card.front.get("product")),
                       ("tags", card.front.get("tags"))):
        if value:
            meta[key] = value
    front = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, width=10**9)
    parts = [f"---\n{front}---", f"# {card.title}"]
    if description:
        parts.append(description)
    body = _GENERATED_RELATED.sub("", card.body.rstrip() + "\n").strip("\n")
    if body:
        parts.append(body)
    if card.links:
        rows = []
        for target, kinds in card.links.items():
            named = ", ".join(kind.replace("_", " ") for kind in kinds if kind != "related")
            rows.append(f"- {cards[target].wikilink()}" + (f" ({named})" if named else ""))
        parts.append("## Linked cards\n\n" + "\n".join(rows))
    return "\n\n".join(parts) + "\n"


def _index(cards: dict[str, _Card]) -> str:
    sections: dict[str, list[_Card]] = {}
    for card in cards.values():
        sections.setdefault(card.heading, []).append(card)
    parts = ["# Index"]
    for heading in sorted(sections):
        held = sorted(sections[heading], key=lambda card: (card.title.casefold(), card.path))
        parts.append(f"## {heading}")
        parts.append("\n".join(f"- {card.wikilink()}" for card in held))
    return "\n\n".join(parts) + "\n"


def _refuse(what: str, problems: list[str]) -> None:
    if not problems:
        return
    more = len(problems) - _LISTED
    listed = [*problems[:_LISTED], *([f"and {more} more"] if more > 0 else [])]
    raise SystemExit("\n".join([f"{what}. Nothing was written.", *(f"  {p}" for p in listed)]))


@dataclass(frozen=True)
class Export:
    notes: dict[str, str]  # {file below the notes folder: text}
    areas: int
    left_out_cards: int  # the `db` tier is never read, so it is not in this count
    left_out_links: int


def build_notes(corpus: Path) -> Export:
    concepts = require_dir(str(corpus / CONCEPTS), setting=f"corpus_dir/{CONCEPTS}",
                           what="the cards to export")
    files = _concept_files(concepts)
    # A link is matched against these ids only, so no other spelling of a path passes as a card.
    on_disk = {card_id for card_id, path in files if path.is_file()}
    cards: dict[str, _Card] = {}
    left_out = 0
    for card_id, path in files:
        if "db" in card_id.split("/")[:-1]:
            continue
        card = _read_card(path, card_id)
        if _exported(card):
            cards[card_id] = card
        else:
            left_out += 1
    # A correction goes only beside the card it corrects, and so does a correction of it.
    while orphans := [card_id for card_id, card in cards.items()
                      if (target := _corrected(card)) in on_disk and target not in cards]:
        for card_id in orphans:
            del cards[card_id]
        left_out += len(orphans)
    if not cards:
        raise SystemExit(f"corpus_dir={corpus} holds no approved concept or correction card to "
                         f"export under {CONCEPTS}/.")

    areas = _areas(corpus, {p.name for p in concepts.iterdir() if p.is_dir()})
    broken: list[str] = []
    unwritten: set[tuple[str, str]] = set()
    for card in cards.values():
        links = [(to, kind) for to, kind, _source in extract_typed_links(card.front)]
        corrected = _corrected(card)
        if corrected:
            links.append((corrected, "corrects"))
        _place(card, areas, corrected)
        for target, kind in links:
            if target in cards:
                if target != card.id:
                    card.links.setdefault(target, []).append(kind)
            elif target.startswith("clients/"):
                broken.append(f"{card.id} links to {target}, which is a client card")
            elif target in on_disk:
                # A database object or a card left out: the corpus is right to link to it, and
                # the notes never hold it.
                unwritten.add((card.id, target))
            else:
                broken.append(f"{card.id} links to {target}, which is not in the corpus")
    # The corrected card has to say so too, as `hive serve` attaches corrections to it.
    for card in list(cards.values()):
        for target, kinds in list(card.links.items()):
            if "corrects" in kinds:
                cards[target].links.setdefault(card.id, []).append("corrected_by")
    _refuse("A card links to a card that is not in the export", sorted(set(broken)))

    # Readers resolve links ignoring case, and so do some file systems.
    paths: dict[str, str] = {}
    unusable = []
    for card in cards.values():
        if _UNLINKABLE & set(card.path):
            unusable.append(f"{card.id} has a name that a [[link]] cannot hold")
        first = paths.setdefault(card.path.casefold(), card.id)
        if first != card.id:
            unusable.append(f"{first} and {card.id} would be the same note")
    _refuse("Some cards cannot be written as notes", unusable)

    notes = {card.path: _note(card, cards) for card in cards.values()}
    notes["index.md"] = _index(cards)
    return Export(notes, len({card.heading for card in cards.values()}), left_out, len(unwritten))


def _empty_folder(value: str, corpus: Path) -> Path:
    if not value.strip():
        raise SystemExit("notes_dir is not set, so there is nowhere to write the notes.")
    folder = Path(value).expanduser()
    if within(folder, corpus.resolve()):
        raise SystemExit(f"notes_dir={value} is inside corpus_dir. Notes written there would be "
                         "read back as cards. Name a folder outside the corpus.")
    if folder.exists() and (not folder.is_dir() or any(folder.iterdir())):
        raise SystemExit(f"notes_dir={value} is not an empty folder. Name a new or empty one, so "
                         "that no note of an earlier export stays behind.")
    return folder


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="hive cards export-notes",
        description="Write the approved shared cards of a corpus as Markdown notes with "
                    "[[links]], grouped by taxonomy area, with an index.md. Uses no model.")
    ap.add_argument("corpus_dir", help="the corpus root, the folder that holds concepts/")
    ap.add_argument("notes_dir", help="a new or empty folder for the notes, outside the corpus")
    args = ap.parse_args(argv)
    corpus = require_dir(args.corpus_dir, setting="corpus_dir", what="the corpus to export")
    folder = _empty_folder(args.notes_dir, corpus)
    export = build_notes(corpus)
    for name, text in export.notes.items():
        note = folder / name
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {len(export.notes) - 1} notes in {export.areas} areas and index.md to {folder}\n"
          f"left out {export.left_out_cards} cards that are not approved concept or correction "
          "cards, or that correct a card left out (database objects are not counted)\n"
          f"left out {export.left_out_links} links to database objects and cards left out")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
