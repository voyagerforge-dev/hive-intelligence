"""End-to-end and unit tests for local CLIP triage, PaddleOCR-VL table grids, `diagram/labels.py`
fixes, flat raster `labels-only` diagrams, and pre-writing unsure policies.

All fixtures are synthetic and all HTTP calls use `httpx.MockTransport` (zero live network)."""
from __future__ import annotations

import hashlib
import json
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from hive.gen.systemone import SystemOneTransient
from hive.ingest import queues
from hive.ingest.cli import main
from hive.ingest.diagram.extract import extract_diagrams, list_diagram_elements
from hive.ingest.diagram.labels import unfound
from hive.ingest.diagram.transcribe import pending_pictures, transcribe_pictures
from hive.ingest.docling import ConverterUnavailable, DoclingReader, LocalDocling
from hive.ingest.document.extract import extract_documents
from hive.ingest.extraction import list_elements
from hive.ingest.jobs import JobStore
from hive.ingest.ladder import RULE_WITHHELD_EDGE, RULE_WITHHELD_PICTURE
from hive.ingest.reader import ReaderClient
from hive.ingest.reference import build_reference, load_reference
from hive.ingest.routing import decide
from hive.ingest.scan import scan_folder
from hive.ingest.sheets.extract import extract_sheets
from hive.ingest.summary import coverage
from tests.ingest import builders as b
from tests.ingest import docxbuild as w
from tests.ingest import pictures as p
from tests.ingest import slidebuild as sl
from tests.ingest import xlsxbuild as x
from tests.ingest.doclingjson import Doc

FLOW = p.image((240, 240, 240), (600, 300))
TABLE_PIC = p.image((210, 220, 230), (640, 400))
LOGO = p.image((20, 30, 90), (200, 90))
ICON = p.image((90, 0, 0), (24, 24))
SCREEN = p.image((10, 20, 30), (640, 400))
CONTEXT = "The planner sends widget orders to the broker, as the picture shows."
SECRET_TOKEN = "ghp_" + "a1B2c3D4" * 5
SECRET_PASS = "Zk8#mQ2wRt"


def _mock_reader(
    *,
    docling: bool = True,
    clip: bool = True,
    paddleocr_vl: bool = True,
    docs: dict[bytes, dict] | None = None,
    classify: Any = None,
    table: Any = None,
    positions: Any = None,
    calls: list[str] | None = None,
) -> DoclingReader:
    """Build a `DoclingReader` backed by an in-memory `httpx.MockTransport` unified reader."""
    doc_map = docs or {}

    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request.url.path)
        if request.url.path == "/capabilities":
            return httpx.Response(200, json={
                "api_version": "1",
                "features": {
                    "docling": docling,
                    "clip": clip,
                    "paddleocr_vl": paddleocr_vl,
                },
                "versions": {
                    "docling": "2.156.0",
                    "clip": "openclip-vit-b-32-v1",
                    "paddleocr_vl": "paddleocr-vl-0.9b",
                    "layout": "pp-doclayout-l-v1",
                },
                "device": "cpu",
            })
        if request.url.path == "/v1/read/file":
            body = request.content
            for raw, doc in doc_map.items():
                if raw in body:
                    return httpx.Response(200, json={
                        "status": "success", "document": doc, "errors": [],
                    })
            fallback = Doc()
            fallback.text("Fallback Label")
            return httpx.Response(200, json={
                "status": "success", "document": fallback.json(), "errors": [],
            })
        if request.url.path == "/v1/picture/classify":
            reply = classify(request) if callable(classify) else classify
            if isinstance(reply, httpx.Response):
                return reply
            return httpx.Response(200, json=reply)
        if request.url.path == "/v1/picture/table":
            reply = table(request) if callable(table) else table
            if isinstance(reply, httpx.Response):
                return reply
            return httpx.Response(200, json=reply)
        if request.url.path == "/v1/picture/positions":
            reply = positions(request) if callable(positions) else positions
            if isinstance(reply, httpx.Response):
                return reply
            return httpx.Response(200, json=reply)
        return httpx.Response(404)

    client = ReaderClient("http://reader.invalid", transport=httpx.MockTransport(handler))
    return DoclingReader(client, LocalDocling(version=lambda: None))


def _word(path: Path, media: dict[str, bytes], text: str = CONTEXT,
          classes: dict[str, tuple[str, float]] | None = None) -> tuple[bytes, dict]:
    body = w.p("Landscape", style="Heading1") + w.p(text) + "".join(
        w.p(w.blip(rid)) for rid in media)
    data = w.docx(path, body, media=media).read_bytes()
    doc = Doc()
    doc.heading("Landscape")
    doc.text(text)
    for rid, content in media.items():
        doc.picture(content, (600, 300), kind=(classes or {}).get(rid))
    return data, doc.json()


def _never_jev():
    raise AssertionError("this test must not reach Jev")


def _records(store: JobStore, job: str) -> dict[str, dict]:
    found = (store.directory / job / "diagrams" / "records").glob("*.yaml")
    loaded = [yaml.safe_load(f.read_text(encoding="utf-8")) for f in found]
    return {r["id"] + "@" + r["version"]: r for r in loaded}


def _saved_ocr(store: JobStore, job: str, content: bytes) -> dict:
    name = f"{hashlib.sha256(content).hexdigest()}.json"
    return json.loads((store.directory / job / "diagrams" / "ocr" / name).read_text("utf-8"))


# -- 1. diagram/labels.py blind spot fixes --------------------------------------------------------

class TestLabelsFixes:
    def test_symbol_blind_spot_preserves_checkmarks_and_crosses(self):
        # Missing checkmark/cross symbols must never be silently ignored as empty.
        assert unfound(["✓", "✗"], [], ["Active"]) == ["✓", "✗"]
        assert unfound(["✔", "✘", "×"], [], []) == ["✔", "✘", "×"]
        # Equivalent semantic symbols match each other.
        assert unfound(["✓"], [], ["✔"]) == []
        assert unfound(["✗"], [], ["×"]) == []
        # Opposite symbols never match each other, even in long strings above fuzzy threshold.
        assert unfound(["✓"], [], ["✗"]) == ["✓"]
        assert unfound(["Active ✓"], [], ["Active"]) == ["Active ✓"]
        assert unfound(["Active ✓"], [], ["Active ✗"]) == ["Active ✓"]
        long_ok = "Warehouse Order Processing Status Active ✓"
        long_no = "Warehouse Order Processing Status Active ✗"
        assert unfound([long_ok], [], [long_no]) == [long_ok]
        assert unfound([long_ok], [], [long_ok.replace("✓", "✔")]) == []

    def test_sibling_id_fuzzy_blur_requires_exact_digit_tokens(self):
        # Sibling IDs differing only in digits must never fuzzy-match each other.
        assert unfound(["INV-10004"], [], ["INV-10007"]) == ["INV-10004"]
        assert unfound(["ORD_0818_03_8"], [], ["ORD_0818_03_32"]) == ["ORD_0818_03_8"]
        # Bag-of-words across unrelated OCR lines must not forge a missing coded ID.
        assert unfound(["ORD_0818_03_8"], [], ["ORD_0818_03_32", "Step 8"]) == ["ORD_0818_03_8"]
        assert unfound(["INV-10004"], [], ["INV-10007", "Line 10004"]) == ["INV-10004"]
        # Space-insensitive joined matching must not match a prefix of a longer number.
        assert unfound(["INV-10004"], [], ["INV-100045"]) == ["INV-10004"]
        # Exact matches and minor letter typos with identical digits still pass.
        assert unfound(["INV-10004"], [], ["INV-10004"]) == []
        assert unfound(["INV-10004"], [], ["INV10004"]) == []
        assert unfound(["INV-10004 Procssing"], [], ["INV-10004 Processing"]) == []
        assert unfound(["Widget W-12"], [], ["W-12", "Widget"]) == []


# -- 2. Local CLIP picture triage -----------------------------------------------------------------

def test_clip_settles_decoration_and_content_and_safe_defaults_unsure(tmp_path):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    data, doc = _word(root / "Design v1.0.docx", {
        "rId1": LOGO, "rId2": SCREEN, "rId3": FLOW, "rId4": ICON,
    })
    calls: list[str] = []
    # Distinguish pictures by size/call order: LOGO (decoration >=0.90), SCREEN (content >=0.90),
    # FLOW (unsure 0.62 < 0.90 -> safe default content). ICON is tiny (code-settled, never sent).
    replies = iter([
        {"label": "decoration", "probabilities": {"content": 0.05, "decoration": 0.95},
         "kind_hint": "logo", "model": "openclip-vit-b-32-v1"},
        {"label": "content", "probabilities": {"content": 0.92, "decoration": 0.08},
         "kind_hint": "screenshot", "model": "openclip-vit-b-32-v1"},
        {"label": "decoration", "probabilities": {"content": 0.38, "decoration": 0.62},
         "kind_hint": "photo", "model": "openclip-vit-b-32-v1"},
    ])
    reader = _mock_reader(
        docs={data: doc},
        paddleocr_vl=False,
        classify=lambda _: next(replies),
        calls=calls,
    )
    job = scan_folder(root, store)["job"]
    extract_documents(store, job, reader, namespace="acme")
    summary = extract_diagrams(store, job, reader=reader, flat_diagrams=False)
    assert summary["clip_classified"] == 3
    # ICON was code-settled (tiny) so only 3 pictures hit /v1/picture/classify.
    assert calls.count("/v1/picture/classify") == 3

    # Decide never needs Jev for any picture and ladder.verify() stays clean.
    decided = decide(store, job, _never_jev, reader=reader)
    assert decided["run"]["jev_asked"] == 0
    assert decided["ladder"]["waiting_for_claude"] == 0
    assert decided["ladder"]["person_queue"]["count"] == 0

    by_ref = {d.ref: d for d in store.load(job).decisions if d.kind == "picture"}
    logo_d = by_ref[hashlib.sha256(LOGO).hexdigest()]
    screen_d = by_ref[hashlib.sha256(SCREEN).hexdigest()]
    flow_d = by_ref[hashlib.sha256(FLOW).hexdigest()]

    assert (logo_d.actor, logo_d.choice) == ("code", "decoration")
    assert logo_d.steps[-1]["classifier"] == "clip"
    assert logo_d.steps[-1]["model"] == "openclip-vit-b-32-v1"
    assert logo_d.steps[-1]["safe_default"] is False

    assert (screen_d.actor, screen_d.choice) == ("code", "content")
    assert screen_d.steps[-1]["kind_hint"] == "screenshot"

    # Unsure picture (< 0.90) is safely defaulted to content, never dropped as decoration.
    assert (flow_d.actor, flow_d.choice) == ("code", "content")
    assert flow_d.steps[-1]["safe_default"] is True
    assert flow_d.steps[-1]["probabilities"]["decoration"] == 0.62

    # Two content pictures remain waiting (flat_diagrams=False), two decorations left out.
    assert pending_pictures(store, job)["count"] == 2
    elems = list_diagram_elements(store, job, state="left out", limit=20)["elements"]
    assert len(elems) == 2


def test_clip_never_sends_credential_flagged_or_reference_settled_pictures(tmp_path):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    data, doc = _word(
        root / "Secret v1.0.docx",
        {"rId1": FLOW},
        text=f"Admin password: {SECRET_PASS}",
    )
    calls: list[str] = []
    reader = _mock_reader(
        docs={data: doc},
        paddleocr_vl=False,
        classify={"label": "decoration", "probabilities": {"content": 0.01, "decoration": 0.99},
                  "kind_hint": "logo", "model": "openclip-vit-b-32-v1"},
        calls=calls,
    )
    job = scan_folder(root, store)["job"]
    extract_documents(store, job, reader, namespace="acme")
    extract_diagrams(store, job, reader=reader, flat_diagrams=False)
    decide(store, job, _never_jev, reader=reader)
    assert "/v1/picture/classify" not in calls
    # Credential-flagged picture preserves RULE_WITHHELD_PICTURE.
    pic_decisions = [d for d in store.load(job).decisions if d.kind == "picture"]
    assert len(pic_decisions) == 1
    assert pic_decisions[0].rule == RULE_WITHHELD_PICTURE
    assert pending_pictures(store, job)["count"] == 0


def test_clip_off_or_error_falls_back_to_jev_triage(tmp_path):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    data, doc = _word(root / "Design v1.0.docx", {"rId1": LOGO})
    reader = _mock_reader(
        docs={data: doc},
        clip=True,
        paddleocr_vl=False,
        classify=lambda _: httpx.Response(503, text="model busy"),
    )
    job = scan_folder(root, store)["job"]
    extract_documents(store, job, reader, namespace="acme")
    extract_diagrams(store, job, reader=reader, flat_diagrams=False)
    jev = b.BatchJev(lambda q, s: ("decoration", 0.97))
    summary = decide(store, job, jev, reader=reader)
    assert summary["run"]["jev_asked"] == 1
    (decision,) = [d for d in store.load(job).decisions if d.kind == "picture"]
    assert (decision.actor, decision.choice) == ("jev", "decoration")


# -- 3. PaddleOCR-VL table grids, header flags, finish_reason & masking -----------------------

def test_paddleocr_vl_table_grid_compact_sorted_reader_headers_and_masked(tmp_path):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    data, doc = _word(root / "Matrix v1.0.docx", {"rId1": TABLE_PIC})
    # Unsorted cells with a banner row 0, one header flag from the reader, and a secret!
    raw_table_reply = {
        "tables": [{
            "num_rows": 3,
            "num_cols": 3,
            "cells": [
                {"row": 2, "col": 2, "text": SECRET_TOKEN, "row_span": 1, "col_span": 1,
                 "column_header": False},
                {"row": 1, "col": 0, "text": "Service", "column_header": True},
                {"row": 0, "col": 0, "col_span": 3, "text": "Service Matrix"},
                {"row": 1, "col": 2, "text": "Token"},
                {"row": 1, "col": 1, "text": "Login"},
                {"row": 2, "col": 0, "text": "Planner"},
                {"row": 2, "col": 1, "text": f"Admin password: {SECRET_PASS}"},
            ],
        }],
        "layout_regions": [{"label": "title", "text": "Table 1"}],
        "finish_reason": "stop",
        "model": "paddleocr-vl-0.9b",
    }
    reader = _mock_reader(
        docs={data: doc},
        classify={"label": "content", "probabilities": {"content": 0.97, "decoration": 0.03},
                  "kind_hint": "table", "model": "openclip-vit-b-32-v1"},
        table=raw_table_reply,
    )
    job = scan_folder(root, store)["job"]
    extract_documents(store, job, reader, namespace="acme")
    summary = extract_diagrams(store, job, reader=reader)
    assert summary["machine_read"] == 1
    assert pending_pictures(store, job)["count"] == 0

    saved_ocr = _saved_ocr(store, job, TABLE_PIC)
    assert saved_ocr["converter"]["endpoint"] == "/v1/picture/table"
    assert saved_ocr["converter"]["model"] == "paddleocr-vl-0.9b"
    assert saved_ocr["converter"]["paddleocr_vl"] == "paddleocr-vl-0.9b"

    (table,) = saved_ocr["tables"]
    assert (table["num_rows"], table["num_cols"]) == (3, 3)
    # Cells sorted in (row, col) order, defaults omitted, only the reader's header flag kept,
    # and secrets masked before saving!
    assert table["cells"] == [
        {"row": 0, "col": 0, "col_span": 3, "text": "Service Matrix"},
        {"row": 1, "col": 0, "column_header": True, "text": "Service"},
        {"row": 1, "col": 1, "text": "Login"},
        {"row": 1, "col": 2, "text": "Token"},
        {"row": 2, "col": 0, "text": "Planner"},
        {"row": 2, "col": 1, "text": "Admin password: [masked]"},
        {"row": 2, "col": 2, "text": "[masked]"},
    ]
    # Machine-read table record published and document figure updated to recorded.
    recs = _records(store, job)
    assert len(recs) == 1
    rec = next(iter(recs.values()))
    assert rec["kind"] == "table"
    assert rec["converter"]["model"] == "paddleocr-vl-0.9b"
    assert rec["tables"] == saved_ocr["tables"]
    # Zero raw secret anywhere on disk in the job directory.
    disk = "\n".join(
        f.read_text(encoding="utf-8", errors="replace")
        for f in (store.directory / job).rglob("*")
        if f.is_file() and f.parent.name != "pictures"
    )
    assert SECRET_TOKEN not in disk and SECRET_PASS not in disk


@pytest.mark.parametrize("bad_reason", ["length", "repetition"])
def test_paddleocr_vl_non_stop_finish_reason_falls_back_to_docling(tmp_path, bad_reason):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    data, doc = _word(root / "Matrix v1.0.docx", {"rId1": TABLE_PIC})
    docling_ocr = Doc()
    docling_ocr.table([["Part", "Code"], ["Sprocket", "W-12"]])
    reader = _mock_reader(
        docs={data: doc, TABLE_PIC: docling_ocr.json()},
        classify={"label": "content", "probabilities": {"content": 0.96, "decoration": 0.04},
                  "kind_hint": "table", "model": "openclip-vit-b-32-v1"},
        table={
            "tables": [{"num_rows": 1, "num_cols": 1,
                        "cells": [{"row": 0, "col": 0, "text": "BAD LOOP"}]}],
            "layout_regions": [],
            "finish_reason": bad_reason,
            "model": "paddleocr-vl-0.9b",
        },
    )
    job = scan_folder(root, store)["job"]
    extract_documents(store, job, reader, namespace="acme")
    extract_diagrams(store, job, reader=reader)

    saved_ocr = _saved_ocr(store, job, TABLE_PIC)
    # Rejected loop output was discarded; Docling fallback supplied the clean table!
    assert "BAD LOOP" not in json.dumps(saved_ocr)
    assert f"finish_reason={bad_reason!r}" in saved_ocr["converter"]["fallback_reason"]
    assert [c["text"] for c in saved_ocr["tables"][0]["cells"]] == ["Part", "Code", "Sprocket", "W-12"]


_GRID_CELLS = [{"row": 0, "col": 0, "text": "Part"}, {"row": 0, "col": 1, "text": "Code"}]


def _table_reply(finish_reason="stop", cells=_GRID_CELLS, regions=()):
    return {
        "tables": [{"num_rows": 1, "num_cols": 2, "cells": cells}] if cells else [],
        "layout_regions": list(regions),
        "finish_reason": finish_reason,
        "model": "paddleocr-vl-0.9b",
    }


def _positions_reply(*texts):
    box = [[60, 30], [180, 30], [180, 90], [60, 90]]
    return {
        "layout_regions": [],
        "spans": [{"text": text, "polygon": box} for text in texts],
        "finish_reason": "stop",
        "model": "paddleocr-vl-0.9b",
    }


@pytest.mark.parametrize(("hint", "failed"), [
    ("table", httpx.Response(503, text="model busy")),
    ("table", _table_reply("repetition")),
    ("table", _table_reply(cells=[], regions=[{"label": "text", "text": "Loose line"}])),
    ("table", _table_reply(cells=[{"row": 0, "col": 0, "text": ""}])),
    ("table", {**_table_reply(), "tables": [{"data": {"table_cells": _GRID_CELLS}}]}),
    ("diagram", httpx.Response(503, text="model busy")),
    ("diagram", _positions_reply()),
], ids=["table-outage", "table-loop", "table-no-grid", "table-blank-grid", "table-other-shape",
        "flat-outage", "flat-no-text"])
def test_failed_machine_read_leaves_the_picture_waiting_and_a_later_run_reads_it(
    tmp_path, hint, failed,
):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    b.write(root / "grid.png", TABLE_PIC)
    replies = [failed]
    reader = _mock_reader(
        docling=False,
        classify={"label": "content", "probabilities": {"content": 0.96, "decoration": 0.04},
                  "kind_hint": hint, "model": "openclip-vit-b-32-v1"},
        table=lambda _: replies[-1],
        positions=lambda _: replies[-1],
    )
    job = scan_folder(root, store)["job"]
    first = extract_diagrams(store, job, namespace="acme", reader=reader)
    assert "machine_read" not in first
    assert pending_pictures(store, job)["count"] == 1
    (gap,) = list_diagram_elements(store, job, state="gap")["elements"]
    assert gap["reason"] == "waits for transcription"
    assert _records(store, job) == {}

    replies.append(_table_reply() if hint == "table" else _positions_reply("Order Planner"))
    second = extract_diagrams(store, job, namespace="acme", reader=reader)
    assert second["machine_read"] == 1
    assert pending_pictures(store, job)["count"] == 0
    (rec,) = _records(store, job).values()
    assert rec["kind"] == ("table" if hint == "table" else "labels")


def test_transcribe_pictures_uses_paddleocr_vl_table_when_advertised(tmp_path):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    b.write(root / "grid.png", TABLE_PIC)
    calls: list[str] = []
    reader = _mock_reader(
        clip=False,
        paddleocr_vl=True,
        table={
            "tables": [{
                "num_rows": 2,
                "num_cols": 2,
                "cells": [
                    {"row": 0, "col": 0, "text": "Part"},
                    {"row": 0, "col": 1, "text": "Status"},
                    {"row": 1, "col": 0, "text": "INV-10004"},
                    {"row": 1, "col": 1, "text": "✓"},
                ],
            }],
            "layout_regions": [],
            "finish_reason": "stop",
            "model": "paddleocr-vl-0.9b",
        },
        calls=calls,
    )
    job = scan_folder(root, store)["job"]
    extract_diagrams(store, job, namespace="acme", reader=reader, flat_diagrams=False)
    (pic,) = pending_pictures(store, job)["pictures"]
    transcribe_pictures(store, job, reader, [{
        "id": pic["id"], "kind": "table", "reason": "parts status table",
        "rows": [["Part", "Status"], ["INV-10004", "✔"]],
    }])
    assert "/v1/picture/table" in calls
    assert queues.pending(store, job)["count"] == 0
    saved_ocr = _saved_ocr(store, job, TABLE_PIC)
    assert saved_ocr["converter"]["model"] == "paddleocr-vl-0.9b"
    assert not any("column_header" in cell for cell in saved_ocr["tables"][0]["cells"])


# -- 4. Flat raster diagrams as labels-only with #edges gap ---------------------------------------

def test_flat_raster_diagram_saves_as_labels_only_with_edges_gap(tmp_path):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    data, doc = _word(root / "Arch v1.0.docx", {"rId1": FLOW})
    reader = _mock_reader(
        docs={data: doc},
        classify={"label": "content", "probabilities": {"content": 0.94, "decoration": 0.06},
                  "kind_hint": "diagram", "model": "openclip-vit-b-32-v1"},
        positions={
            "layout_regions": [],
            "spans": [
                {"text": "Order Planner", "polygon": [[60, 30], [180, 30], [180, 90], [60, 90]]},
                {"text": "Warehouse Broker",
                 "polygon": [[360, 120], [540, 120], [540, 180], [360, 180]]},
                {"text": f"API token: {SECRET_TOKEN}",
                 "polygon": [[60, 210], [240, 210], [240, 240], [60, 240]]},
            ],
            "finish_reason": "stop",
            "model": "paddleocr-vl-0.9b",
        },
    )
    job = scan_folder(root, store)["job"]
    extract_documents(store, job, reader, namespace="acme")
    summary = extract_diagrams(store, job, reader=reader)
    assert summary["machine_read"] == 1
    assert pending_pictures(store, job)["count"] == 0

    recs = _records(store, job)
    assert len(recs) == 1
    rec = next(iter(recs.values()))
    assert rec["kind"] == "labels"
    assert rec["derivation"] == "labels-only"
    assert rec["edges"] == []
    assert rec["converter"]["endpoint"] == "/v1/picture/positions"
    assert [lbl["text"] for lbl in rec["labels"]] == [
        "Order Planner", "Warehouse Broker", "API token: [masked]",
    ]
    assert rec["labels"][0]["x"] == 0.12 and rec["labels"][0]["y"] == 0.06

    # #edges is recorded honestly as a gap in the diagram ledger.
    gaps = list_diagram_elements(store, job, state="gap")["elements"]
    assert len(gaps) == 1
    assert gaps[0]["id"].endswith("#edges") and gaps[0]["kind"] == "edges"
    assert "labels only" in gaps[0]["reason"]

    # Document figure now points at the labels-only diagram record.
    doc_elems = list_elements(store, job, "acme/doc/arch@v1.0")["elements"]
    (figure,) = [e for e in doc_elems if e["kind"] == "figure"]
    assert figure["state"] == "recorded" and figure["diagram"] == rec["cite"]
    assert coverage(store, job)["diagrams"]["pictures"]["outcomes"]["labels only"] == 1


# -- 5. Unsure routing/sheets -> person queue & unsure geometric edges -> unverified --------------

def test_no_prewriting_llm_routes_unsure_routing_and_sheets_to_person_queue(tmp_path):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    b.write(root / "ambig.csv", "Alpha,Beta\n1,2\n")
    b.excel(root / "old.xls", None)
    # A sheet with an unsure title-row question (single filled cell in the field column).
    x.save(root / "map.xlsx", {
        "Fields": x.worksheet(x.data([
            ["Source Field", "Target Field"],
            ["Order Section", None],
            ["order_id", "ord_id"],
            ["status", "ord_status"],
        ])),
    })
    job = scan_folder(root, store)["job"]

    # Unsure Jev (probability 0.65 < act) + no_excerpt (old.xls) -> person queue, 0 waiting Claude.
    unsure_jev = b.BatchJev(lambda q, s: ("table", 0.65))
    first = decide(store, job, unsure_jev, no_prewriting_llm=True)
    assert first["ladder"]["waiting_for_claude"] == 0
    pq = queues.person_queue(store, job)
    assert pq["count"] == 2
    assert pq["kinds"]["unhandled-file"] == 2
    by_file = {item["files"][0]: item for item in pq["items"]}
    assert "table" in by_file["ambig.csv"]["options"]
    assert "mapping" in by_file["old.xls"]["options"]

    # Person settles ambig.csv as table.
    queues.settle(store, job, by_file["ambig.csv"]["id"], "table", "operational log")
    assert coverage(store, job)["decided_by"]["person"] == 1

    # Extract sheets raises an unsure title-row question on map.xlsx.
    extract_sheets(store, job, namespace="acme")
    # An unsure answer on the sheet question -> person queue (not Claude).
    second = decide(store, job, b.BatchJev(lambda q, s: ("title", 0.65)), no_prewriting_llm=True)
    assert second["ladder"]["waiting_for_claude"] == 0
    sheet_items = [
        item for item in queues.person_queue(store, job)["items"]
        if item["files"] == ["map.xlsx"]
    ]
    assert len(sheet_items) == 1
    assert set(sheet_items[0]["options"]) == {"title", "field"}
    queues.settle(store, job, sheet_items[0]["id"], "title", "section divider row")
    assert queues.pending(store, job)["count"] == 0


def test_no_prewriting_llm_keeps_unsure_geometric_edges_marked_unverified(tmp_path):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    sl.deck(root / "Widget Interfaces v1.0.pptx", [sl.interfaces()])
    # Also include a credential-bearing slide to prove RULE_WITHHELD_EDGE stays intact.
    sl.deck(root / "Secret Flow v1.0.pptx", [
        sl.interfaces() + sl.text(30, (5, 72, 60, 3), f"password = {SECRET_PASS}")
    ])
    job = scan_folder(root, store)["job"]
    extract_diagrams(store, job, namespace="acme")

    # Jev confirms the first edge (>= 0.93) and is unsure / silent on the other three.
    def reply(q, s):
        if "Planner -> Broker" in q["instructions"]:
            return "holds", 0.97
        if "Broker -> Warehouse" in q["instructions"]:
            return "wrong", 0.85
        return "silent", 0.50

    reader = _mock_reader(clip=False, paddleocr_vl=False)
    summary = decide(store, job, b.BatchJev(reply), reader=reader)
    assert summary["ladder"]["waiting_for_claude"] == 0
    assert summary["ladder"]["person_queue"]["count"] == 0

    recs = _records(store, job)
    clean = recs["acme/diagram/widget-interfaces@v1.0"]
    states = [e["review"]["state"] for e in clean["edges"]]
    assert states == ["confirmed", "unverified", "unverified", "unverified"]
    # Unverified edges stay in the diagram record and Mermaid (never dropped, never flood queue).
    assert clean["mermaid"].count("-->") == 4
    assert all(
        e["review"]["actor"] == "code"
        for e in clean["edges"] if e["review"]["state"] == "unverified"
    )

    # Credential-withheld slide still obeys RULE_WITHHELD_EDGE (rejected, not unverified).
    withheld = recs["acme/diagram/secret-flow@v1.0"]
    assert all(
        e["review"]["state"] == "rejected" and e["review"]["rule"] == RULE_WITHHELD_EDGE
        for e in withheld["edges"]
    )

    # Second decide does not re-ask Jev on unverified edges.
    again = decide(store, job, _never_jev, reader=reader)
    assert again["run"]["jev_asked"] == 0

    # Unverified edges are never indexed into a published reference index.
    ref_out = tmp_path / "ref.json"
    build_reference([str(store.directory / job / "decisions.jsonl")], str(ref_out))
    raw_ref = json.loads(ref_out.read_text(encoding="utf-8"))
    edge_entries = raw_ref["kinds"].get("edge", [])
    assert all(e["choice"] != "unverified" for e in edge_entries)
    assert load_reference(ref_out) is not None


def test_cli_no_prewriting_llm_flag_routes_unsure_routing_to_person_queue(tmp_path, capsys):
    b.excel(tmp_path / "in" / "old.xls", None)
    jobs = ["--jobs-dir", str(tmp_path / "jobs")]

    def run(*args):
        assert main([*jobs, *args]) == 0
        return json.loads(capsys.readouterr().out)

    job = run("scan", str(tmp_path / "in"))["job"]
    decided = run("decide", job, "--no-prewriting-llm")
    assert decided["ladder"]["waiting_for_claude"] == 0
    assert decided["ladder"]["person_queue"]["count"] == 1
    assert run("pending", job)["count"] == 0
    (item,) = run("queue", job)["items"]
    assert "mapping" in item["options"]


def test_clip_skips_reference_settled_picture_and_flat_diagram_falls_back_to_docling(tmp_path):
    store1, root1 = JobStore(tmp_path / "jobs1"), tmp_path / "in1"
    data1, doc1 = _word(root1 / "Prior v1.0.docx", {"rId1": LOGO})
    prior_reader = _mock_reader(docs={data1: doc1}, clip=False, paddleocr_vl=False)
    job1 = scan_folder(root1, store1)["job"]
    extract_documents(store1, job1, prior_reader, namespace="acme")
    extract_diagrams(store1, job1, reader=prior_reader, flat_diagrams=False)
    decide(store1, job1, b.BatchJev(lambda q, s: ("decoration", 0.98)), reader=prior_reader)
    ref_path = tmp_path / "ref.json"
    build_reference([str(store1.directory / job1 / "decisions.jsonl")], str(ref_path))

    # Second job has the reference-settled LOGO plus a flat raster diagram FLOW.
    # Reader has clip=True, paddleocr_vl=False -> LOGO must skip CLIP, FLOW uses Docling OCR!
    store2, root2 = JobStore(tmp_path / "jobs2"), tmp_path / "in2"
    data2, doc2 = _word(root2 / "Next v1.0.docx", {"rId1": LOGO, "rId2": FLOW})
    flow_ocr = Doc()
    flow_ocr.text("Intake Queue")
    flow_ocr.text("Dispatch Worker")
    calls: list[str] = []
    reader2 = _mock_reader(
        docs={data2: doc2, FLOW: flow_ocr.json()},
        clip=True,
        paddleocr_vl=False,
        classify={"label": "content", "probabilities": {"content": 0.93, "decoration": 0.07},
                  "kind_hint": "diagram", "model": "openclip-vit-b-32-v1"},
        calls=calls,
    )
    job2 = scan_folder(root2, store2)["job"]
    extract_documents(store2, job2, reader2, namespace="acme")
    summary = extract_diagrams(store2, job2, reference=ref_path, reader=reader2)
    assert summary["reused_from_reference"] == 1
    # Only FLOW hit /v1/picture/classify; reference-settled LOGO was skipped!
    assert calls.count("/v1/picture/classify") == 1
    recs = _records(store2, job2)
    assert len(recs) == 1
    rec = next(iter(recs.values()))
    assert rec["derivation"] == "labels-only"
    assert [lbl["text"] for lbl in rec["labels"]] == ["Intake Queue", "Dispatch Worker"]
    assert rec["converter"]["endpoint"] == "/v1/read/file"
    gaps = list_diagram_elements(store2, job2, state="gap")["elements"]
    assert len(gaps) == 1 and gaps[0]["id"].endswith("#edges")



@pytest.mark.parametrize("paddleocr_vl", [False, True], ids=["paddle-off", "positions-fail"])
def test_flat_diagram_docling_fallback_keeps_no_raw_table_secret_on_disk(tmp_path, paddleocr_vl):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    b.write(root / "flow.png", FLOW)
    docling_ocr = Doc()
    docling_ocr.table([["Service", "Login"], ["Planner", f"Admin password: {SECRET_PASS}"]])
    reader = _mock_reader(
        clip=False,
        paddleocr_vl=paddleocr_vl,
        docs={FLOW: docling_ocr.json()},
        positions=httpx.Response(503, text="model busy"),
    )
    job = scan_folder(root, store)["job"]
    summary = extract_diagrams(store, job, namespace="acme", reader=reader, flat_diagrams=True)
    assert summary["machine_read"] == 1
    (rec,) = _records(store, job).values()
    assert "Admin password: [masked]" in [label["text"] for label in rec["labels"]]
    disk = "\n".join(
        f.read_text(encoding="utf-8", errors="replace")
        for f in (store.directory / job).rglob("*")
        if f.is_file() and f.parent.name != "pictures"
    )
    assert SECRET_PASS not in disk


def test_flat_diagram_labels_keep_unique_ids_that_match_their_ledger_elements(tmp_path):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    b.write(root / "flow.png", FLOW)
    reply = _positions_reply("", "Order Planner")
    reply["layout_regions"] = [{"label": "title", "text": "Landscape"}]
    reader = _mock_reader(clip=False, positions=reply)
    job = scan_folder(root, store)["job"]
    extract_diagrams(store, job, namespace="acme", reader=reader, flat_diagrams=True)
    (rec,) = _records(store, job).values()
    elements = list_diagram_elements(store, job, state="recorded")["elements"]
    texts = [e for e in elements if e["kind"] == "text"]
    assert len({label["id"] for label in rec["labels"]}) == 2
    assert {e["id"]: e["text"] for e in texts} == {
        f"{rec['cite']}#{label['id']}": label["text"] for label in rec["labels"]}


@pytest.mark.parametrize(("label", "found", "missing"), [
    ("1920×1080", "1920x1080", False),
    ("1920 × 1080", "1920 x 1080", False),
    ("Scale 2×", "Scale 2x", False),
    ("×", "Active", True),
    ("Active ×", "Active", True),
    ("Step 2 ×", "Step 2", True),
])
def test_multiplication_sign_is_a_cross_only_when_it_is_not_part_of_a_number(label, found, missing):
    assert unfound([label], [], [found]) == ([label] if missing else [])


_DECORATION_REPLY = {"label": "decoration", "probabilities": {"content": 0.01, "decoration": 0.99},
                     "kind_hint": "logo", "model": "openclip-vit-b-32-v1"}


@pytest.mark.parametrize("kind", ["flow_chart", "table", "screenshot_from_computer"])
def test_clip_never_drops_a_picture_that_docling_surely_classes_as_informative(tmp_path, kind):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    data, doc = _word(root / "Design v1.0.docx", {"rId1": FLOW}, classes={"rId1": (kind, 0.95)})
    calls: list[str] = []
    reader = _mock_reader(docs={data: doc}, paddleocr_vl=False, classify=_DECORATION_REPLY,
                          calls=calls)
    job = scan_folder(root, store)["job"]
    extract_documents(store, job, reader, namespace="acme")
    extract_diagrams(store, job, reader=reader, flat_diagrams=False)
    decide(store, job, _never_jev, reader=reader)
    assert "/v1/picture/classify" not in calls
    assert list_diagram_elements(store, job, state="left out")["elements"] == []
    assert pending_pictures(store, job)["count"] == 1


def _classed_job(tmp_path, docling_class, hint, *, paddleocr_vl: bool = True):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    docs = {}
    if docling_class:
        data, doc = _word(root / "Design v1.0.docx", {"rId1": FLOW},
                          classes={"rId1": docling_class})
        docs[data] = doc
    else:
        b.write(root / "flow.png", FLOW)
    calls: list[str] = []
    reader = _mock_reader(
        docs=docs,
        clip=hint is not None,
        paddleocr_vl=paddleocr_vl,
        classify={"label": "content", "probabilities": {"content": 0.97, "decoration": 0.03},
                  "kind_hint": hint, "model": "openclip-vit-b-32-v1"},
        table=_table_reply(),
        positions=_positions_reply("Order Planner"),
        calls=calls,
    )
    job = scan_folder(root, store)["job"]
    extract_documents(store, job, reader, namespace="acme")
    return store, job, reader, calls


@pytest.mark.parametrize(("docling_class", "hint"), [
    (("screenshot_from_computer", 0.95), None),
    (("photograph", 0.95), "diagram"),
    (("bar_chart", 0.3), ""),
    (("table", 0.3), ""),
    (None, None),
    (None, "logo"),
], ids=["sure-screenshot", "sure-photo", "unsure-chart", "unsure-table", "unclassified", "logo"])
def test_default_machine_read_leaves_pictures_not_positively_identified(
    tmp_path, docling_class, hint,
):
    store, job, reader, _ = _classed_job(tmp_path, docling_class, hint, paddleocr_vl=False)
    summary = extract_diagrams(store, job, namespace="acme", reader=reader)
    assert "machine_read" not in summary
    assert pending_pictures(store, job)["count"] == 1


@pytest.mark.parametrize(("docling_class", "hint", "kind"), [
    (("flow_chart", 0.95), None, "labels"),
    (("table", 0.95), None, "table"),
    (("screenshot_from_computer", 0.5), "diagram", "labels"),
    (("photograph", 0.5), "diagram", "labels"),
], ids=["sure-flow-chart", "sure-table", "unsure-screenshot", "unsure-photo"])
def test_default_machine_read_takes_pictures_positively_identified(
    tmp_path, docling_class, hint, kind,
):
    store, job, reader, _ = _classed_job(tmp_path, docling_class, hint)
    assert extract_diagrams(store, job, namespace="acme", reader=reader)["machine_read"] == 1
    (rec,) = _records(store, job).values()
    assert rec["kind"] == kind


def test_transcribe_does_not_treat_an_unsure_docling_table_class_as_a_table(tmp_path):
    store, job, reader, calls = _classed_job(tmp_path, ("table", 0.3), "")
    extract_diagrams(store, job, namespace="acme", reader=reader, flat_diagrams=False)
    (pic,) = pending_pictures(store, job)["pictures"]
    transcribe_pictures(store, job, reader, [{
        "id": pic["id"], "kind": "diagram", "reason": "one planner box",
        "nodes": [{"id": "a", "label": "Fallback Label"}],
    }])
    assert "/v1/picture/table" not in calls


def test_flat_diagrams_flag_never_reads_a_table_as_labels(tmp_path):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    b.write(root / "grid.png", TABLE_PIC)
    reader = _mock_reader(
        paddleocr_vl=False,
        classify={"label": "content", "probabilities": {"content": 0.96, "decoration": 0.04},
                  "kind_hint": "table", "model": "openclip-vit-b-32-v1"},
    )
    job = scan_folder(root, store)["job"]
    summary = extract_diagrams(store, job, namespace="acme", reader=reader, flat_diagrams=True)
    assert "machine_read" not in summary
    assert pending_pictures(store, job)["count"] == 1


def _probed_reader(probe, setting="--reader-url") -> DoclingReader:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/capabilities":
            return probe(request)
        return httpx.Response(200, json={"docling": "2.156.0"})

    client = ReaderClient("http://reader.invalid", setting=setting,
                          transport=httpx.MockTransport(handler))
    return DoclingReader(client, LocalDocling(version=lambda: None))


def _unreachable(request):
    raise httpx.ConnectError("connection refused", request=request)


@pytest.mark.parametrize("outage", [
    _unreachable, lambda _: httpx.Response(503, text="restarting"),
], ids=["connect-error", "503"])
@pytest.mark.parametrize("flag", [None, True], ids=["default", "no-prewriting-llm"])
def test_decide_refuses_when_the_reader_url_does_not_answer(tmp_path, outage, flag):
    store = JobStore(tmp_path / "jobs")
    b.excel(tmp_path / "in" / "old.xls", None)
    job = scan_folder(tmp_path / "in", store)["job"]
    up = {"api_version": "1", "versions": {},
          "features": {"docling": False, "clip": False, "paddleocr_vl": False}}
    answers = [lambda _: httpx.Response(200, json=up)]
    reader = _probed_reader(lambda request: answers[-1](request))
    assert reader.is_unified()
    answers.append(outage)
    with pytest.raises(ConverterUnavailable, match="reader at http://reader.invalid"):
        decide(store, job, _never_jev, reader=reader, no_prewriting_llm=flag)
    assert store.load(job).decisions == []


@pytest.mark.parametrize(("setting", "claude", "person"), [
    ("--reader-url", 0, 1), ("--docling-url", 1, 0),
])
def test_prewriting_llm_default_follows_the_option_that_names_the_server(
    tmp_path, setting, claude, person,
):
    store = JobStore(tmp_path / "jobs")
    b.excel(tmp_path / "in" / "old.xls", None)
    job = scan_folder(tmp_path / "in", store)["job"]
    reader = _probed_reader(lambda _: httpx.Response(404), setting)
    ladder = decide(store, job, _never_jev, reader=reader)["ladder"]
    assert ladder["waiting_for_claude"] == claude
    assert ladder["person_queue"]["count"] == person


def test_cli_decide_refuses_an_unreachable_reader_url(tmp_path, capsys):
    b.excel(tmp_path / "in" / "old.xls", None)
    jobs = ["--jobs-dir", str(tmp_path / "jobs")]
    assert main([*jobs, "scan", str(tmp_path / "in")]) == 0
    job = json.loads(capsys.readouterr().out)["job"]
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{closed.getsockname()[1]}"
        assert main([*jobs, "--reader-url", url, "decide", job]) == 1
    assert url in capsys.readouterr().err
    assert JobStore(tmp_path / "jobs").load(job).decisions == []


def _outage(q, s):
    raise SystemOneTransient("503")


def test_transient_jev_error_leaves_handler_and_sheet_questions_for_the_next_run(tmp_path):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    b.write(root / "ambig.csv", "Alpha,Beta\n1,2\n")
    x.save(root / "map.xlsx", {
        "Fields": x.worksheet(x.data([
            ["Source Field", "Target Field"],
            ["Order Section", None],
            ["order_id", "ord_id"],
            ["status", "ord_status"],
        ])),
    })
    job = scan_folder(root, store)["job"]
    reader = _mock_reader(clip=False, paddleocr_vl=False)
    first = decide(store, job, b.BatchJev(_outage), reader=reader)
    assert first["run"]["jev_transient_errors"] == 1
    extract_sheets(store, job, namespace="acme")
    second = decide(store, job, b.BatchJev(_outage), reader=reader)
    assert second["run"]["jev_transient_errors"] == 2
    assert second["ladder"]["person_queue"]["count"] == 0
    assert second["ladder"]["waiting_for_claude"] == 0

    recovered = b.BatchJev(
        lambda q, s: ("title" if "title" in q["criteria"] else "table", 0.99))
    third = decide(store, job, recovered, reader=reader)
    assert (third["run"]["jev_asked"], third["run"]["jev_transient_errors"]) == (2, 0)
    assert third["ladder"]["person_queue"]["count"] == 0
    assert third["ladder"]["waiting_for_claude"] == 0
    settled = {d.kind: (d.actor, d.choice) for d in store.load(job).decisions}
    assert settled == {"handler": ("jev", "table"), "title-row": ("jev", "title")}


@pytest.mark.parametrize(("answer", "state"), [
    (("holds", 0.97), "confirmed"), (("silent", 0.50), "unverified"),
], ids=["sure", "unsure"])
def test_transient_jev_error_leaves_a_geometric_edge_for_the_next_run(tmp_path, answer, state):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    sl.deck(root / "Widget Interfaces v1.0.pptx", [sl.interfaces()])
    job = scan_folder(root, store)["job"]
    extract_diagrams(store, job, namespace="acme")
    reader = _mock_reader(clip=False, paddleocr_vl=False)

    def states():
        (rec,) = _records(store, job).values()
        return [edge["review"]["state"] for edge in rec["edges"]]

    first = decide(store, job, b.BatchJev(_outage), reader=reader)
    assert first["run"]["jev_transient_errors"] == 4
    assert first["ladder"]["waiting_for_claude"] == 0
    assert states() == ["unchecked"] * 4

    second = decide(store, job, b.BatchJev(lambda q, s: answer), reader=reader)
    assert (second["run"]["jev_asked"], second["run"]["jev_transient_errors"]) == (4, 0)
    assert states() == [state] * 4


def test_machine_read_table_rows_keep_every_value_in_its_column(tmp_path):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    b.write(root / "grid.png", TABLE_PIC)
    cells = [
        {"row": 0, "col": 0, "text": "Service", "row_span": 2},
        {"row": 0, "col": 1, "text": "Login"},
        {"row": 0, "col": 2, "text": "Token"},
        {"row": 1, "col": 1, "text": "SSO"},
        {"row": 1, "col": 2, "text": "JWT"},
        {"row": 2, "col": 0, "text": "Planner", "col_span": 2},
        {"row": 2, "col": 2, "text": "None"},
        {"row": 3, "col": 3, "text": "Retired"},
        {"col": 0, "text": "Stray"},
    ]
    reader = _mock_reader(
        classify={"label": "content", "probabilities": {"content": 0.96, "decoration": 0.04},
                  "kind_hint": "table", "model": "openclip-vit-b-32-v1"},
        table={"tables": [{"num_rows": 4, "num_cols": 3, "cells": cells}],
               "layout_regions": [], "finish_reason": "stop", "model": "paddleocr-vl-0.9b"},
    )
    job = scan_folder(root, store)["job"]
    extract_diagrams(store, job, namespace="acme", reader=reader)
    (rec,) = _records(store, job).values()
    assert [row["cells"] for row in rec["rows"]] == [
        ["Service", "Login", "Token", ""],
        ["", "SSO", "JWT", ""],
        ["Planner", "", "None", ""],
        ["", "", "", "Retired"],
    ]
