"""A reading of a drawing against its source, by content.

The texts of a page, a slide or a metafile are read from the source again and compared with what
the record holds of it. A text on one side only is a `gap`. White space does not count.
"""
from __future__ import annotations

from collections.abc import Collection, Sequence

from hive.ingest.diagram.model import Page

_LOST = "failed content check: the source holds this text and the record does not"
_ADDED = "failed content check: the record holds this text and the source does not"


def _plain(text: str) -> str:
    return "".join(text.replace("\0", " ").split())


def _held(page: Page) -> list[str]:
    """Every text that the record of a page holds."""
    texts = [t for node in page.nodes for t in (node.label, *node.detail)]
    texts += [t for edge in page.edges for t in (edge.label, *edge.detail)]
    texts += [label.text for label in page.labels]
    texts += [element.text or "" for element in page.elements]
    return [t for t in dict.fromkeys(texts) if _plain(t)]


def _failed(page: Page, lost: Sequence[str], added: Sequence[str]) -> None:
    found = [(_LOST, text) for text in lost] + [(_ADDED, text) for text in added]
    for number, (reason, text) in enumerate(found, 1):
        page.gap(f"check-{number}", "content check", reason, text)


def _distinct(texts: Sequence[str]) -> list[str]:
    return [t for t in dict.fromkeys(texts) if _plain(t)]


def check_shapes(page: Page, texts: Sequence[str], parts: Sequence[str]) -> None:
    """`texts` holds the whole text of each shape of a page or slide, as the source writes it.
    `parts` holds every other text that the record may take from the source: a paragraph, a text
    of a master, the description of a picture."""
    held = _held(page)
    kept = {_plain(t) for t in held}
    written = {_plain(t) for t in (*texts, *parts)}
    _failed(page, [t for t in _distinct(texts) if _plain(t) not in kept],
            [t for t in held if _plain(t) not in written])


def _composed(text: str, runs: Collection[str]) -> bool:
    """Whether `text` is runs written one after another."""
    reached = {0}
    for at in range(len(text)):
        if at in reached:
            reached.update(at + len(run) for run in runs if text.startswith(run, at))
    return len(text) in reached


def check_runs(page: Page, runs: Sequence[str]) -> None:
    """`runs` holds the text of each text record of a picture. The reader joins runs into
    lines, so each run must be in a line and each line must be made of runs."""
    held = _held(page)
    lines = [_plain(t) for t in held]
    written = {_plain(run) for run in runs} - {""}
    _failed(page, [r for r in _distinct(runs) if not any(_plain(r) in line for line in lines)],
            [t for t in held if not _composed(_plain(t), written)])
