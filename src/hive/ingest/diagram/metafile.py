"""EMF and WMF pictures: their text records, with where each text stands in the picture.

A drawing program writes one line of text as several records, so runs that continue one another
in the same writing direction are joined. A copyright notice, and a number that stands alone in
the margin, are left out and listed. The line records are not read: such a picture has labels
only, and no edge.

EMF is the format of [MS-EMF], with the GDI+ text of [MS-EMFPLUS]; WMF is that of [MS-WMF].
"""
from __future__ import annotations

import math
import re
import struct
from collections.abc import Iterator
from dataclasses import dataclass

from hive.ingest.diagram.check import check_runs
from hive.ingest.diagram.model import Label, Page
from hive.ingest.images import metafile_format

# EMF record types.
_HEADER, _WINDOW_EXT, _WINDOW_ORG, _VIEWPORT_EXT, _VIEWPORT_ORG, _EOF = 1, 9, 10, 11, 12, 14
_SAVE, _RESTORE, _SET_WORLD, _MODIFY_WORLD, _SELECT, _COMMENT = 33, 34, 35, 36, 37, 70
_FONT, _TEXT_A, _TEXT_W, _SMALL_TEXT = 82, 83, 84, 108
_GLYPHS, _NO_RECT, _SMALL_CHARS, _PAIRS = 0x10, 0x100, 0x200, 0x2000
_EMF_PLUS_STRING = 0x401C
_WMF_TEXT, _WMF_EXT_TEXT = 0x0521, 0x0A32
_SIGNATURE = 0x464D4520
_PLACEABLE = 0x9AC6CDD7
# How far a run may stand from the end of a line to continue it, in text heights.
_BEFORE, _AFTER, _ASIDE = 0.5, 0.75, 0.1
# A wider distance between two runs of a line is a space, in text heights.
_SPACE = 0.15
_MARGIN = 0.05
_NOTICE = re.compile(r"(?:©|\(c\)|copyright).*\d{4}|all rights reserved", re.IGNORECASE)

# Where logical coordinates go: x' = m11*x + m21*y + dx, y' = m12*x + m22*y + dy.
_Matrix = tuple[float, float, float, float, float, float]
_IDENTITY: _Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


@dataclass(frozen=True)
class _State:
    world: _Matrix = _IDENTITY
    window_org: tuple[int, int] = (0, 0)
    window_ext: tuple[int, int] | None = None
    viewport_org: tuple[int, int] = (0, 0)
    viewport_ext: tuple[int, int] | None = None
    height: float = 12.0
    escapement: int = 0

    def device(self, x: float, y: float) -> tuple[float, float]:
        m11, m12, m21, m22, dx, dy = self.world
        x, y = m11 * x + m21 * y + dx, m12 * x + m22 * y + dy
        sx = sy = 1.0
        if self.window_ext and self.viewport_ext and all(self.window_ext):
            sx = self.viewport_ext[0] / self.window_ext[0]
            sy = self.viewport_ext[1] / self.window_ext[1]
        return ((x - self.window_org[0]) * sx + self.viewport_org[0],
                (y - self.window_org[1]) * sy + self.viewport_org[1])

    @property
    def frame(self) -> tuple:
        return (self.world, self.window_org, self.window_ext, self.viewport_org,
                self.viewport_ext, self.escapement)


@dataclass
class _Line:
    frame: tuple
    across: float
    end: float
    # Whether the record says where the line ends, or the end is a guess from its length.
    measured: bool
    x: float
    y: float
    text: str


class _Lines:
    """The runs of a picture, joined into lines in logical coordinates."""

    def __init__(self) -> None:
        self.found: list[_Line] = []

    def add(self, state: _State, x: float, y: float, text: str, advance: float | None) -> None:
        angle = math.radians(state.escapement / 10)
        along = x * math.cos(angle) - y * math.sin(angle)
        across = x * math.sin(angle) + y * math.cos(angle)
        height = max(abs(state.height), 1.0)
        measured = advance is not None
        width = len(text) * height / 2 if advance is None else advance
        for line in reversed(self.found):
            if (line.frame == state.frame and abs(line.across - across) <= _ASIDE * height
                    and -_BEFORE * height <= along - line.end <= _AFTER * height):
                if line.measured and along - line.end > _SPACE * height:
                    line.text += " "
                line.end, line.measured = along + width, measured
                line.text += text
                return
        device = state.device(x, y)
        self.found.append(_Line(state.frame, across, along + width, measured, *device, text))


def _page(lines: _Lines, left: float, top: float, width: float, height: float,
          gaps: list[tuple[str, str]]) -> Page:
    page = Page(1, "Picture")
    number = 0
    for line in lines.found:
        text = " ".join(line.text.replace("\0", " ").split())
        if not text:
            continue
        number += 1
        key = str(number)
        x = (line.x - left) / width if width else 0.0
        y = (line.y - top) / height if height else 0.0
        margin = min(x, y) < _MARGIN or max(x, y) > 1 - _MARGIN
        if _NOTICE.search(text):
            page.left_out(key, "text", "a copyright notice", text)
        elif margin and text.isdigit():
            page.left_out(key, "text", "a number alone in the margin: a page or slide number",
                          text)
        else:
            page.labels.append(Label(key, text, "text", x, y))
            page.recorded(key, "label", text)
    for at, (role, reason) in enumerate(gaps, 1):
        page.gap(f"gap-{at}", role, reason)
    return page


def _records(data: bytes, gaps: list[tuple[str, str]]) -> Iterator[tuple[int, bytes]]:
    """Each EMF record, up to the end of file record."""
    at = 0
    while at + 8 <= len(data):
        kind, size = struct.unpack_from("<II", data, at)
        if size < 8 or size % 4 or at + size > len(data):
            break
        yield kind, data[at:at + size]
        if kind == _EOF:
            return
        at += size
    gaps.append(("records", "the picture is cut off: its last records are not read"))


def _emf_text(kind: int, record: bytes) -> tuple[float, float, str | None, float | None]:
    """(x, y, text or None when it is written as glyph numbers, advance if the record says)."""
    if kind == _SMALL_TEXT:
        x, y, count, options = struct.unpack_from("<iiII", record, 8)
        at = 36 if options & _NO_RECT else 52
        wide = not options & _SMALL_CHARS
        raw = record[at:at + count * (2 if wide else 1)]
        text = raw.decode("utf-16-le" if wide else "cp1252", "replace")
        return x, y, None if options & _GLYPHS else text, None
    x, y, count, start, options = struct.unpack_from("<iiIII", record, 36)
    wide = kind == _TEXT_W
    raw = record[start:start + count * (2 if wide else 1)]
    text = raw.decode("utf-16-le" if wide else "cp1252", "replace")
    spacing = struct.unpack_from("<I", record, 72)[0]
    step = 2 if options & _PAIRS else 1
    advance = None
    if spacing and spacing + 4 * count * step <= len(record):
        advance = float(sum(struct.unpack_from(f"<{count * step}i", record, spacing)[::step]))
    return x, y, None if options & _GLYPHS else text, advance


def _emf_plus(record: bytes) -> Iterator[tuple[float, float, str]]:
    """The GDI+ strings that a comment record holds."""
    if len(record) < 16 or record[12:16] != b"EMF+":
        return
    end = min(len(record), 12 + struct.unpack_from("<I", record, 8)[0])
    at = 16
    while at + 12 <= end:
        kind, _, size, length = struct.unpack_from("<HHII", record, at)
        if size < 12:
            return
        body = record[at + 12:at + 12 + length]
        if kind == _EMF_PLUS_STRING and len(body) >= 28:
            count = struct.unpack_from("<I", body, 8)[0]
            x, y = struct.unpack_from("<ff", body, 12)
            yield x, y, body[28:28 + 2 * count].decode("utf-16-le", "replace")
        at += size


def _multiply(first: _Matrix, second: _Matrix) -> _Matrix:
    a11, a12, a21, a22, ax, ay = first
    b11, b12, b21, b22, bx, by = second
    return (a11 * b11 + a12 * b21, a11 * b12 + a12 * b22,
            a21 * b11 + a22 * b21, a21 * b12 + a22 * b22,
            ax * b11 + ay * b21 + bx, ax * b12 + ay * b22 + by)


def _read_emf(data: bytes) -> Page:
    if len(data) < 88 or struct.unpack_from("<I", data, 0)[0] != _HEADER \
            or struct.unpack_from("<I", data, 40)[0] != _SIGNATURE:
        raise ValueError("not an EMF picture")
    frame = struct.unpack_from("<4i", data, 24)
    device = struct.unpack_from("<ii", data, 72)
    millimetres = struct.unpack_from("<ii", data, 80)
    scale = [d / m / 100 if m else 0.0 for d, m in zip(device, millimetres, strict=True)]
    left, top = frame[0] * scale[0], frame[1] * scale[1]
    width, height = (frame[2] - frame[0]) * scale[0], (frame[3] - frame[1]) * scale[1]
    if width <= 0 or height <= 0:
        bounds = struct.unpack_from("<4i", data, 8)
        left, top, width, height = bounds[0], bounds[1], bounds[2] - bounds[0], \
            bounds[3] - bounds[1]

    state, saved = _State(), []
    fonts: dict[int, tuple[float, int]] = {}
    lines = _Lines()
    plus: list[tuple[float, float, str]] = []
    gaps: list[tuple[str, str]] = []
    glyphs = 0
    for kind, record in _records(data, gaps):
        change: dict[str, object] = {}
        try:
            if kind in (_WINDOW_EXT, _WINDOW_ORG, _VIEWPORT_EXT, _VIEWPORT_ORG):
                name = {_WINDOW_EXT: "window_ext", _WINDOW_ORG: "window_org",
                        _VIEWPORT_EXT: "viewport_ext", _VIEWPORT_ORG: "viewport_org"}[kind]
                change[name] = struct.unpack_from("<ii", record, 8)
            elif kind == _SAVE:
                saved.append(state)
            elif kind == _RESTORE:
                back = -struct.unpack_from("<i", record, 8)[0]
                if 0 < back <= len(saved):
                    state = saved[-back]
                    del saved[-back:]
            elif kind == _SET_WORLD:
                change["world"] = struct.unpack_from("<6f", record, 8)
            elif kind == _MODIFY_WORLD:
                matrix = struct.unpack_from("<6f", record, 8)
                mode = struct.unpack_from("<I", record, 32)[0]
                change["world"] = (
                    _IDENTITY if mode == 1 else _multiply(matrix, state.world) if mode == 2
                    else _multiply(state.world, matrix) if mode == 3 else matrix)
            elif kind == _FONT:
                number, tall = struct.unpack_from("<Ii", record, 8)
                fonts[number] = abs(tall) or 12.0, struct.unpack_from("<i", record, 20)[0]
            elif kind == _SELECT:
                number = struct.unpack_from("<I", record, 8)[0]
                if number in fonts:
                    change.update(zip(("height", "escapement"), fonts[number], strict=True))
            elif kind in (_TEXT_A, _TEXT_W, _SMALL_TEXT):
                x, y, text, advance = _emf_text(kind, record)
                if text is None:
                    glyphs += 1
                elif text:
                    lines.add(state, x, y, text, advance)
            elif kind == _COMMENT:
                plus.extend(_emf_plus(record))
        except struct.error:
            gaps.append(("records", "a record is shorter than its content: it is not read"))
        if change:
            state = _State(**{**state.__dict__, **change})  # type: ignore[arg-type]
    # A picture written both ways holds each text twice, so GDI+ is read only on its own.
    if not lines.found and not glyphs:
        for x, y, text in plus:
            lines.add(_State(), x, y, text, None)
    if glyphs:
        gaps.append(("text", f"{glyphs} texts are written as glyph numbers, which are not read"))
    return _page(lines, left, top, width, height, list(dict.fromkeys(gaps)))


def _free(objects: dict[int, object], value: object) -> None:
    """Windows gives a new object the lowest free number."""
    number = 0
    while number in objects:
        number += 1
    objects[number] = value


def _wmf_header(data: bytes) -> tuple[int, tuple[int, ...] | None]:
    """(where the records start, the bounds that a placeable header gives)."""
    at, bounds = 0, None
    if len(data) >= 22 and struct.unpack_from("<I", data, 0)[0] == _PLACEABLE:
        bounds = struct.unpack_from("<4h", data, 6)
        at = 22
    if len(data) < at + 18 or struct.unpack_from("<H", data, at + 2)[0] != 9:
        raise ValueError("not a WMF picture")
    return at + 18, bounds


def _wmf_records(data: bytes, at: int,
                 gaps: list[tuple[str, str]]) -> Iterator[tuple[int, bytes]]:
    """(function, body) of each WMF record, up to the end of file record."""
    while at + 6 <= len(data):
        words, function = struct.unpack_from("<IH", data, at)
        if words < 3 or at + 2 * words > len(data):
            break
        if function == 0:
            return
        yield function, data[at + 6:at + 2 * words]
        at += 2 * words
    gaps.append(("records", "the picture is cut off: its last records are not read"))


def _wmf_text(function: int, body: bytes) -> tuple[float, float, str | None, float | None]:
    """As `_emf_text`, for the two WMF text records."""
    if function == _WMF_TEXT:
        count = struct.unpack_from("<H", body)[0]
        text = body[2:2 + count].decode("cp1252", "replace")
        y, x = struct.unpack_from("<hh", body, 2 + count + count % 2)
        return x, y, text, None
    y, x, count, options = struct.unpack_from("<hhHH", body)
    start = 16 if options & 0x0006 else 8
    text = body[start:start + count].decode("cp1252", "replace")
    spacing = start + count + count % 2
    advance = (float(sum(struct.unpack_from(f"<{count}h", body, spacing)))
               if len(body) >= spacing + 2 * count else None)
    return x, y, None if options & _GLYPHS else text, advance


def _read_wmf(data: bytes) -> Page:
    start, bounds = _wmf_header(data)
    origin, extent = (0, 0), None
    state = _State()
    objects: dict[int, object] = {}
    lines = _Lines()
    gaps: list[tuple[str, str]] = []
    for function, body in _wmf_records(data, start, gaps):
        try:
            if function in (0x020B, 0x020C):
                y, x = struct.unpack_from("<hh", body)
                if function == 0x020B:
                    origin = (x, y)
                else:
                    extent = (x, y)
            elif function == 0x02FB:
                tall, _, escapement = struct.unpack_from("<hhh", body)
                _free(objects, (abs(tall) or 12.0, escapement))
            elif function in (0x02FA, 0x02FC, 0x01F9, 0x0142, 0x00F7, 0x06FF):
                _free(objects, None)
            elif function == 0x012D:
                font = objects.get(struct.unpack_from("<H", body)[0])
                if isinstance(font, tuple):
                    state = _State(height=font[0], escapement=font[1])
            elif function == 0x01F0:
                objects.pop(struct.unpack_from("<H", body)[0], None)
            elif function in (_WMF_TEXT, _WMF_EXT_TEXT):
                x, y, written, advance = _wmf_text(function, body)
                if written is None:
                    gaps.append(("text", "text written as glyph numbers is not read"))
                else:
                    lines.add(state, x, y, written, advance)
        except struct.error:
            gaps.append(("records", "a record is shorter than its content: it is not read"))
    if extent and all(extent):
        left, top, width, height = origin[0], origin[1], extent[0], extent[1]
    elif bounds:
        left, top, width, height = bounds[0], bounds[1], bounds[2] - bounds[0], \
            bounds[3] - bounds[1]
    else:
        left, top = 0, 0
        width = max((line.x for line in lines.found), default=1) or 1
        height = max((line.y for line in lines.found), default=1) or 1
    return _page(lines, left, top, width, height, list(dict.fromkeys(gaps)))


def _runs(data: bytes, fmt: str) -> list[str]:
    """The text of each text record of a picture, as the content check reads it."""
    runs: list[str] = []
    plus: list[str] = []
    glyphs = False
    records = (_records(data, []) if fmt == "emf"
               else _wmf_records(data, _wmf_header(data)[0], []))
    texts = (_TEXT_A, _TEXT_W, _SMALL_TEXT) if fmt == "emf" else (_WMF_TEXT, _WMF_EXT_TEXT)
    for kind, record in records:
        try:
            if kind in texts:
                text = (_emf_text if fmt == "emf" else _wmf_text)(kind, record)[2]
                glyphs = glyphs or text is None
                if text:
                    runs.append(text)
            elif fmt == "emf" and kind == _COMMENT:
                plus += [text for _, _, text in _emf_plus(record)]
        except struct.error:
            continue
    return runs if runs or glyphs else plus


def read_metafile(data: bytes, fmt: str) -> Page:
    """The text of an `emf` or `wmf` picture as the labels of one page."""
    page = _read_emf(data) if fmt == "emf" else _read_wmf(data)
    check_runs(page, _runs(data, fmt))
    return page


def text_page(data: bytes) -> Page | None:
    """The page of a metafile whose text code reads. None for other bytes, for a broken
    metafile and for one with no readable text: only a rendering shows those."""
    fmt = metafile_format(data)
    if fmt is None:
        return None
    try:
        page = read_metafile(data, fmt)
    except ValueError:
        return None
    return page if page.labels else None
