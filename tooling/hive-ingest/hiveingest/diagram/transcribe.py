"""The pictures that code cannot read, for the session to transcribe, and what it read.

The session opens each picture by its path. Nothing here calls Claude. Each label that comes
back is checked against the text of the files and against what OCR reads in the picture: a
transcription with a label that is nowhere goes to a person.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from hiveingest import fingerprints, images, masking
from hiveingest import records as records_store
from hiveingest.diagram.labels import unfound
from hiveingest.diagram.publish import current, publish
from hiveingest.diagram.resolve import (
    CONTENT_CHOICE,
    DECORATION_CHOICE,
    PICTURE_OPTIONS,
    SECRET_WHY,
    WAIT_TRANSCRIPTION,
    Picture,
    reads_secret,
)
from hiveingest.diagram.state import DiagramState
from hiveingest.docling import ConversionError, ConverterUnavailable, DoclingReader
from hiveingest.excerpt import bounded
from hiveingest.extraction import RUNNING
from hiveingest.jobs import Job, JobStore
from hiveingest.ladder import (
    ACCEPT,
    CHECK,
    CHECK_SECOND_LOOK_OPTIONS,
    CODE,
    DECIDED,
    FAILED_CHECK,
    PERSON,
    PICTURE,
    REJECT,
    WAITING_CLAUDE,
    Decision,
    last_number,
)
from hiveingest.names import shown

KINDS = (DECORATION_CHOICE, "diagram", "table", "screenshot")
PENDING_LIMIT = 5
_PAGE_LIMIT = 20
_PLACES = 5
_CONTEXT_BYTES = 2000
_TEXT, _NODES, _EDGES, _ROWS = 500, 300, 600, 500
_WITHHELD = "withheld: the text around the picture reads like it holds credentials"


class TranscriptionError(ValueError):
    """A transcription that cannot be taken. Nothing changed."""


def _item(job: Job, picture: Picture) -> dict[str, object]:
    secret = picture.secret
    first = picture.places[0]

    def said(key: str) -> object:
        found = next((p[key] for p in picture.places if p.get(key)), None)
        return _WITHHELD if secret and found else found

    listed = [shown(p["path"]) + (f"#{p['figure']}" if "figure" in p else "")
              for p in picture.places]
    text = {"section": first.get("section"), "text_around": said("context"),
            "text_in_picture": said("found")}
    return {
        "id": picture.id, "view": shown(job.ledger_path.parent / str(picture.view)),
        "format": picture.format, "width": picture.width, "height": picture.height,
        "class": picture.classes,
        "places": {"count": len(listed), "listed": listed[:_PLACES],
                   "not_listed": max(0, len(listed) - _PLACES)},
        "caption": said("caption"), "alt": said("alt"),
        "context": bounded({k: v for k, v in text.items() if v}, _CONTEXT_BYTES),
        "why": (SECRET_WHY if secret else
                picture.decision.escalation if picture.decision
                and picture.decision.status == WAITING_CLAUDE else
                "it holds information" if picture.decision else
                "no judgment yet: say whether it is decoration")}


def pending_pictures(store: JobStore, job_id: str,
                     limit: int = PENDING_LIMIT) -> dict[str, object]:
    """The pictures that wait for the session, a few at a time. Never their bytes."""
    if not 0 < limit <= _PAGE_LIMIT:
        raise TranscriptionError(f"the limit must be 1 to {_PAGE_LIMIT}, got {limit}")
    job = store.load(job_id)
    resolved = current(job)
    waiting = [p for p in resolved.pictures.values()
               if p.state == WAIT_TRANSCRIPTION] if resolved else []
    return {"job": job_id, "count": len(waiting),
            "pictures": [_item(job, p) for p in waiting[:limit]],
            "not_listed": max(0, len(waiting) - limit)}


def _text(value: object, what: str, needed: bool = True) -> str:
    if value is None and not needed:
        return ""
    if not isinstance(value, str) or (needed and not value.strip()):
        raise TranscriptionError(f"{what} must be a text" + (" that is not empty" * needed))
    if len(value) > _TEXT:
        raise TranscriptionError(f"{what} is longer than {_TEXT} characters")
    return " ".join(value.split())


def _list(value: object, what: str, most: int) -> list:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > most:
        raise TranscriptionError(f"{what} must be a list of at most {most}")
    return value


def _checked(given: Mapping[str, Any], waiting: Mapping[str, Picture],
             taken: set[str]) -> tuple[Picture, dict[str, Any]]:
    identity = given.get("id")
    picture = waiting.get(str(identity))
    if picture is None:
        raise TranscriptionError(f"there is no picture {identity!r} waiting for transcription")
    if picture.id in taken:
        raise TranscriptionError(f"picture {picture.id} is given twice")
    taken.add(picture.id)
    kind = given.get("kind")
    if kind not in KINDS:
        raise TranscriptionError(f"{picture.id}: kind must be one of {', '.join(KINDS)}")
    reason = _text(given.get("reason"), f"{picture.id}: the reason")
    if (kind == DECORATION_CHOICE and picture.decision is not None
            and picture.decision.actor == PERSON):
        raise TranscriptionError(f"{picture.id}: a person said that it holds content")
    nodes: list[dict[str, str]] = []
    edges: list[dict[str, str]] = []
    rows: list[list[str]] = []
    labels = [_text(t, f"{picture.id}: a label")
              for t in _list(given.get("labels"), f"{picture.id}: labels", _NODES)]
    if kind == "diagram":
        for node in _list(given.get("nodes"), f"{picture.id}: nodes", _NODES):
            node = node if isinstance(node, Mapping) else {}
            name = _text(node.get("id"), f"{picture.id}: a node id")
            if any(n["id"] == name for n in nodes):
                raise TranscriptionError(f"{picture.id}: node id {name!r} is given twice")
            nodes.append({"id": name, "label": _text(node.get("label"),
                                                     f"{picture.id}: a node label")})
        if not nodes:
            raise TranscriptionError(f"{picture.id}: a diagram needs at least one node")
        names = {n["id"] for n in nodes}
        for edge in _list(given.get("edges"), f"{picture.id}: edges", _EDGES):
            edge = edge if isinstance(edge, Mapping) else {}
            ends = {end: str(edge.get(end)) for end in ("from", "to")}
            for end in ends.values():
                if end not in names:
                    raise TranscriptionError(f"{picture.id}: an edge end {end!r} names no node")
            edges.append({**ends, "label": _text(edge.get("label"),
                                                 f"{picture.id}: an edge label", needed=False)})
    elif kind == "table":
        for row in _list(given.get("rows"), f"{picture.id}: rows", _ROWS):
            cells = _list(row, f"{picture.id}: a row", _NODES)
            rows.append([_text(c, f"{picture.id}: a cell", needed=False) for c in cells])
        if not any(any(row) for row in rows):
            raise TranscriptionError(f"{picture.id}: a table needs rows with text")
    elif kind == "screenshot" and not labels:
        raise TranscriptionError(f"{picture.id}: a screenshot needs the labels that it shows")
    return picture, {"kind": kind, "reason": reason, "nodes": nodes, "edges": edges,
                     "rows": rows, "labels": labels}


@dataclass(frozen=True)
class _OcrParts:
    """What OCR read in a picture: loose lines, table grids, form fields, and optional converter
    metadata."""

    lines: list[str]
    tables: list[dict[str, Any]]
    forms: list[str]
    converter: dict[str, str] | None = None


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _table_cell(cell: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for sources, target in (
        (("row", "start_row_offset_idx"), "row"),
        (("col", "start_col_offset_idx"), "col"),
    ):
        for source in sources:
            number = _int(cell.get(source))
            if number is not None:
                out[target] = number
                break
    for span in ("row_span", "col_span"):
        number = _int(cell.get(span))
        if number is not None and number > 1:
            out[span] = number
    for flag in ("column_header", "row_header", "row_section"):
        if cell.get(flag) is True:
            out[flag] = True
    text = cell.get("text")
    out["text"] = "" if text is None else str(text)
    return out


def _cell_order(cell: Mapping[str, Any]) -> tuple[int, int, int]:
    row = _int(cell.get("row"))
    col = _int(cell.get("col"))
    if row is not None and col is not None:
        return (0, row, col)
    return (1, row if row is not None else 0, col if col is not None else 0)


def _infer_column_headers(cells: list[dict[str, Any]]) -> None:
    """When a reader omitted header flags, mark the first non-banner multi-column row as
    `column_header=True`."""
    if any(cell.get("column_header") is True for cell in cells):
        return
    by_row: dict[int, list[dict[str, Any]]] = {}
    for cell in cells:
        row = _int(cell.get("row"))
        if row is not None:
            by_row.setdefault(row, []).append(cell)
    for row_idx in sorted(by_row):
        row_cells = by_row[row_idx]
        non_empty = [c for c in row_cells if c["text"].strip()]
        if len(row_cells) >= 2 and len(non_empty) >= 2:
            for cell in row_cells:
                cell["column_header"] = True
            return


def normalize_reader_tables(raw_tables: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Normalize PaddleOCR-VL table grids to compact sorted `(row, col)` cells, omitting default
    keys and inferring `column_header=True` on the first non-banner multi-column row if omitted."""
    tables: list[dict[str, Any]] = []
    for table in raw_tables:
        if not isinstance(table, Mapping):
            continue
        raw_cells = table.get("cells")
        if raw_cells is None and isinstance(table.get("data"), Mapping):
            raw_cells = table["data"].get("table_cells")
        cells = [_table_cell(c) for c in (raw_cells or []) if isinstance(c, Mapping)]
        if not cells:
            continue
        cells.sort(key=_cell_order)
        _infer_column_headers(cells)
        entry: dict[str, Any] = {}
        for key in ("num_rows", "num_cols"):
            number = _int(table.get(key))
            if number is not None:
                entry[key] = number
        entry["cells"] = cells
        tables.append(entry)
    return tables


def _region_texts(regions: Sequence[Mapping[str, Any]]) -> list[str]:
    texts: list[str] = []
    for region in regions:
        if not isinstance(region, Mapping):
            continue
        text = region.get("text")
        if isinstance(text, str) and text.strip():
            texts.append(text)
    return texts


def _read_tables(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Each table that Docling saw in a picture, from its own `table_cells` fields,
    sorted in `(row, col)` reading order with default-valued cell keys omitted."""
    tables: list[dict[str, Any]] = []
    for table in document.get("tables") or []:
        if not isinstance(table, Mapping):
            continue
        data = table.get("data")
        if not isinstance(data, Mapping):
            continue
        cells = [_table_cell(c) for c in data.get("table_cells") or [] if isinstance(c, Mapping)]
        if not cells:
            continue
        cells.sort(key=_cell_order)
        entry: dict[str, Any] = {}
        for key in ("num_rows", "num_cols"):
            number = _int(data.get(key))
            if number is not None:
                entry[key] = number
        entry["cells"] = cells
        tables.append(entry)
    return tables


def _read_ocr(document: Mapping[str, Any],
              converter: dict[str, str] | None = None) -> _OcrParts:
    """Every text of a converted picture: its lines, the tables that Docling saw in it,
    and the fields of its forms."""
    lines = [str(text) for t in document.get("texts") or [] if (text := t.get("text"))]
    tables = _read_tables(document)
    forms: list[str] = []
    for kind in ("key_value_items", "form_items"):
        for item in document.get(kind) or []:
            forms += [str(text) for c in (item.get("graph") or {}).get("cells") or []
                      if (text := c.get("text"))]
    return _OcrParts(lines=lines, tables=tables, forms=forms, converter=converter)


def read_table_ocr(raw_bytes: bytes, reader: DoclingReader) -> _OcrParts:
    """Read a table picture via `POST /v1/picture/table` when `paddleocr_vl` is advertised,
    checking `finish_reason == 'stop'`, and falling back automatically to Docling when
    unavailable or on non-stop finish reasons or errors."""
    fallback_reason = ""
    if reader.has_feature("paddleocr_vl"):
        try:
            read = reader.read_picture_table(raw_bytes)
        except ConversionError as error:
            fallback_reason = str(error)
        else:
            if read.finish_reason != "stop":
                fallback_reason = (
                    f"paddleocr_vl returned finish_reason={read.finish_reason!r}"
                )
            else:
                tables = normalize_reader_tables(read.tables)
                lines = _region_texts(read.layout_regions)
                if tables or lines:
                    return _OcrParts(
                        lines=lines,
                        tables=tables,
                        forms=[],
                        converter=dict(read.converter),
                    )
                fallback_reason = "paddleocr_vl returned no table or text"
    data, extension = images.for_reader(raw_bytes)
    try:
        conversion = reader.convert(data, extension)
    except (ConversionError, ConverterUnavailable) as error:
        if fallback_reason:
            raise ConversionError(f"{fallback_reason}; Docling fallback failed: {error}") from error
        raise
    converter: dict[str, str] | None = None
    if conversion.converter.get("via") == "reader" or fallback_reason:
        converter = dict(conversion.converter)
        if fallback_reason:
            converter["fallback_reason"] = fallback_reason
    return _read_ocr(conversion.document, converter=converter)


def _ocr(job: Job, picture: Picture, reader: DoclingReader, *,
         prefer_table: bool = False) -> _OcrParts:
    raw_bytes = (job.ledger_path.parent / str(picture.view)).read_bytes()
    try:
        if prefer_table and reader.has_feature("paddleocr_vl"):
            return read_table_ocr(raw_bytes, reader)
        data, extension = images.for_reader(raw_bytes)
        conversion = reader.convert(data, extension)
    except ConversionError as error:
        raise TranscriptionError(
            f"{picture.id}: OCR could not read the picture, so its labels cannot be checked: "
            f"{masking.message(error)}") from error
    converter = (dict(conversion.converter)
                 if conversion.converter.get("via") == "reader" else None)
    return _read_ocr(conversion.document, converter=converter)


def _file_texts(job: Job, picture: Picture) -> list[str]:
    """Every text of the files that show the picture."""
    texts = picture.texts()
    for version in {p["version"] for p in picture.places if "version" in p}:
        file = job.ledger_path.parent / version / records_store.TEXT
        if file.is_file():
            # The line that names a diagram record is this package's, not the document's.
            texts.append("\n".join(line for line in file.read_text(encoding="utf-8").splitlines()
                                   if not line.startswith("Diagram: ")))
    return texts


class _Taking:
    def __init__(self, store: JobStore, job_id: str):
        self.store, self.job_id = store, job_id
        job = store.load(job_id)
        self.number = last_number(job.decisions)

    def decision(self, kind: str, picture: Picture, options: dict[str, str], ref: str,
                 about: str, disagreement_options: Sequence[str] | None = None) -> Decision:
        self.number += 1
        made = Decision.new(f"d-{self.number:04d}", kind, picture.paths, options,
                            disagreement_options)
        made.ref, made.about = ref, about
        made.view = str(self.store.directory / self.job_id / str(picture.view))
        return made

    def judged(self, picture: Picture, choice: str, reason: str) -> None:
        """Record what Claude, looking at the picture, says it is."""
        decision = picture.decision
        if decision is None:
            decision = self.decision(PICTURE, picture, PICTURE_OPTIONS, picture.sha256,
                                     f"is the picture {picture.id} decoration or content")
            decision.fingerprints = fingerprints.picture_fingerprints(picture.sha256, picture.dhash)
            decision.claude_answers(choice, reason)
        elif decision.status == WAITING_CLAUDE:
            if not decision.fingerprints:
                decision.fingerprints = fingerprints.picture_fingerprints(
                    picture.sha256, picture.dhash)
            decision.claude_answers(choice, reason)
        elif decision.status == DECIDED and decision.choice != choice:
            if not decision.fingerprints:
                decision.fingerprints = fingerprints.picture_fingerprints(
                    picture.sha256, picture.dhash)
            decision.claude_disputes(choice, reason)
        else:
            return
        self.store.save_decision(self.job_id, decision)

    def check(self, picture: Picture, number: int, missing: Sequence[str], secret: bool) -> None:
        listed = ", ".join(repr(label) for label in missing[:10])
        more = f" and {len(missing) - 10} more" if len(missing) > 10 else ""
        if secret:
            listed, more = f"{len(missing)} labels, withheld: they may hold credentials", ""
        why = f"labels that Claude read are nowhere in the files nor in OCR: {listed}{more}"
        if not secret:
            decision = self.decision(
                CHECK, picture, CHECK_SECOND_LOOK_OPTIONS, f"{picture.sha256}:{number}",
                f"the transcription of the picture {picture.id}", [ACCEPT, REJECT])
            decision.step(CODE, "escalated", why=why, check="labels found in the files",
                          state={"flagged_labels": list(missing)})
            decision.to_claude(why)
        else:
            decision = self.decision(CHECK, picture, {}, f"{picture.sha256}:{number}",
                                     f"the transcription of the picture {picture.id}")
            decision.step(CODE, "escalated", why=why, check="labels found in the files")
            decision.to_person(FAILED_CHECK, [ACCEPT, REJECT], why)
        self.store.save_decision(self.job_id, decision)


def transcribe_pictures(store: JobStore, job_id: str, reader: DoclingReader,
                        items: Sequence[Mapping[str, Any]]) -> dict[str, object]:
    """Take what the session read in pictures. All items are checked first: one bad item
    applies none."""
    if not items:
        raise TranscriptionError("give at least one picture")
    with RUNNING, store.locked(job_id):
        job = store.load(job_id)
        state = DiagramState(job.ledger_path.parent)
        resolved = current(job)
        waiting = {p.id: p for p in resolved.pictures.values()
                   if p.state == WAIT_TRANSCRIPTION} if resolved else {}
        taken: set[str] = set()
        checked = [_checked(given, waiting, taken) for given in items]
        content = [(p, t) for p, t in checked if t["kind"] != DECORATION_CHOICE]
        has_paddle = reader.has_feature("paddleocr_vl")

        def wants_table(picture: Picture, given: Mapping[str, Any]) -> bool:
            return (
                given["kind"] == "table"
                or picture.kind_hint == "table"
                or (picture.classes or {}).get("name") == "table"
            )

        if content and (not has_paddle or any(not wants_table(p, t) for p, t in content)):
            reader.require()
        # All pictures are read by OCR before anything is recorded.
        ocr = {p.id: _ocr(job, p, reader, prefer_table=wants_table(p, t)) for p, t in content}
        taking = _Taking(store, job_id)
        numbers = len(state.transcriptions()) + len(state.unmasked())
        for picture, given in checked:
            # What Claude and OCR read loses its secrets before anything keeps or compares it.
            raw_ocr = ocr.get(picture.id) or _OcrParts([], [], [])
            cells = [c for table in raw_ocr.tables for c in table["cells"] if c["text"]]
            found, masked = masking.reading(
                {**given, "ocr": [*raw_ocr.lines, *(c["text"] for c in cells), *raw_ocr.forms]})
            read = found.pop("ocr")
            for cell, text in zip(cells, read[len(raw_ocr.lines):][:len(cells)], strict=True):
                cell["text"] = text
            decorative = found["kind"] == DECORATION_CHOICE
            taking.judged(picture, DECORATION_CHOICE if decorative else CONTENT_CHOICE,
                          found["reason"])
            if decorative:
                continue
            numbers += 1
            labels = [n["label"] for n in found["nodes"]]
            labels += [e["label"] for e in found["edges"] if e["label"]]
            labels += [cell for row in found["rows"] for cell in row if cell] + found["labels"]
            missing = unfound(labels, _file_texts(job, picture), read)
            state.save_ocr(picture.sha256, read, raw_ocr.tables, converter=raw_ocr.converter)
            state.add_transcription({
                **found, "sha256": picture.sha256, "number": numbers,
                "checked": [len(labels) - len(missing), len(labels)],
                "masked": [{"location": location, "label": span.label, "detector": span.detector}
                           for location, span in masked]})
            if missing:
                taking.check(picture, numbers, missing, reads_secret(picture, found, read))
        resolved = publish(store, job_id)
        assert resolved is not None
        made = [resolved.pictures[p.sha256] for p, _ in checked]
        left = sum(1 for p in resolved.pictures.values() if p.state == WAIT_TRANSCRIPTION)
    return {"job": job_id, "transcribed": len(made),
            "pictures": [{"id": p.id, "state": p.state, "record": p.record} for p in made],
            "still_waiting": left}
