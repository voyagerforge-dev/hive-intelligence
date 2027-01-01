"""Extraction: from the claimed files of a job to document records.

Each file is read once. Those bytes are checked for a credential, compared with the ledger,
counted by the probe and only then sent to Docling, a Word file with its tracked changes
marked. What comes back to the caller is ids,
counts and short lists, with the left-out elements and the gaps first. A file that cannot be
extracted goes to the catch-all with the reason, and a later run tries it again.
"""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import yaml

from hive.ingest import extraction, ledger, masking
from hive.ingest import records as store_files
from hive.ingest.bloat.clean import clean
from hive.ingest.bloat.clean import counts as bloat_counts
from hive.ingest.docling import ConversionError, DoclingReader
from hive.ingest.document import render
from hive.ingest.document.probe import ProbeError, decoded, probe
from hive.ingest.document.record import RENDERING, Record, build
from hive.ingest.document.tracked import Tracked, counts, mark
from hive.ingest.extraction import ExtractError, Failed, Identity
from hive.ingest.jobs import JobStore
from hive.ingest.names import shown
from hive.ingest.records import Records
from hive.ingest.selection import claimant, extractable, waiting_for_a_reader

__all__ = ["ExtractError", "extract_documents"]


def _upload(data: bytes, fmt: str) -> tuple[bytes, str]:
    """What Docling is sent, and as which format.

    Docling reads plain text only as Markdown, which would take characters of the text for
    markup. In a code block the text stays as it is written.
    """
    if fmt not in ("markdown", "text"):
        return data, fmt
    text = decoded(data)
    if fmt == "text":
        text = render.fenced(text)
    return text.encode("utf-8"), "markdown"


def _json_document(data: bytes, entry: ledger.Entry) -> dict[str, object]:
    """Build a minimal DoclingDocument for a valid JSON file pinned to the document handler."""
    source = decoded(data)
    json.loads(source)
    text = source.replace("\r\n", "\n").replace("\r", "\n").removesuffix("\n")
    stem = Path(shown(entry["path"])).stem.strip() or "Document"
    return {
        "schema_name": "DoclingDocument",
        "version": "1.0.0",
        "name": stem,
        "body": {
            "self_ref": "#/body",
            "children": [{"$ref": "#/texts/0"}, {"$ref": "#/texts/1"}],
            "content_layer": "body",
            "label": "unspecified",
        },
        "furniture": {
            "self_ref": "#/furniture",
            "children": [],
            "content_layer": "furniture",
            "label": "unspecified",
        },
        "groups": [],
        "texts": [
            {
                "self_ref": "#/texts/0",
                "parent": {"$ref": "#/body"},
                "children": [],
                "content_layer": "body",
                "label": "section_header",
                "level": 1,
                "text": stem,
                "orig": stem,
                "prov": [],
            },
            {
                "self_ref": "#/texts/1",
                "parent": {"$ref": "#/body"},
                "children": [],
                "content_layer": "body",
                "label": "code",
                "text": text,
                "orig": text,
                "prov": [],
            },
        ],
        "tables": [],
        "pictures": [],
        "key_value_items": [],
        "form_items": [],
        "pages": {},
    }


def _extract(root: Path, entry: ledger.Entry, base: str,
             reader: DoclingReader) -> tuple[Record, dict[str, str], str, int]:
    data = extraction.read_file(root, entry)
    fmt = str(entry["format"])
    try:
        counted = probe(data, fmt)
        sent, tracked = data, Tracked()
        if fmt == "json":
            document = _json_document(data, entry)
            record = build(document, base, fmt, counted, (), tracked)
            return record, {"via": "json-native"}, "success", len(data)
        if fmt == "docx":
            marked = mark(data)
            sent, tracked = marked.data, marked.tracked
        conversion = reader.convert(*_upload(sent, fmt))
        record = build(conversion.document, base, fmt, counted, conversion.errors, tracked)
    except (ProbeError, ConversionError) as error:
        raise Failed(str(error)) from error
    except (KeyError, IndexError, TypeError, ValueError, AttributeError, RecursionError) as error:
        raise Failed(f"the record could not be built: {type(error).__name__}: {error}") from error
    return record, conversion.converter, conversion.status, len(data)


def _write(records: Records, namespace: str, identity: Identity, files: Sequence[ledger.Entry],
           extracted: tuple[Record, dict[str, str], str, int]) -> Path:
    record, converter, status, size = extracted
    document = identity.record_id(namespace)
    first = files[0]
    states = Counter(str(e["state"]) for e in record.elements)
    source = {
        "files": [shown(e["path"]) for e in files], "sha256": first["sha256"], "size": size,
        "format": first["format"], "family": shown(first["family"]),
        "file_version": first["file_version"],
    }
    header = {
        "type": "document-record", "id": document, "version": identity.version, "cite": record.base,
        "source": source, "converter": converter, "reader_status": status,
        "extracted": datetime.now(UTC).isoformat(timespec="seconds"),
        "checked": record.checked,
        "elements": {state: states[state] for state in ledger.ELEMENT_STATES},
        "tracked_changes": counts(record.elements),
        "text_bytes": record.text_bytes,
        "anchors": record.anchors,
        "sections": record.sections, "tables": record.tables, "figures": record.figures,
    }
    front = {"type": "document", "id": document, "version": identity.version,
             "source_files": source["files"], "sha256": source["sha256"], "converter": converter}
    return records.write(namespace, identity.name, identity.version, {
        store_files.RECORD: store_files.header_text(header),
        store_files.TEXT: f"---\n{yaml.safe_dump(front, sort_keys=False, allow_unicode=True)}"
                          f"---\n\n{record.markdown}",
        store_files.ROWS: store_files.lines(record.rows),
        store_files.LEDGER: store_files.lines(record.elements),
        store_files.BLOCKS: store_files.lines(record.blocks),
        store_files.DOCLING: json.dumps(record.document, ensure_ascii=False),
    })


def _row(records: Records, version: Path) -> dict[str, object]:
    header, elements = records.header(version), records.elements(version)
    states = Counter(str(e["state"]) for e in elements)
    return {
        "document": header["cite"], "path": header["source"]["files"][0],
        "sections": len(header["sections"]), "tables": len(header["tables"]),
        "table_rows": sum(t["rows"] for t in header["tables"]), "figures": len(header["figures"]),
        "tracked_changes": counts(elements),
        "left_out": states[ledger.LEFT_OUT], "gaps": states[ledger.GAP],
        "via": header["converter"]["via"],
        "directory": version.relative_to(records.job).as_posix(),
    }


def _kind(entry: ledger.Entry) -> str | None:
    return "doc" if extractable(entry) else None


def extract_documents(store: JobStore, job_id: str, reader: DoclingReader,
                      namespace: str | None = None,
                      paths: Sequence[str] | None = None) -> dict[str, object]:
    """Make records for the files of a job that do not have one yet, and summarise them."""
    with extraction.RUNNING:
        job = store.load(job_id)
        records = Records(job.ledger_path.parent)
        namespace = extraction.namespace(job.ledger_path.parent, namespace)
        root = Path(str(job.record["root"]))
        identities = extraction.identities(job.entries, _kind)
        picked = extraction.chosen(job, paths, extractable, waiting_for_a_reader,
                                   "the document handler does not extract it")
        wanted = dict.fromkeys(identities[str(e["path"])] for e in picked)
        done = [i for i in wanted if (records.path(i.name, i.version)
                                      / store_files.RECORD).is_file()]
        waiting = [i for i in wanted if i not in done]
        needs_reader = any(
            str(e["format"]) != "json"
            for e in picked
            if identities[str(e["path"])] in waiting
        )
        if needs_reader:
            reader.require()

        made: list[Path] = []
        failed: list[dict[str, str]] = []
        secrets: list[dict[str, str]] = []
        checked: dict[str, list[int]] = {}
        mixed_places = 0
        for identity in waiting:
            with store.locked(job_id):
                copies = extraction.copies(store, job_id, identities, identity, extractable)
            if not copies:
                continue
            base = f"{identity.record_id(namespace)}@{identity.version}"
            try:
                extracted = _extract(root, copies[0], base, reader)
            except extraction.Credential as found:
                store.replace(job_id, {str(e["path"]): extraction.secret(e, found.kind,
                                                                         found.member)
                                       for e in copies[:1]})
                secrets.append({"path": shown(copies[0]["path"]), "kind": found.kind,
                                **({"member": shown(found.member)} if found.member else {})})
                continue
            except Failed as failure:
                reason = masking.message(shown(failure))
                store.replace(job_id, {
                    str(e["path"]): ledger.failed_entry(e, claimant(e), reason)
                    for e in copies})
                failed.extend({"path": shown(e["path"]), "reason": reason} for e in copies)
                continue
            with store.locked(job_id):
                copies = extraction.copies(store, job_id, identities, identity, extractable)
                if not copies:
                    continue
                target = _write(records, namespace, identity, copies, extracted)
            record = extracted[0]
            store.replace(job_id, {str(e["path"]): extraction.succeeded(e) for e in copies})
            made.append(target)
            mixed_places += record.mixed_places
            for what, (found_count, total) in record.checked.items():
                sums = checked.setdefault(what, [0, 0])
                sums[0] += found_count
                sums[1] += total

        # The rules of code see every record of the job: a header logo of one is bloat in all.
        with store.locked(job_id):
            clean(store.load(job_id))
        elements = [e for v in made for e in records.elements(v)]

        rows = sorted((_row(records, v) for v in made),
                      key=lambda r: (-int(str(r["gaps"])), str(r["document"])))
        unread = [{"path": shown(e["path"]), "reason": f"format {e['format']} is not extracted yet"}
                  for e in job.entries if waiting_for_a_reader(e)]
        states = Counter(str(e["state"]) for e in elements)

        def listed(state: str) -> dict[str, object]:
            return extraction.in_state(states[state], [e for e in elements if e["state"] == state],
                                       state)

        return {
            "job": job_id,
            "left_out": listed(ledger.LEFT_OUT),
            "gaps": listed(ledger.GAP),
            "namespace": namespace, "extracted": len(made),
            "already_extracted": len(done),
            "failed": extraction.short(failed, "files"),
            "credentials": extraction.short(secrets, "files"),
            "elements": {state: states[state] for state in ledger.ELEMENT_STATES},
            "tracked_changes": counts(elements),
            "bloat": bloat_counts(elements),
            "masked": dict(sorted(Counter(
                str(e["detector"]) for e in elements if e["kind"] == ledger.MASKED).items())),
            "checked": checked,
            "unsure_drawing_places": {
                "renderings_left_out": sum(e.get("reason") == RENDERING for e in elements),
                "mixed": mixed_places},
            "documents": extraction.short(rows, "listed"),
            "not_extracted_yet": extraction.short(unread, "files"),
            "records": shown(records.directory),
        }
