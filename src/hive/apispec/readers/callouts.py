"""Extension points that no standard format describes, handed over by a corpus plug-in.

The content is `{"callouts": [{"id", "type", "description", "input", "output"}, ...]}`, where
`input` and `output` map a field name to its type. An entry may hold more keys: the record
keeps the whole entry, and only entries that are equal as a whole share one record. A plug-in
leaves out what differs from copy to copy, such as a registration time.
"""
from __future__ import annotations

import json
from typing import Any

from hive.apispec.model import Callout, Parsed, Row, SourceDocument, Table


def _shown(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def read(parsed: Parsed, document: SourceDocument) -> None:
    content = document.content
    listed = content.get("callouts") if isinstance(content, dict) else None
    if not isinstance(listed, list):
        parsed.unparsed.append(f"{document.name}: no list of callouts")
        return
    for number, entry in enumerate(listed):
        if not isinstance(entry, dict) or not entry.get("id"):
            parsed.unparsed.append(f"{document.name}: callout {number} has no id")
            continue
        tables = []
        for key, title in (("input", "Input schema"), ("output", "Output schema")):
            value = entry.get(key)
            if isinstance(value, dict) and value:
                tables.append(Table(title, ("Field", "Type"),
                                    [Row((k, _shown(v))) for k, v in value.items()]))
        parsed.callouts.append(Callout(
            group=document.group, callout_id=str(entry["id"]),
            kind=str(entry.get("type") or "callout"),
            description=str(entry.get("description") or ""), tables=tables, blocks=[],
            source=entry, refs=[], file=document.name))
