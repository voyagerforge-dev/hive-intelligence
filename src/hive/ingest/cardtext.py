"""The Markdown of a card or a source record, parsed into the blocks that `verify` reads.

markdown-it decides what is code, a link target, a comment, a heading, a list item or a table, so
those are seen the way a reader sees them and never guessed from one line at a time.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from markdown_it import MarkdownIt
from markdown_it.token import Token

from hive.gen.exact_index import _MARKDOWN_ANCHOR, _accept_tracked

_ANCHOR_NAME = re.compile(r"\{#([^{}\s]+)\}")
_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
# What stands in front of a table line that sits inside a quote or opens a list item.
_QUOTE_PREFIX = re.compile(r"^[ \t]*(?:>[ \t]?)*[ \t]*")
_ITEM_PREFIX = re.compile(r"^(?:[-*+]|\d+[.)])[ \t]+")
_CELL_BREAK = re.compile(r"(?<!\\)\|")


def _parser(*disabled: str) -> MarkdownIt:
    # Past maxNesting markdown-it drops the rest of the document without a word, and the
    # "commonmark" limit of 20 is only ten nested lists.
    parser = MarkdownIt("commonmark", {"maxNesting": 100}).enable(["table", "strikethrough"])
    return parser.disable(list(disabled)) if disabled else parser


_CARD = _parser()
# Reads the inside of an HTML block, so that a fence or a list under a tag is still seen as one.
_IN_HTML = _parser("html_block")
# A source record is text taken out of an office or PDF file: indents, rules and underlines there
# are layout, not Markdown, and nothing in it may drop out of the evidence.
_RECORD = _parser("code", "fence", "html_block", "reference", "lheading", "hr")


@dataclass(frozen=True)
class Span:
    """One line of a block, without link targets and comments."""

    source: str
    """What identifiers are scanned in. An emphasis mark is a space here, because an `_` left
    beside a name would hide it."""
    shown: str
    """The text a reader sees."""
    code_only: bool = False


@dataclass(frozen=True)
class Block:
    kind: str
    """`text`, `item` (a list item), `row` (a table row) or `heading`."""
    lines: tuple[Span, ...]
    """A table row has one for each cell, so that nothing is matched across a cell boundary."""
    headings: tuple[str, ...]
    """The titles of the headings this block sits under, outermost first."""
    anchor: str | None
    """The `{#anchor}` of the nearest heading above."""
    table: int = 0
    header: bool = False
    link_only: bool = False

    @property
    def code_only(self) -> bool:
        return all(line.code_only for line in self.lines)


def card_blocks(markdown: str) -> list[Block]:
    """The blocks of a card body. Code blocks are left out."""
    reader = _Reader()
    reader.read(_CARD, markdown)
    return reader.blocks


def record_blocks(markdown: str) -> list[Block]:
    """The blocks of a source record's text. All of it is kept."""
    reader = _Reader()
    reader.read(_RECORD, markdown)
    return reader.blocks


def _spans(parser: MarkdownIt, content: str, env: dict[str, Any]) -> tuple[list[Span], bool]:
    """The lines of one block's inline Markdown, and whether it is a single link."""
    content = _MARKDOWN_ANCHOR.sub("", _accept_tracked(content))
    inline = parser.parseInline(content, env)
    children = inline[0].children or [] if inline else []

    spans: list[Span] = []
    source: list[str] = []
    shown: list[str] = []
    has_code = has_words = False

    def end_line() -> None:
        nonlocal has_code, has_words
        spans.append(Span("".join(source), "".join(shown), has_code and not has_words))
        source.clear()
        shown.clear()
        has_code = has_words = False

    def add(tokens: list[Token]) -> None:
        nonlocal has_code, has_words
        autolink = False
        for token in tokens:
            if token.type in ("softbreak", "hardbreak"):
                end_line()
            elif token.type == "code_inline":
                source.append(f"{token.markup}{token.content}{token.markup}")
                shown.append(token.content)
                has_code = True
            elif token.type in ("link_open", "link_close"):
                autolink = token.type == "link_open" and token.markup == "autolink"
            elif token.type == "image":
                add(token.children or [])
            elif token.type == "html_inline" and token.content.startswith("<!--"):
                continue
            elif token.content:
                # An autolink is nothing but its target: a reader sees it, no identifier is in it.
                if not autolink:
                    source.append(token.content)
                shown.append(token.content)
                has_words = has_words or any(ch.isalnum() for ch in token.content)
            elif token.markup:
                source.append(" ")

    add(children)
    end_line()
    return spans, _is_one_link(children)


def _is_one_link(children: list[Token]) -> bool:
    solid = [t for t in children if t.type != "text" or t.content.strip()]
    if len(solid) == 1:
        return solid[0].type == "image"
    return (
        len(solid) > 1
        and solid[0].type == "link_open"
        and solid[-1].type == "link_close"
        and sum(t.type == "link_open" for t in solid) == 1
    )


class _Reader:
    def __init__(self) -> None:
        self.blocks: list[Block] = []
        self._open: list[tuple[int, str]] = []
        self._anchor: str | None = None
        self._tables = 0

    def _add(self, kind: str, lines: list[Span], **extra: Any) -> None:
        self.blocks.append(Block(
            kind, tuple(lines), tuple(title for _, title in self._open), self._anchor, **extra
        ))

    def read(self, parser: MarkdownIt, markdown: str) -> None:
        text = markdown.replace("\r\n", "\n").replace("\r", "\n")
        env: dict[str, Any] = {}
        tokens = parser.parse(text, env)
        source_lines = text.split("\n")
        items = 0
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token.type == "list_item_open":
                items += 1
            elif token.type == "list_item_close":
                items -= 1
            elif token.type == "heading_open" and token.level == 0:
                self._heading(parser, env, tokens[index + 1].content, token)
                index += 2
            elif token.type == "table_open" and token.map:
                start, end = token.map
                self._table(parser, env, source_lines[start:end], in_item=items > 0)
                while tokens[index].type != "table_close":
                    index += 1
            elif token.type == "html_block":
                self.read(_IN_HTML, _COMMENT.sub("", token.content))
            elif token.type == "inline":
                spans, link_only = _spans(parser, token.content, env)
                self._add("item" if items else "text", spans, link_only=link_only)
            index += 1

    def _heading(
        self, parser: MarkdownIt, env: dict[str, Any], content: str, token: Token
    ) -> None:
        spans, _ = _spans(parser, content, env)
        level = int(token.tag[1])
        while self._open and self._open[-1][0] >= level:
            self._open.pop()
        self._open.append((level, " ".join(span.shown for span in spans).strip()))
        anchors = _ANCHOR_NAME.findall(content)
        self._anchor = anchors[-1] if anchors else None
        # A line underlined with `---` reads as a heading, but it is often a sentence above a
        # rule, so its identifiers and claims are still read.
        self._add("heading" if token.markup.startswith("#") else "text", spans)

    def _table(
        self,
        parser: MarkdownIt,
        env: dict[str, Any],
        lines: list[str],
        *,
        in_item: bool,
    ) -> None:
        # Rows come from their source lines: the parser's own cells stop at the header's count,
        # and a value past it would never be checked.
        self._tables += 1
        for number, raw in enumerate(lines):
            line = _QUOTE_PREFIX.sub("", raw).rstrip()
            if number == 0 and in_item:
                line = _ITEM_PREFIX.sub("", line)
            if number == 1 or not line:
                continue
            if "|" not in line:
                self._add("text", _spans(parser, line, env)[0])
                continue
            inner = line.removeprefix("|")
            if inner.endswith("|") and not inner.endswith("\\|"):
                inner = inner[:-1]
            cells: list[Span] = []
            for cell in _CELL_BREAK.split(inner):
                spans, _ = _spans(parser, cell.strip().replace("\\|", "|"), env)
                cells.append(Span(spans[0].source.strip(), spans[0].shown.strip()))
            self._add("row", cells, table=self._tables, header=number == 0)
