"""`find_gaps`: what a corpus lacks or holds weakly, built from the corpus itself.

It reads the taxonomy files against the concept cards, the gap files of the API records, the
cards with an open question, the eval questions and the reports of their last runs, and the
client memory and the records that no card cites or holds. It calls no model and changes
nothing. The map holds counts and short lists of ids, never a card.
"""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterator, Sequence
from pathlib import Path

import yaml
from hivegen.records import (
    DIAGRAM,
    Location,
    RecordError,
    Version,
    newest,
)

from hiveingest.bloat.rules import accepted
from hiveingest.names import shown
from hiveingest.placement import elements, identifiers
from hiveingest.placement.corpus import MEMORY, Card, Corpus, PlacementError, Scope
from hiveingest.summary import LIST_LIMIT

# A card with fewer words than this under its front matter says little about its topic.
THIN_WORDS = 150
_RELATED = "\n## Related"
_REPORTS = ".data/eval"


def _short(rows: Sequence[object]) -> dict[str, object]:
    return {"count": len(rows), "listed": list(rows[:LIST_LIMIT]),
            "not_listed": max(0, len(rows) - LIST_LIMIT)}


def _lines(path: Path) -> Iterator[dict]:
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError("a line is not an object")
                    yield row
    except (OSError, ValueError) as error:
        raise PlacementError(
            f"{shown(path)} cannot be read as JSON lines: {type(error).__name__}") from error


# -- taxonomy files against concept cards ---------------------------------------------------------

def _topics(path: Path) -> list[str]:
    try:
        held = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return [str(concept["id"]) for concept in held.get("concepts") or ()]
    except (OSError, UnicodeDecodeError, yaml.YAMLError, AttributeError, KeyError,
            TypeError) as error:
        raise PlacementError(
            f"the taxonomy {shown(path.name)} cannot be read: {type(error).__name__}") from error


def _words(card: Card) -> int:
    return len(card.body.split(_RELATED)[0].split())


def _taxonomy(corpus: Corpus, scope: Scope | None) -> dict[str, object]:
    """Topics of `taxonomy.<product>[.<area>].yaml` with no card or a thin card."""
    cards = {c.id: c for c in corpus.cards if c.client is None}
    files = 0
    topics: dict[str, None] = {}
    for path in sorted(corpus.root.glob("taxonomy.*.yaml")):
        parts = path.name.split(".")
        if len(parts) < 3 or parts[-2] == "draft":
            continue
        product = parts[1]
        if scope is not None and (scope.client or scope.name != product):
            continue
        files += 1
        topics.update(dict.fromkeys(f"{product}/{topic}" for topic in _topics(path)))
    counted = sorted((_words(cards[t]), t) for t in topics if t in cards)
    thin = [{"card": t, "words": words} for words, t in counted if words < THIN_WORDS]
    return {"files": files, "topics": len(topics),
            "no_card": _short([t for t in topics if t not in cards]), "thin": _short(thin)}


# -- the gap files of the API records -------------------------------------------------------------

def _api_gaps(corpus: Corpus, scope: Scope | None) -> dict[str, object]:
    """The operations that the `gaps.jsonl` files of API records list with a gap."""
    base = corpus.root / "concepts"
    files = operations = with_gaps = 0
    kinds: Counter[str] = Counter()
    components: Counter[str] = Counter()
    for path in sorted(base.rglob("gaps.jsonl")) if base.is_dir() else ():
        product = path.relative_to(base).parts[0]
        if scope is not None and (scope.client or scope.name != product):
            continue
        files += 1
        for row in _lines(path):
            # `hive-apispec` also lists the files it skipped and the values it left out.
            if row.get("kind", "operation") != "operation":
                continue
            operations += 1
            gaps = row.get("gaps") or []
            if gaps:
                with_gaps += 1
                kinds.update(str(g) for g in gaps)
                # A row of `hive-apispec` names no component, but the record of its module.
                components[f"{product}/{row['component']}" if "component" in row
                           else str(row.get("module_id", product))] += 1
    return {"files": files, "operations": operations, "with_gaps": with_gaps,
            "kinds": dict(kinds.most_common()),
            "components": _short([{"component": name, "with_gaps": count} for name, count in
                                  sorted(components.items(), key=lambda c: (-c[1], c[0]))])}


# -- cards with an open question ------------------------------------------------------------------

def _open_questions(cards: Sequence[Card]) -> dict[str, object]:
    found = [c for c in cards if c.open_question]
    return {"cards": _short([c.id for c in found]),
            "folders": dict(sorted(Counter(c.folder for c in found).items()))}


# -- eval questions -------------------------------------------------------------------------------

def _asked_of(row: dict, scope: Scope | None) -> bool:
    if scope is None:
        return True
    if scope.client:
        return row.get("client") == scope.name
    expected = [str(i) for i in row.get("expected_card_ids") or ()]
    return (row.get("expected_product") == scope.name
            or any(i.startswith(f"{scope.name}/") for i in expected))


def _card_file(corpus: Corpus, card_id: str) -> bool:
    base = corpus.root if card_id.startswith("clients/") else corpus.root / "concepts"
    path = (base / f"{card_id}.md").resolve()
    return path.is_relative_to(corpus.root) and path.is_file()


def _verdicts(reports: Sequence[Path]) -> dict[str, dict[str, bool]]:
    """{question: {whether a report rated it wrong, or did not select an expected card}} of the
    reports of the eval runner of hive-serve."""
    found: dict[str, dict[str, bool]] = {}
    for path in reports:
        try:
            rows = json.loads(path.read_text(encoding="utf-8"))["rows"]
            for row in rows:
                held = found.setdefault(str(row["id"]), {"wrong": False, "missed": False})
                held["wrong"] |= row.get("correct") is False
                held["missed"] |= row.get("select_hit") is False
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            raise PlacementError(
                f"the eval report {shown(path.name)} cannot be read: "
                f"{type(error).__name__}") from error
    return found


def _eval(corpus: Corpus, scope: Scope | None, reports: Path | None) -> dict[str, object]:
    """The questions of `eval/*.jsonl` that the corpus answers badly: those that a stored report
    rates wrong or without an expected card, those that the set marks as a card gap, and those
    whose expected card does not exist."""
    sets: dict[str, object] = {}
    weak: list[dict[str, object]] = []
    read = 0
    for path in sorted((corpus.root / "eval").glob("*.jsonl")):
        rows = [row for row in _lines(path) if _asked_of(row, scope)]
        if not rows:
            continue
        found = sorted(reports.glob(f"report-*-{path.stem}.json")) if reports else []
        read += len(found)
        verdicts = _verdicts(found)
        tally: Counter[str] = Counter()
        for row in rows:
            name = str(row.get("id", "?"))
            said = verdicts.get(name)
            why = []
            if said:
                tally["judged"] += 1
                if said["wrong"]:
                    tally["wrong"] += 1
                    why.append("answered wrong")
                if said["missed"]:
                    tally["card_missed"] += 1
                    why.append("expected card not selected")
            if row.get("card_gap"):
                tally["card_gap"] += 1
                why.append("the set marks a card gap")
            if not all(_card_file(corpus, str(i)) for i in row.get("expected_card_ids") or ()):
                tally["missing_card"] += 1
                why.append("expected card missing")
            tally["not_documented"] += row.get("answer_type") == "not-documented"
            if why:
                weak.append({"id": name, "set": path.stem, "why": why})
        sets[path.stem] = {
            "questions": len(rows), "card_gap": tally["card_gap"],
            "missing_card": tally["missing_card"], "not_documented": tally["not_documented"],
            "verdicts": ({k: tally[k] for k in ("judged", "wrong", "card_missed")}
                         if found else None)}
    return {"sets": sets, "reports": read, "weak": _short(weak)}


# -- client memory and records --------------------------------------------------------------------

def _versions(found: Sequence[Location]) -> list[Version]:
    """The newest version of each record."""
    held: dict[tuple[str, str], list[Version]] = {}
    for location in found:
        version = Version(location)
        held.setdefault((version.kind, version.record), []).append(version)
    return [version for _, versions in sorted(held.items()) for version in newest(versions)]


def _records(corpus: Corpus, scope: Scope | None) -> dict[str, list[Version]]:
    """{scope name: the records of it}, from the corpus."""
    found: dict[tuple[str, str], tuple[str, Location]] = {}
    clients = corpus.clients if scope is None else [scope.name] if scope.client else []
    for client in (None, *clients):
        for owner, location in corpus.records(client):
            if owner != client:
                continue
            name = owner or location.root.path.name  # type: ignore[attr-defined]
            found[(name, str(location.path))] = (name, location)  # type: ignore[attr-defined]
    held: dict[str, list[Location]] = {}
    for name, location in found.values():
        if scope is None or name == scope.name:
            held.setdefault(name, []).append(location)
    try:
        return {name: _versions(places) for name, places in sorted(held.items())}
    except RecordError as error:
        raise PlacementError(str(error)) from error


def _cited(versions: Sequence[Version], cards: Sequence[Card]) -> tuple[int, list[str]]:
    """(records that no card cites, ids of the rows that no card cites). A card that cites a
    table or a sheet cites each of its rows."""
    cites: dict[str, set[str | None]] = {}
    for card in cards:
        for record, anchor in card.cited:
            cites.setdefault(record, set()).add(anchor)
    uncited = sum(1 for v in versions if v.record not in cites)
    rows = []
    for version in versions:
        anchors = cites.get(version.record, set())
        for row in _rows(version):
            anchor = version.anchor_of(row)
            if anchor not in anchors and anchor.rpartition(".r")[0] not in anchors:
                rows.append(f"{version.cite}#{anchor}")
    return uncited, rows


def _rows(version: Version) -> list[dict]:
    if version.kind == DIAGRAM:
        return []
    return [row for row in version.rows
            if row.get("kind") != "header" and elements.filled_cells(row.get("fields") or {})]


def _held(versions: Sequence[Version], cards: Sequence[Card]) -> tuple[int, int, list[str]]:
    """(rows, rows without a technical name, ids of the rows that no card holds)."""
    total = nameless = 0
    unheld = []
    for version in versions:
        rows = _rows(version)
        found = [identifiers.names(accepted(str(v)) for v in row["fields"].values())
                 for row in rows]
        counts = identifiers.frequencies(found)
        for row, names in zip(rows, found, strict=True):
            total += 1
            if not names:
                nameless += 1
            elif not any(identifiers.holds(names, counts, c.words) for c in cards):
                unheld.append(str(row["id"]))
    return total, nameless, unheld


def _memory_and_records(corpus: Corpus, scope: Scope | None) -> dict[str, object]:
    records = _records(corpus, scope)
    named = dict.fromkeys([*(corpus.clients if scope is None else
                             [scope.name]), *records])
    scopes, unheld, uncited = [], [], []
    for name in named:
        client = name in corpus.clients
        versions = records.get(name, [])
        cards = corpus.cards_of(Scope(name, client))
        memory = [c for c in cards if c.client and f"/{MEMORY}/" in c.id]
        if not (memory or versions):
            continue
        # A client record is cited by the cards of its client, a shared record by any shared card.
        citing = cards if client else [c for c in corpus.cards if c.client is None]
        try:
            none_cites, rows_uncited = _cited(versions, citing)
            rows, nameless, rows_unheld = _held(versions, cards)
        except RecordError as error:
            raise PlacementError(str(error)) from error
        scopes.append({
            "scope": name, "memory_cards": len(memory),
            "memory_cards_citing_a_record": sum(1 for c in memory if c.cited),
            "records": len(versions), "records_no_card_cites": none_cites, "rows": rows,
            "rows_no_card_cites": len(rows_uncited), "rows_no_card_holds": len(rows_unheld),
            "rows_without_identifier": nameless})
        cited = {record for c in citing for record, _ in c.cited}
        uncited += [v.cite for v in versions if v.record not in cited]
        unheld += rows_unheld
    return {"scopes": scopes, "records_no_card_cites": _short(uncited),
            "rows_no_card_holds": _short(unheld)}


# -- the map --------------------------------------------------------------------------------------

def find_gaps(corpus: str, scope: str | None = None,
              eval_reports: str | None = None) -> dict[str, object]:
    """The gap map of a corpus: see the module.

    corpus: the root folder of the corpus. scope: a client or a product, else the whole corpus.
    eval_reports: the folder of the eval reports, else `.data/eval` of the corpus if it exists.
    """
    held = Corpus(corpus)
    chosen = None if scope is None else held.scope(scope)
    reports = held.root / _REPORTS
    if eval_reports is not None:
        reports = Path(eval_reports).expanduser()
        if not eval_reports.strip() or not reports.is_dir():
            raise PlacementError(f"the eval report folder {eval_reports!r} is not a directory")
    cards = held.cards if chosen is None else held.cards_of(chosen)
    return {
        "corpus": shown(held.root),
        "scope": scope,
        "thin_below_words": THIN_WORDS,
        "sources": {
            "taxonomy": _taxonomy(held, chosen),
            "api_gaps": _api_gaps(held, chosen),
            "open_questions": _open_questions(cards),
            "eval_questions": _eval(held, chosen, reports if reports.is_dir() else None),
            "memory_and_records": _memory_and_records(held, chosen),
        },
    }
