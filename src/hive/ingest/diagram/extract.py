"""The diagram run: read the drawings and pictures of a job and of its document records.

Each file that the diagram handler holds is read once. Its bytes are checked for a credential
and compared with the ledger first. The pictures of document records come from the records and
their source files, so a document needs its record first. What comes back to the caller is ids,
counts and short lists.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from hive.ingest import extraction, images, ledger, masking
from hive.ingest import records as records_store
from hive.ingest.diagram.collect import UNREADABLE, Source, read_file, read_record
from hive.ingest.diagram.judge import classify_pictures, reuse_pictures
from hive.ingest.diagram.model import LABELS_ONLY
from hive.ingest.diagram.publish import publish
from hive.ingest.diagram.resolve import (
    WAIT_TRANSCRIPTION,
    Picture,
    _classed,
    _gathered,
    _is_table,
    edge_counts,
    picture_counts,
)
from hive.ingest.diagram.screenshot import (
    ScreenshotLabel,
    clean_text,
    dedup_ordered,
    has_table_region,
    process_fallback_lines,
    process_positioned_spans,
)
from hive.ingest.diagram.state import LEDGER, RECORDS, DiagramState, Register
from hive.ingest.diagram.transcribe import (
    _read_ocr,
    _region_texts,
    read_table_ocr,
)
from hive.ingest.docling import ConversionError, ConverterUnavailable, DoclingReader
from hive.ingest.extraction import Credential, Failed, Identity
from hive.ingest.handlers.diagram import DiagramHandler
from hive.ingest.jobs import Job, JobStore
from hive.ingest.names import shown
from hive.ingest.records import Records
from hive.ingest.reference import ReferenceIndex, load_reference
from hive.ingest.selection import claimant, extractable, taken

# Formats of a document whose record may hold pictures.
_ILLUSTRATED = frozenset({"docx", "pptx", "pdf", "html", "markdown"})
_DIAGRAM_CLASSES = frozenset({
    "flow_chart", "engineering_drawing", "bar_chart", "line_chart",
    "pie_chart", "scatter_plot", "box_plot",
})
_SCREENSHOT_CLASSES = frozenset({"screenshot_from_computer", "screenshot_from_manual"})
_PHOTOGRAPHS = frozenset({"photograph"})
_PAGE_LIMIT = 100
_FAILURES: tuple[type[Exception], ...] = (Failed, *UNREADABLE)


class DiagramError(ValueError):
    """The request cannot be carried out as asked."""


def _drawn(entry: ledger.Entry) -> bool:
    return taken(entry) and claimant(entry) == DiagramHandler.name


def _groups(entries: Sequence[ledger.Entry], accepted,
            kind: str) -> dict[Identity, list[ledger.Entry]]:
    """The files of each content: what is read once. `kind` is that of their record ids."""
    named = extraction.identities(entries, lambda e: kind if accepted(e) else None)
    groups: dict[Identity, list[ledger.Entry]] = {}
    for entry in entries:
        identity = named.get(str(entry["path"]))
        if identity:
            groups.setdefault(identity, []).append(entry)
    return groups


def _chosen(job: Job, paths: Sequence[str] | None) -> set[str] | None:
    if paths is None:
        return None
    by_path = {shown(e["path"]): e for e in job.entries}
    refused = [f"{p}: not a file of job {job.record['job']}" if p not in by_path
               else f"{p}: neither the diagram nor the document handler reads it"
               for p in paths
               if p not in by_path or not (_drawn(by_path[p]) or extractable(by_path[p]))]
    if refused:
        raise DiagramError("; ".join(refused))
    return {str(by_path[p]["path"]) for p in paths}


class _Run:
    def __init__(self, store: JobStore, job: Job, namespace: str,
                 reference: ReferenceIndex | None = None):
        self.store, self.namespace = store, namespace
        self.reference = reference
        self.job_id = str(job.record["job"])
        self.root = Path(str(job.record["root"]))
        self.state = DiagramState(job.ledger_path.parent)
        self.records = Records(job.ledger_path.parent)
        self.known = self.state.sources()
        self.read = self.already = self.reused_from_reference = 0
        self.failed: list[dict[str, str]] = []
        self.secrets: list[dict[str, str]] = []

    def _keep(self, source: Source, **more: object) -> None:
        with self.store.locked(self.job_id):
            self.state.add_source({**source.kept(), **more})

    def _done(self, key: str, sha256: object) -> bool:
        held = self.known.get(key)
        return bool(held and held["sha256"] == sha256 and not held.get("failed"))

    def _excluded(self, entry: ledger.Entry, found: Credential) -> None:
        self.store.replace(self.job_id, {
            str(entry["path"]): extraction.secret(entry, found.kind, found.member)})
        self.secrets.append({"path": shown(entry["path"]), "kind": found.kind,
                             **({"member": shown(found.member)} if found.member else {})})

    def drawing(self, identity: Identity, files: list[ledger.Entry]) -> None:
        """One file of the diagram handler, with every copy of it."""
        first = files[0]
        key = f"file:{identity.name}@{identity.version}"
        if self._done(key, first["sha256"]):
            self.already += len(files)
            return
        fmt = str(first["format"])
        source = Source(self.state, key, [str(e["path"]) for e in files], str(first["sha256"]),
                        self.namespace)
        try:
            data = extraction.read_file(self.root, first)
            read_file(source, identity.name, identity.version, fmt, data)
        except Credential as found:
            self._excluded(first, found)
            return
        except _FAILURES as error:
            said = str(error) if isinstance(error, Failed) else f"{type(error).__name__}: {error}"
            reason = masking.message(shown(said))[:300]
            self.failed += [{"path": shown(e["path"]), "reason": reason} for e in files]
            if fmt == "pptx":
                # Its text is the document handler's: only the drawing is a gap.
                source = Source(self.state, key, source.paths, str(first["sha256"]),
                                self.namespace)
                source.gap("file", f"the slides cannot be read as diagrams: {reason}")
                self._keep(source, failed=True)
            else:
                self.store.replace(self.job_id, {
                    str(e["path"]): ledger.failed_entry(e, claimant(e), reason) for e in files})
            return
        self._keep(source)
        self.read += len(files)
        if fmt != "pptx":
            self.store.replace(self.job_id, {str(e["path"]): extraction.succeeded(e)
                                             for e in files if e.get("failed_handler")})

    def record(self, identity: Identity, files: list[ledger.Entry]) -> bool:
        """The pictures of one document record. Returns False when there is no record yet."""
        version = self.records.path(identity.name, identity.version)
        if not (version / records_store.RECORD).is_file():
            return False
        first = files[0]
        cite = f"{identity.record_id(self.namespace)}@{identity.version}"
        key = f"record:{cite}"
        if self._done(key, first["sha256"]):
            return True
        header = self.records.header(version)
        source = Source(self.state, key, header["source"]["files"], str(first["sha256"]),
                        self.namespace)
        try:
            data = extraction.read_file(self.root, first)
            read_record(source, self.records, version, identity.name,
                        str(first["format"]), data)
        except Credential as found:
            self._excluded(first, found)
        except _FAILURES as error:
            reason = masking.message(shown(f"{type(error).__name__}: {error}"))[:300]
            self.failed.append({"path": shown(first["path"]), "reason": reason})
            source = Source(self.state, key, source.paths, str(first["sha256"]), self.namespace)
            source.gap("pictures", f"the pictures of the document cannot be collected: {reason}")
            self._keep(source, failed=True)
        else:
            self._keep(source)
        return True

    def reuse(self) -> None:
        """Take the decisions that earlier jobs made about pictures that are new to this one,
        from the machine-local register and, when given, the published corpus reference."""
        register = Register(self.store, self.namespace)
        held = self.state.reused()
        job = self.store.load(self.job_id)
        decided = {d.ref for d in job.decisions}
        transcribed = {t["sha256"] for t in self.state.transcriptions()}
        for source in self.state.sources().values():
            for picture in source["pictures"]:
                sha256 = picture["sha256"]
                if sha256 in held or sha256 in decided or sha256 in transcribed:
                    continue
                earlier = register.find(sha256)
                if earlier and earlier["job"] != self.job_id:
                    self.state.add_reused(earlier)
                    held[sha256] = earlier
        if self.reference is not None:
            self.reused_from_reference += reuse_pictures(
                self.store, self.job_id, _gathered(self.state.sources()).values(), self.reference)


def _span_center(polygon: Sequence[Sequence[float]]) -> tuple[float | None, float | None]:
    """Center of a `[0..1000]` span polygon, normalized and clamped to `[0.0, 1.0]`."""
    if not polygon or any(len(pt) < 2 for pt in polygon):
        return None, None
    xs = [float(pt[0]) for pt in polygon]
    ys = [float(pt[1]) for pt in polygon]
    x = min(1.0, max(0.0, sum(xs) / len(xs) / 1000.0))
    y = min(1.0, max(0.0, sum(ys) / len(ys) / 1000.0))
    return round(x, 4), round(y, 4)


def _read_flat_diagram(picture: Picture, raw_bytes: bytes,
                       reader: DoclingReader) -> dict[str, Any] | None:
    """Read a flat raster diagram locally as labels-only (via `/v1/picture/positions` when
    `paddleocr_vl` is advertised, falling back to Docling OCR), masking every text before saving.
    None when no text could be read."""
    fallback_reason = ""
    raw_labels: list[dict[str, Any]] = []
    converter: dict[str, str] | None = None
    if reader.has_feature("paddleocr_vl"):
        try:
            pos = reader.read_picture_positions(raw_bytes)
        except ConversionError as error:
            fallback_reason = str(error)
        else:
            if pos.finish_reason != "stop":
                fallback_reason = f"paddleocr_vl returned finish_reason={pos.finish_reason!r}"
            else:
                converter = dict(pos.converter)
                for span in pos.spans:
                    text = " ".join(str(span.get("text") or "").split())
                    if not text:
                        continue
                    x, y = _span_center(span.get("polygon") or [])
                    entry: dict[str, Any] = {"text": text, "role": "text"}
                    if x is not None and y is not None:
                        entry["x"], entry["y"] = x, y
                    raw_labels.append(entry)
                seen = {lbl["text"] for lbl in raw_labels}
                for text in _region_texts(pos.layout_regions):
                    cleaned = " ".join(text.split())
                    if cleaned and cleaned not in seen:
                        raw_labels.append({"text": cleaned, "role": "text"})
                        seen.add(cleaned)
                if not raw_labels:
                    fallback_reason = "paddleocr_vl returned no text spans"
    if not raw_labels:
        try:
            data, extension = images.for_reader(raw_bytes)
            conversion = reader.convert(data, extension)
        except (ConversionError, ConverterUnavailable, OSError, ValueError):
            return None
        parts = _read_ocr(conversion.document)
        converter = dict(conversion.converter)
        if fallback_reason:
            converter["fallback_reason"] = fallback_reason
        cell_texts = [c["text"] for t in parts.tables for c in t["cells"] if c["text"]]
        for raw_text in [*parts.lines, *cell_texts, *parts.forms]:
            cleaned = " ".join(str(raw_text).split())
            if cleaned:
                raw_labels.append({"text": cleaned, "role": "text"})
    if not raw_labels:
        return None
    masked_payload, masked = masking.reading(
        {"ocr": [lbl["text"] for lbl in raw_labels]})
    masked_texts = masked_payload["ocr"]
    labels = [{"id": str(number), **lbl, "text": text} for number, (lbl, text)
              in enumerate(zip(raw_labels, masked_texts, strict=True), 1)]
    return {
        "sha256": picture.sha256, "kind": "labels", "derivation": LABELS_ONLY,
        "labels": labels, "texts": masked_texts, "tables": [],
        "converter": converter or {},
        "masked": [{"location": location, "label": span.label, "detector": span.detector}
                   for location, span in masked],
    }


def _read_table_picture(picture: Picture, raw_bytes: bytes,
                        reader: DoclingReader) -> dict[str, Any] | None:
    """Read a table picture locally via `POST /v1/picture/table` (falling back to Docling),
    masking every cell and text span before saving. None when no table text could be read."""
    try:
        parts = read_table_ocr(raw_bytes, reader)
    except (ConversionError, ConverterUnavailable, OSError, ValueError):
        return None
    cells = [c for table in parts.tables for c in table["cells"] if c["text"]]
    if not cells:
        return None
    masked_payload, masked = masking.reading(
        {"ocr": [*parts.lines, *(c["text"] for c in cells), *parts.forms]})
    read = masked_payload["ocr"]
    masked_lines = read[:len(parts.lines)]
    for cell, text in zip(cells, read[len(parts.lines):][:len(cells)], strict=True):
        cell["text"] = text
    return {
        "sha256": picture.sha256, "kind": "table", "derivation": "ocr",
        "tables": parts.tables, "lines": masked_lines, "texts": read,
        "converter": dict(parts.converter or {}),
        "masked": [{"location": location, "label": span.label, "detector": span.detector}
                   for location, span in masked],
    }


def _mask_screenshot_outputs(
    labels: Sequence[ScreenshotLabel],
    tables: list[dict[str, Any]],
) -> tuple[list[ScreenshotLabel], list[dict[str, Any]], list[str], list[dict[str, str]]]:
    """Mask every screenshot label and embedded table cell via `masking.reading`, then drop
    repeated labels."""
    label_texts = [lbl.text for lbl in labels]
    table_grids: list[dict[str, list[list[str]]]] = []
    placed_cells: list[tuple[int, int, int, dict[str, Any]]] = []
    overflow_cells: list[dict[str, Any]] = []
    for table_idx, table in enumerate(tables):
        for cell in table.get("cells") or []:
            cell["text"] = clean_text(str(cell.get("text") or ""))
        raw_cells = [c for c in table.get("cells") or [] if c["text"]]
        coords = [
            (c["row"], c["col"])
            for c in raw_cells
            if isinstance(c.get("row"), int) and not isinstance(c.get("row"), bool)
            and isinstance(c.get("col"), int) and not isinstance(c.get("col"), bool)
        ]
        row_map = {r: i for i, r in enumerate(sorted({r for r, _ in coords}))}
        col_map = {c: j for j, c in enumerate(sorted({c for _, c in coords}))}
        grid = [["" for _ in range(len(col_map))] for _ in range(len(row_map))]
        occupied: set[tuple[int, int]] = set()
        for cell in raw_cells:
            r, c = cell.get("row"), cell.get("col")
            if (isinstance(r, int) and not isinstance(r, bool)
                    and isinstance(c, int) and not isinstance(c, bool)):
                ri, ci = row_map[r], col_map[c]
                if (ri, ci) not in occupied:
                    grid[ri][ci] = str(cell["text"])
                    occupied.add((ri, ci))
                    placed_cells.append((table_idx, ri, ci, cell))
                    continue
            overflow_cells.append(cell)
        table_grids.append({"rows": grid})

    payload: dict[str, Any] = {
        "ocr": [*label_texts, *(str(c["text"]) for c in overflow_cells)],
    }
    if table_grids:
        payload["tables"] = table_grids
    masked_payload, masked_spans = masking.reading(payload)

    masked_ocr: list[str] = masked_payload["ocr"]
    masked_labels = dedup_ordered([
        replace(label, text=text)
        for label, text in zip(labels, masked_ocr[:len(label_texts)], strict=True)
    ])
    for cell, text in zip(overflow_cells, masked_ocr[len(label_texts):], strict=True):
        cell["text"] = text
    masked_tables = masked_payload.get("tables") or []
    for table_idx, ri, ci, cell in placed_cells:
        cell["text"] = masked_tables[table_idx]["rows"][ri][ci]

    all_texts = [
        *(label.text for label in masked_labels),
        *(str(c["text"]) for table in tables for c in table.get("cells") or [] if c.get("text")),
    ]
    masked_meta = [
        {"location": location, "label": span.label, "detector": span.detector}
        for location, span in masked_spans
    ]
    return masked_labels, tables, all_texts, masked_meta


def _read_screenshot_picture(picture: Picture, raw_bytes: bytes,
                             reader: DoclingReader) -> dict[str, Any] | None:
    """Read a content screenshot locally via `POST /v1/picture/positions` with deterministic
    post-processing, falling back to Docling OCR when `finish_reason != 'stop'` or on errors.
    When `layout_regions` includes a `table` box, the table content is read only as a grid.
    Masks all secrets before returning. None when no text, or no grid for a table, could be
    read."""
    fallback_reason = ""
    labels: list[ScreenshotLabel] = []
    tables: list[dict[str, Any]] = []
    converter: dict[str, str] | None = None
    if reader.has_feature("paddleocr_vl"):
        try:
            pos = reader.read_picture_positions(raw_bytes)
        except ConversionError as error:
            fallback_reason = str(error)
        else:
            if pos.finish_reason != "stop":
                fallback_reason = f"paddleocr_vl returned finish_reason={pos.finish_reason!r}"
            else:
                converter = dict(pos.converter)
                labels = process_positioned_spans(
                    pos.spans, pos.layout_regions, picture.width, picture.height,
                )
                if has_table_region(pos.layout_regions):
                    try:
                        grid = read_table_ocr(raw_bytes, reader)
                    except (ConversionError, ConverterUnavailable, OSError, ValueError):
                        return None
                    if not any(c["text"] for t in grid.tables for c in t["cells"]):
                        return None
                    tables = grid.tables
                    meta = grid.converter or {}
                    for key, name in (("endpoint", "table_endpoint"), ("model", "table_model"),
                                      ("fallback_reason", "table_fallback_reason")):
                        if meta.get(key):
                            converter[name] = meta[key]
                if not labels and not tables:
                    fallback_reason = "paddleocr_vl returned no screenshot text"
    if not labels and not tables:
        try:
            data, extension = images.for_reader(raw_bytes)
            conversion = reader.convert(data, extension)
        except (ConversionError, ConverterUnavailable, OSError, ValueError):
            return None
        parts = _read_ocr(conversion.document)
        converter = dict(conversion.converter)
        if fallback_reason:
            converter["fallback_reason"] = fallback_reason
        cell_texts = [c["text"] for t in parts.tables for c in t["cells"] if c["text"]]
        labels = process_fallback_lines([*parts.lines, *cell_texts, *parts.forms])
        tables = parts.tables
    if not labels and not tables:
        return None
    masked_labels, tables, all_texts, masked_meta = _mask_screenshot_outputs(labels, tables)
    label_entries: list[dict[str, Any]] = []
    for number, lbl in enumerate(masked_labels, 1):
        entry: dict[str, Any] = {"id": f"l{number}", "text": lbl.text, "role": "text"}
        if lbl.x is not None and lbl.y is not None:
            entry["x"], entry["y"] = lbl.x, lbl.y
        label_entries.append(entry)
    return {
        "sha256": picture.sha256, "kind": "screenshot", "derivation": "ocr",
        "labels": label_entries, "texts": all_texts, "tables": tables,
        "converter": converter or {},
        "masked": masked_meta,
    }


def _machine_read_pictures(store: JobStore, job_id: str, pictures: Sequence[Picture],
                           reader: DoclingReader | None, *,
                           flat_diagrams: bool | None) -> int:
    """Machine-read table pictures, content screenshots (via PaddleOCR-VL), and flat raster
    diagrams (as labels-only) locally without sending pixels to any external image API. The
    caller holds the job lock."""
    if reader is None:
        return 0
    has_paddle = reader.has_feature("paddleocr_vl")
    flat_mode = reader.is_unified() if flat_diagrams is None else flat_diagrams
    if not has_paddle and not flat_mode:
        return 0
    job = store.load(job_id)
    state = DiagramState(job.ledger_path.parent)
    existing = state.readings()
    read_count = 0
    for picture in pictures:
        if (picture.secret or picture.view is None or picture.state != WAIT_TRANSCRIPTION
                or picture.transcription is not None or picture.sha256 in existing):
            continue
        is_diagram = _classed(picture, _DIAGRAM_CLASSES) or (
            picture.kind_hint == "diagram"
            and not _classed(picture, _PHOTOGRAPHS | _SCREENSHOT_CLASSES))
        is_screenshot = (picture.kind_hint in ("screenshot", "form")
                         or _classed(picture, _SCREENSHOT_CLASSES))
        if _is_table(picture):
            read = _read_table_picture if has_paddle else None
        elif flat_mode and is_diagram:
            read = _read_flat_diagram
        elif has_paddle and flat_mode and (is_screenshot or flat_diagrams is not True):
            read = _read_screenshot_picture
        elif flat_diagrams is True:
            read = _read_flat_diagram
        else:
            read = None
        if read is None:
            continue
        raw_bytes = (store.directory / job_id / picture.view).read_bytes()
        reading = read(picture, raw_bytes, reader)
        if reading is None:
            continue
        state.save_ocr(picture.sha256, reading["texts"], reading["tables"],
                       converter=reading["converter"] or None)
        state.add_reading(reading)
        read_count += 1
    return read_count


def _in_state(elements: Sequence[Mapping[str, object]], state: str) -> dict[str, object]:
    found = [{k: v for k, v in e.items() if k != "text"} for e in elements if e["state"] == state]
    return {**extraction.short(found, "listed"),
            "all_of_them": f"list_diagram_elements with the state {state!r}"}


def extract_diagrams(store: JobStore, job_id: str, namespace: str | None = None,
                     paths: Sequence[str] | None = None, *,
                     reference: str | Path | ReferenceIndex | None = None,
                     reader: DoclingReader | None = None,
                     flat_diagrams: bool | None = None) -> dict[str, object]:
    """Read the drawings and pictures of a job that are not read yet, and summarise them."""
    ref_index = load_reference(reference)
    with extraction.RUNNING:
        job = store.load(job_id)
        records = Records(job.ledger_path.parent)
        namespace = extraction.namespace(job.ledger_path.parent, namespace)
        chosen = _chosen(job, paths)

        def wanted(files: list[ledger.Entry]) -> bool:
            return chosen is None or any(str(e["path"]) in chosen for e in files)

        records.hold(namespace)
        run = _Run(store, job, namespace, reference=ref_index)
        run.state.create()
        for identity, files in _groups(job.entries, _drawn, "diagram").items():
            if wanted(files):
                run.drawing(identity, files)
        waiting: list[dict[str, str]] = []
        for identity, files in _groups(store.load(job_id).entries, extractable, "doc").items():
            if wanted(files) and not run.record(identity, files):
                waiting += [{"path": shown(e["path"])} for e in files
                            if e["format"] in _ILLUSTRATED]
        with store.locked(job_id):
            run.reuse()
            resolved = publish(store, job_id)
            assert resolved is not None
            clip_counts = classify_pictures(store, job_id, resolved.pictures.values(), reader)
            if clip_counts["classified"]:
                resolved = publish(store, job_id)
                assert resolved is not None
            machine_read = _machine_read_pictures(
                store, job_id, list(resolved.pictures.values()), reader,
                flat_diagrams=flat_diagrams,
            )
            if machine_read:
                resolved = publish(store, job_id)
                assert resolved is not None
        elements = resolved.ledger
        states = Counter(str(e["state"]) for e in elements)
        rows = [{"path": shown(d["path"]),
                 "record": d["record"] and d["record"]["cite"],
                 "nodes": len(d["record"]["nodes"]) if d["record"] else 0,
                 "edges": len(d["record"]["edges"]) if d["record"] else 0}
                for d in resolved.drawings]
        return {
            "job": job_id,
            "left_out": _in_state(elements, ledger.LEFT_OUT),
            "gaps": _in_state(elements, ledger.GAP),
            "namespace": namespace, "read": run.read,
            "already_read": run.already,
            "failed": extraction.short(run.failed, "files"),
            "credentials": extraction.short(run.secrets, "files"),
            "elements": {state: states[state] for state in ledger.ELEMENT_STATES},
            "drawings": extraction.short(rows, "listed"),
            "edges": edge_counts(resolved.records),
            "pictures": picture_counts(resolved),
            **({"reused_from_reference": run.reused_from_reference}
               if ref_index is not None else {}),
            **({"clip_classified": clip_counts["classified"]}
               if clip_counts["classified"] else {}),
            **({"machine_read": machine_read} if machine_read else {}),
            "documents_waiting": {**extraction.short(waiting, "files"),
                                  "next": "extract_documents, then extract_diagrams again"},
            "records": shown(run.state.directory / RECORDS),
        }


def list_diagram_elements(store: JobStore, job_id: str, state: str | None = None,
                          offset: int = 0, limit: int = 20) -> dict[str, object]:
    """A page of the diagram ledger: every shape and picture and its state."""
    if state is not None and state not in ledger.ELEMENT_STATES:
        raise DiagramError(f"state must be one of {', '.join(ledger.ELEMENT_STATES)}")
    if offset < 0 or not 0 < limit <= _PAGE_LIMIT:
        raise DiagramError(f"offset must not be negative and limit must be 1 to {_PAGE_LIMIT}")
    held = DiagramState(store.load(job_id).ledger_path.parent)
    if not held.exists():
        raise DiagramError(f"job {job_id} has had no extract_diagrams run")
    found = [e for e in held.ledger() if state is None or e["state"] == state]
    page = [extraction.cut(element) for element in found[offset: offset + limit]]
    return {"job": job_id, "state": state, "count": len(found), "offset": offset,
            "elements": page, "not_listed": max(0, len(found) - offset - len(page)),
            "ledger": shown(held.directory / LEDGER)}
