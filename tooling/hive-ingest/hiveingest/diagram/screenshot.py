"""Deterministic, client-agnostic post-processing for machine-read UI screenshots.

Takes positioned text spans from `POST /v1/picture/positions` (in normalized `[0..1000]` space)
plus `layout_regions` (in pixel coordinates), or unpositioned fallback lines from Docling OCR,
and produces clean, ordered, deduplicated screenshot labels without calling any LLM.
"""
from __future__ import annotations

import html
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from hiveingest.diagram.labels import _plain

# Single-token LaTeX fragments such as `\( x \)` or `\( > \)` emitted for UI glyphs.
_LATEX_NOISE = re.compile(r"^\\\(\s*[^\\]{1,6}\s*\\\)$")
# Single-glyph UI chrome icons (close, search, dropdown, bullet, arrow, box-drawing).
_SINGLE_ICON_GLYPHS = frozenset({
    "?", "x", "X", "v", "V", "o", "O", "q", "Q", "h", "H", "i", "I",
    "√", "•", "·", "|", "—", "-", "_", "+", "=", "<", ">", "←", "→", "↻",
    "国", "区", "□", "■", "▲", "▼", "◀", "▶", "☰", "⚙", "⋮", "⋯",
})
_SEMANTIC_SYMBOLS = frozenset({"✓", "✔", "✗", "✘"})
_BARE_INT = re.compile(r"^\d{1,2}[.,]?$")
_BARE_COL_LETTER = re.compile(r"^[A-Z]$")
_TIMESTAMP = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?$"
    r"|^\d{2}/\d{2}/\d{4}(?:\s+\d{2}:\d{2}(?::\d{2})?(?:\s*[AP]M)?)?$"
    r"|^\d{2}:\d{2}:\d{2}$"
)
_PAGINATION = re.compile(
    r"^(?:showing\s+\d+\s*[-–]\s*\d+\s+of\s+\d+|page\s+\d+\s+of\s+\d+|items\s+per\s+page)",
    re.IGNORECASE,
)

# Cluster-gated application chrome vocabularies. Items are stripped only when at least the
# cluster threshold of matching tokens appear in the same screenshot (and within the top band
# when positions are available).
_OFFICE_RIBBON = frozenset({
    "autosave", "autosave off", "autosave on", "file", "home", "insert", "draw",
    "page layout", "formulas", "data", "review", "view", "automate", "help",
    "cut", "copy", "paste", "format painter", "clipboard", "font", "alignment",
    "number", "styles", "cells", "editing", "search", "file home",
    "insert page layout formulas data review view automate help",
    "conditional formatting", "format as table", "cell styles", "wrap text",
    "merge & center", "general", "calibri", "aptos", "arial", "11",
})
_COLLAB_TOOLBAR = frozenset({
    "posts", "files", "wiki", "+ new", "new", "upload", "sync", "copy link",
    "download", "open in sharepoint", "share", "export to excel", "automate",
    "pin to top", "add shortcut to onedrive", "all documents", "modified",
    "modified by", "file size", "checked out to",
})
_API_CLIENT_CHROME = frozenset({
    "params", "auth", "authorization", "body", "pre-req.", "pre-request script",
    "tests", "settings", "beautify", "cookies", "code", "send", "save",
    "none", "form-data", "x-www-form-urlencoded", "binary", "graphql",
})
_API_HEADERS_TAB = re.compile(r"^headers\s*\(\d+\)$", re.IGNORECASE)
_TRACKED_BALLOON = re.compile(r"^formatted\s*:", re.IGNORECASE)
_TOP_COL_LETTERS = frozenset({"A", "B", "C", "D", "E", "F"})


@dataclass
class PositionedSpan:
    """One text span positioned in normalized `[0..1000]` image space."""

    text: str
    x1: float
    y1: float
    x2: float
    y2: float

    @property
    def cx(self) -> float:
        return (self.x1 + self.x2) / 2.0

    @property
    def cy(self) -> float:
        return (self.y1 + self.y2) / 2.0

    @property
    def width(self) -> float:
        return max(1.0, self.x2 - self.x1)

    @property
    def height(self) -> float:
        return max(1.0, self.y2 - self.y1)


@dataclass(frozen=True)
class NormalizedRegion:
    """One layout region projected from pixel `[x1, y1, x2, y2]` into `[0..1000]` space."""

    label: str
    x1: float
    y1: float
    x2: float
    y2: float

    def contains(self, cx: float, cy: float, pad: float = 5.0) -> bool:
        return (
            self.x1 - pad <= cx <= self.x2 + pad
            and self.y1 - pad <= cy <= self.y2 + pad
        )


@dataclass(frozen=True)
class ScreenshotLabel:
    """One cleaned screenshot label with optional `[0.0, 1.0]` center coordinates."""

    text: str
    x: float | None = None
    y: float | None = None


def clean_text(text: str) -> str:
    """Unescape HTML entities and collapse whitespace."""
    return " ".join(html.unescape(text).split()).strip()


def is_icon_noise(text: str) -> bool:
    """Whether `text` is a single-glyph UI icon, LaTeX glyph fragment, or pure punctuation."""
    if not text:
        return True
    if _LATEX_NOISE.match(text):
        return True
    if text in _SINGLE_ICON_GLYPHS:
        return True
    return not any(ch.isalnum() or ch in _SEMANTIC_SYMBOLS for ch in text)


def _bbox(polygon: Sequence[Sequence[float]]) -> tuple[float, float, float, float] | None:
    if not polygon or any(len(pt) < 2 for pt in polygon):
        return None
    xs = [float(pt[0]) for pt in polygon]
    ys = [float(pt[1]) for pt in polygon]
    return min(xs), min(ys), max(xs), max(ys)


def normalize_layout_regions(
    layout_regions: Sequence[Mapping[str, Any]],
    width: int,
    height: int,
) -> list[NormalizedRegion]:
    """Project pixel-coordinate `layout_regions[].box` into `[0..1000]` space."""
    if width <= 0 or height <= 0:
        return []
    out: list[NormalizedRegion] = []
    for region in layout_regions:
        if not isinstance(region, Mapping):
            continue
        box = region.get("box")
        if (isinstance(box, Sequence) and not isinstance(box, str | bytes)
                and len(box) == 4
                and all(isinstance(v, int | float) and not isinstance(v, bool) for v in box)):
            x1 = min(1000.0, max(0.0, float(box[0]) / width * 1000.0))
            y1 = min(1000.0, max(0.0, float(box[1]) / height * 1000.0))
            x2 = min(1000.0, max(0.0, float(box[2]) / width * 1000.0))
            y2 = min(1000.0, max(0.0, float(box[3]) / height * 1000.0))
            out.append(NormalizedRegion(
                label=str(region.get("label") or ""),
                x1=min(x1, x2),
                y1=min(y1, y2),
                x2=max(x1, x2),
                y2=max(y1, y2),
            ))
    return out


def has_table_region(layout_regions: Sequence[Mapping[str, Any]]) -> bool:
    """Whether `layout_regions` advertises at least one `table` layout box."""
    return any(
        isinstance(region, Mapping)
        and str(region.get("label") or "").casefold() == "table"
        for region in layout_regions
    )


def spatial_group_wrapped_identifiers(
    spans: Sequence[Mapping[str, Any]],
    layout_regions: Sequence[Mapping[str, Any]],
    width: int,
    height: int,
) -> list[PositionedSpan]:
    """Conservatively join vertically wrapped single-token identifiers in `[0..1000]` space.

    Keeps multi-word UI lines and `Key:` / `Value` controls separate. Joins only vertically
    adjacent single-token identifiers broken across two lines (such as `MOD::ALLOCATI` +
    `ONCONFIG` or `ExportBatch__profile__2025` + `0102030405`) inside one layout region, when
    the first line reaches the right edge of the image, or the right edge of its region and a
    third line reaches that edge too. Spans inside `table` regions are left out, because that
    content is read only as a table grid.
    """
    regions = normalize_layout_regions(layout_regions, width, height)

    def region_of(item: PositionedSpan) -> NormalizedRegion:
        for region in regions:
            if region.contains(item.cx, item.cy):
                return region
        return NormalizedRegion("", 0.0, 0.0, 1000.0, 1000.0)

    items: list[PositionedSpan] = []
    for span in spans:
        if not isinstance(span, Mapping):
            continue
        text = clean_text(str(span.get("text") or ""))
        if not text or is_icon_noise(text):
            continue
        box = _bbox(span.get("polygon") or ())
        if box is None:
            continue
        item = PositionedSpan(text, *box)
        if region_of(item).label.casefold() != "table":
            items.append(item)
    if not items:
        return []

    # Reading-order sort: top-to-bottom bands (1.5% height), left-to-right.
    items.sort(key=lambda it: (round(it.y1 / 15.0), it.x1))
    used = [False] * len(items)
    out: list[PositionedSpan] = []
    for i, first in enumerate(items):
        if used[i]:
            continue
        cur = PositionedSpan(first.text, first.x1, first.y1, first.x2, first.y2)
        home = region_of(cur)
        below = [
            j for j in range(i + 1, len(items))
            if not used[j]
            and -4.0 <= items[j].y1 - cur.y2 <= max(28.0, 0.9 * cur.height)
            and (min(cur.x2, items[j].x2) > max(cur.x1, items[j].x1)
                 or abs(cur.x1 - items[j].x1) <= 25.0)
        ]
        if below:
            j = min(below, key=lambda k: items[k].y1)
            nxt = items[j]
            t1, t2 = cur.text, nxt.text
            edge = home.x2 - 25.0
            at_wrap_boundary = cur.x2 >= 975.0 or (
                cur.x2 >= edge
                and any(k not in (i, j) and other.x2 >= edge and region_of(other) == home
                        for k, other in enumerate(items))
            )
            is_wrapped_ident = (
                at_wrap_boundary and region_of(nxt) == home
                and " " not in t1 and " " not in t2 and t1 != t2
                and not t1.endswith(":") and ":" not in t2
                and nxt.width <= 1.05 * cur.width
                and (
                    ("::" in t1 and t1[-1].isalnum() and t2[0].isalnum())
                    or ("__" in t1 and (t1[-1] == "_" or t1[-1].isdigit())
                        and t2.isdigit() and len(t2) >= 6)
                )
            )
            if is_wrapped_ident:
                cur = PositionedSpan(
                    t1 + t2,
                    min(cur.x1, nxt.x1),
                    min(cur.y1, nxt.y1),
                    max(cur.x2, nxt.x2),
                    max(cur.y2, nxt.y2),
                )
                used[j] = True
        out.append(cur)
    return out


def strip_chrome(
    items: Sequence[PositionedSpan],
    layout_regions: Sequence[Mapping[str, Any]],
    width: int,
    height: int,
    *,
    has_positions: bool = True,
) -> list[PositionedSpan]:
    """Strip client-agnostic UI chrome while preserving `header` and `footer` content regions."""
    if not items:
        return []

    regions = normalize_layout_regions(layout_regions, width, height) if has_positions else []
    lowers = [it.text.casefold() for it in items]

    has_office_ribbon = sum(1 for t in lowers if t in _OFFICE_RIBBON) >= 4
    has_collab_bar = sum(1 for t in lowers if t in _COLLAB_TOOLBAR) >= 3
    has_api_bar = sum(
        1 for t in lowers if t in _API_CLIENT_CHROME or _API_HEADERS_TAB.match(t)
    ) >= 3

    tracked_balloon_x: float | None = None
    if has_positions:
        balloon_xs = [
            it.x1 for it in items
            if _TRACKED_BALLOON.match(it.text) and it.x1 >= 600.0
        ]
        if len(balloon_xs) >= 2:
            tracked_balloon_x = min(balloon_xs) - 15.0

    bare_int_values: set[int] = set()
    for it in items:
        if _BARE_INT.match(it.text):
            val = int(re.sub(r"\D", "", it.text))
            if 1 <= val <= 50:
                bare_int_values.add(val)
    drop_bare_ints = len(bare_int_values) >= 4

    col_letter_idxs: set[int] = set()
    if has_positions:
        by_band: dict[int, list[tuple[int, str]]] = {}
        for idx, it in enumerate(items):
            if it.cy <= 250.0 and _BARE_COL_LETTER.match(it.text):
                by_band.setdefault(int(it.cy // 25.0), []).append((idx, it.text))
        for band_items in by_band.values():
            letters = {ch for _, ch in band_items}
            if len(letters) >= 4 and len(letters & _TOP_COL_LETTERS) >= 3:
                col_letter_idxs.update(idx for idx, _ in band_items)

    # Strip `number` regions only; preserve `header` and `footer` regions (titles and buttons).
    number_regions = [r for r in regions if r.label == "number"]

    kept: list[PositionedSpan] = []
    for idx, it in enumerate(items):
        txt = it.text
        low = txt.casefold()
        if is_icon_noise(txt):
            continue
        if _TIMESTAMP.match(txt) or _PAGINATION.match(txt):
            continue
        if idx in col_letter_idxs:
            continue
        if drop_bare_ints and _BARE_INT.match(txt):
            val = int(re.sub(r"\D", "", txt))
            if 1 <= val <= 50:
                continue
        if (has_positions and number_regions
                and any(region.contains(it.cx, it.cy) for region in number_regions)):
            continue
        if tracked_balloon_x is not None and it.x1 >= tracked_balloon_x:
            continue
        if has_office_ribbon and low in _OFFICE_RIBBON and (not has_positions or it.cy <= 260.0):
            continue
        if has_collab_bar and low in _COLLAB_TOOLBAR and (not has_positions or it.cy <= 160.0):
            continue
        if (has_api_bar and (low in _API_CLIENT_CHROME or _API_HEADERS_TAB.match(low))
                and (not has_positions or it.cy <= 230.0)):
            continue
        kept.append(it)
    return kept


def dedup_ordered(labels: Sequence[ScreenshotLabel]) -> list[ScreenshotLabel]:
    """Deduplicate screenshot labels in reading order using normalized plain text keys."""
    seen: set[str] = set()
    out: list[ScreenshotLabel] = []
    for label in labels:
        key = _plain(label.text)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(label)
    return out


def _clamp_norm(coord: float) -> float:
    return round(min(1.0, max(0.0, coord / 1000.0)), 4)


def process_positioned_spans(
    spans: Sequence[Mapping[str, Any]],
    layout_regions: Sequence[Mapping[str, Any]],
    width: int,
    height: int,
) -> list[ScreenshotLabel]:
    """Clean, join wrapped identifiers, strip UI chrome, and deduplicate positioned spans."""
    grouped = spatial_group_wrapped_identifiers(spans, layout_regions, width, height)
    cleaned = strip_chrome(grouped, layout_regions, width, height, has_positions=True)
    labels = [
        ScreenshotLabel(text=it.text, x=_clamp_norm(it.cx), y=_clamp_norm(it.cy))
        for it in cleaned
    ]
    return dedup_ordered(labels)


def process_fallback_lines(lines: Sequence[str]) -> list[ScreenshotLabel]:
    """Clean, strip positionless UI chrome, and deduplicate Docling OCR fallback lines."""
    items = [
        PositionedSpan(cleaned, 0.0, 0.0, 0.0, 0.0)
        for raw in lines
        if (cleaned := clean_text(str(raw))) and not is_icon_noise(cleaned)
    ]
    cleaned_items = strip_chrome(items, (), 0, 0, has_positions=False)
    return dedup_ordered([ScreenshotLabel(text=it.text) for it in cleaned_items])
