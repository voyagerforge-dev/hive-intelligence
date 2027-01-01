"""DoclingDocument JSON built by hand, in the shape Docling 2.156.0 writes it. Invented content."""
from __future__ import annotations

import base64


class Doc:
    def __init__(self, schema: str = "DoclingDocument", version: str = "1.12.0"):
        self.d: dict = {
            "schema_name": schema, "version": version, "name": "source",
            "body": {"self_ref": "#/body", "children": [], "label": "unspecified",
                     "content_layer": "body"},
            "furniture": {"self_ref": "#/furniture", "children": [], "label": "unspecified",
                          "content_layer": "furniture"},
            "groups": [], "texts": [], "tables": [], "pictures": [],
            "key_value_items": [], "form_items": [], "pages": {},
        }

    def _add(self, kind: str, node: dict, parent: dict | None) -> dict:
        parent = parent or self.d["body"]
        node = {"self_ref": f"#/{kind}/{len(self.d[kind])}", "parent": {"$ref": parent["self_ref"]},
                "children": [], "content_layer": "body", "prov": [], **node}
        self.d[kind].append(node)
        parent["children"].append({"$ref": node["self_ref"]})
        return node

    def group(self, label: str, name: str = "group", parent: dict | None = None,
              layer: str = "body") -> dict:
        return self._add("groups", {"label": label, "name": name, "content_layer": layer}, parent)

    def text(self, text: str, label: str = "text", parent: dict | None = None,
             layer: str = "body", page: int | None = None, **more: object) -> dict:
        prov = [{"page_no": page}] if page else []
        return self._add("texts", {"label": label, "text": text, "orig": text,
                                   "content_layer": layer, "prov": prov, **more}, parent)

    def heading(self, text: str, level: int = 1, parent: dict | None = None,
                **more: object) -> dict:
        return self.text(text, "section_header", parent, level=level, **more)

    def table(self, rows: list[list[str]], parent: dict | None = None, layer: str = "body",
              page: int | None = None) -> dict:
        grid = [[{"text": cell, "column_header": number == 0, "row_header": False,
                  "start_row_offset_idx": number, "start_col_offset_idx": column,
                  "row_span": 1, "col_span": 1}
                 for column, cell in enumerate(row)] for number, row in enumerate(rows)]
        data = {"grid": grid, "table_cells": [c for r in grid for c in r], "num_rows": len(rows),
                "num_cols": len(rows[0]) if rows else 0}
        prov = [{"page_no": page}] if page else []
        return self._add("tables", {"label": "table", "data": data, "captions": [],
                                    "content_layer": layer, "prov": prov}, parent)

    def picture(self, content: bytes | None = b"pixels", size: tuple[int, int] = (300, 200),
                parent: dict | None = None, layer: str = "body",
                caption: str | None = None, kind: tuple[str, float] | None = None) -> dict:
        image = None
        if content is not None:
            image = {"mimetype": "image/png", "size": {"width": size[0], "height": size[1]},
                     "uri": "data:image/png;base64," + base64.b64encode(content).decode()}
        node = self._add("pictures", {"label": "picture", "image": image, "captions": [],
                                      "content_layer": layer}, parent)
        if kind:
            # As Docling 2.156.0 writes the answer of its picture classifier.
            node["annotations"] = [{"kind": "classification",
                                    "provenance": "DocumentPictureClassifier",
                                    "predicted_classes": [{"class_name": kind[0],
                                                           "confidence": kind[1]}]}]
        if caption:
            text = self.text(caption, "caption", node, layer)
            node["captions"].append({"$ref": text["self_ref"]})
        return node

    def furniture(self, name: str = "page header") -> dict:
        return self.group("section", name, self.d["furniture"], "furniture")

    def page(self, number: int) -> None:
        self.d["pages"][str(number)] = {"page_no": number}

    def json(self) -> dict:
        return self.d
