"""Synthetic records in the on-disk layout that hive-ingest writes.

The contract with the real writer is tested in hive-ingest, which depends on this package. These
helpers exist so that a test here can put two versions of a record side by side.
"""
from __future__ import annotations

import json
from pathlib import Path

import yaml


def _lines(rows: list[dict]) -> str:
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)


def _write(directory: Path, files: dict[str, str]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (directory / name).write_text(content, encoding="utf-8")
    return directory


def document(root: Path, record: str, version: str, sections: list[tuple],
             *, extracted: str = "2026-01-01T00:00:00+00:00",
             ledger: list[dict] | None = None, front: list | None = None) -> Path:
    """Write a document record under the records root `root`.

    `sections` is a list of (level, number, title, anchor, blocks). A block is a paragraph, or
    ("table", columns, rows), or ("figure", sha256, caption, labels), or
    ("change", kind, text).
    """
    cite = f"{record}@{version}"
    heads, tables, rows, figures, elements, text = [], [], [], [], [], []
    changes: list[dict] = []
    parents: list[tuple[int, str]] = []

    def block(item, section: str) -> None:
        if isinstance(item, str):
            text.append(item)
            number = sum(e["kind"] == "text" for e in elements) + 1
            elements.append({"id": f"{cite}#p{number}", "kind": "text", "state": "recorded",
                             "section": section})
        elif item[0] == "table":
            _, columns, cells = item
            name = f"t{len(tables) + 1}"
            tables.append({"id": name, "cite": f"{cite}#{name}", "section": section,
                           "rows": len(cells), "columns": columns, "caption": None})
            shown = [f"Table {name} {{#{name}}}", "", "| row | " + " | ".join(columns) + " |",
                     "|---" * (len(columns) + 1) + "|"]
            for number, values in enumerate(cells, 1):
                rows.append({"id": f"{cite}#{name}.r{number}", "table": name, "row": number,
                             "section": section, "fields": dict(zip(columns, values, strict=True)),
                             "cells": list(values)})
                shown.append(f"| {name}.r{number} | " + " | ".join(values) + " |")
            text.append("\n".join(shown))
        elif item[0] == "figure":
            _, digest, caption, labels = item
            name = f"fig{len(figures) + 1:02d}"
            figures.append({"id": name, "cite": f"{cite}#{name}", "section": section,
                            "state": "gap", "reason": "the picture is kept, not read yet",
                            "image": {"sha256": digest}, "caption": caption, "text": labels})
            text.append(f"[[figure {name}]]\nCaption: {caption}")
            elements.append({"id": f"{cite}#{name}", "kind": "figure", "state": "gap",
                             "section": section, "reason": "the picture is kept, not read yet"})
        else:
            _, kind, changed = item
            number = len(changes) + 1
            changes.append({"id": f"{cite}#chg-{number}", "kind": "tracked change",
                            "state": "recorded", "section": section, "change": kind,
                            "author": "A Writer", "date": "2026-01-02", "text": changed})

    for item in front or []:
        block(item, "front-matter")
    for level, number, title, anchor, blocks in sections:
        while parents and parents[-1][0] >= level:
            parents.pop()
        heads.append({"id": anchor, "cite": f"{cite}#{anchor}", "number": number, "title": title,
                      "level": level, "parent": parents[-1][1] if parents else None})
        parents.append((level, anchor))
        elements.append({"id": f"{cite}#{anchor}", "kind": "section", "state": "recorded"})
        shown_title = f"{number} {title}" if number else title
        text.append(f"{'#' * min(level + 1, 6)} {shown_title} {{#{anchor}}}")
        for item in blocks:
            block(item, anchor)
    header = {
        "type": "document-record", "id": record, "version": version, "cite": cite,
        "source": {"files": [f"{record.rsplit('/', 1)[-1]} {version}.docx"], "sha256": "0" * 64},
        "extracted": extracted, "sections": heads, "tables": tables, "figures": figures,
    }
    front_matter = yaml.safe_dump({"type": "document", "id": record, "version": version})
    name = record.rsplit("/", 1)[-1]
    return _write(root / "documents" / name / version, {
        "record.yaml": yaml.safe_dump(header, sort_keys=False, allow_unicode=True),
        "text.md": f"---\n{front_matter}---\n\n" + "\n\n".join(text) + "\n",
        "rows.jsonl": _lines(rows),
        "ledger.jsonl": _lines(elements + changes + (ledger or [])),
    })


def mapping(root: Path, record: str, version: str, sheets: list[tuple],
            *, kind: str = "mapping", extracted: str = "2026-01-01T00:00:00+00:00") -> Path:
    """Write a mapping or table record. `sheets` is a list of (name, slug, rows), where a row is
    (row number, {column: value})."""
    cite = f"{record}@{version}"
    shown, rows, elements = [], [], []
    for name, slug, values in sheets:
        shown.append({"id": slug, "cite": f"{cite}#{slug}", "name": name, "state": "visible",
                      "rows": len(values), "headers": []})
        elements.append({"id": f"{cite}#{slug}", "kind": "sheet", "state": "recorded"})
        for number, fields in values:
            row_id = f"{cite}#{slug}.r{number}"
            rows.append({"id": row_id, "sheet": name, "row": number, "kind": "field",
                         "field": next(iter(fields.values())), "fields": fields})
            elements.append({"id": row_id, "kind": "row", "state": "recorded", "sheet": slug})
    header = {
        "type": f"{kind}-record", "id": record, "version": version, "cite": cite,
        "source": {"files": [f"{record.rsplit('/', 1)[-1]}.xlsx"], "sha256": "0" * 64},
        "extracted": extracted, "sheets": shown, "notes": [],
    }
    name = record.rsplit("/", 1)[-1]
    return _write(root / f"{kind}s" / name / version, {
        "record.yaml": yaml.safe_dump(header, sort_keys=False, allow_unicode=True),
        "rows.jsonl": _lines(rows),
        "ledger.jsonl": _lines(elements),
    })


def diagram(root: Path, record: str, version: str, nodes: dict[str, str],
            edges: list[tuple], *, labels: dict[str, str] | None = None) -> Path:
    """Write a diagram record. `edges` is a list of (id, from node, to node, label)."""
    cite = f"{record}@{version}"
    body = {
        "type": "diagram-record", "id": record, "version": version, "cite": cite,
        "kind": "diagram", "derivation": "exact", "source": {"files": ["flow.vsdx"]},
        "nodes": [{"id": key, "label": label} for key, label in nodes.items()],
        "edges": [{"id": key, "from": source, "to": target, "label": label, "arrow": "forward",
                   "derivation": "exact", "review": {"state": "not needed"}}
                  for key, source, target, label in edges],
        "labels": [{"id": key, "text": text, "role": "title"}
                   for key, text in (labels or {}).items()],
        "mermaid": "flowchart LR\n",
    }
    directory = root / "diagrams"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{record.rsplit('/', 1)[-1]}@{version}.yaml"
    path.write_text(yaml.safe_dump(body, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return path
