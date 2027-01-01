"""Offline unit and integration tests for deterministic screenshot reading and `[0..1000]` span
coordinate normalization.

All fixtures are synthetic and all HTTP calls use `httpx.MockTransport` (zero live network)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from hive.ingest.diagram.extract import _span_center, extract_diagrams, list_diagram_elements
from hive.ingest.diagram.screenshot import (
    clean_text,
    dedup_ordered,
    has_table_region,
    is_icon_noise,
    normalize_layout_regions,
    process_fallback_lines,
    process_positioned_spans,
)
from hive.ingest.diagram.transcribe import pending_pictures
from hive.ingest.docling import DoclingReader, LocalDocling
from hive.ingest.document.extract import extract_documents
from hive.ingest.extraction import list_elements
from hive.ingest.jobs import JobStore
from hive.ingest.ladder import RULE_WITHHELD_PICTURE
from hive.ingest.reader import ReaderClient
from hive.ingest.routing import decide
from hive.ingest.scan import scan_folder
from hive.ingest.summary import coverage
from tests.ingest import builders as b
from tests.ingest import docxbuild as w
from tests.ingest import pictures as p
from tests.ingest.doclingjson import Doc

LARGE_IMG = p.image((230, 235, 240), (2000, 1200))
SMALL_IMG = p.image((220, 225, 230), (400, 200))
SCREEN_IMG = p.image((215, 225, 235), (1200, 800))
FLOW_IMG = p.image((240, 240, 240), (1200, 800))
TABLE_IMG = p.image((200, 210, 220), (1200, 800))
CONTEXT = "The operator opens the configuration screen to adjust batch routing."
SECRET_TOKEN = "ghp_" + "k9M8n7P6" * 5
SECRET_PASS = "Qr4$tV9wXz"


def _box(x1: float, y1: float, x2: float, y2: float) -> list[list[float]]:
    return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]


def _span(text: str, x1: float, y1: float, x2: float, y2: float) -> dict[str, Any]:
    return {"text": text, "polygon": _box(x1, y1, x2, y2)}


_PARAGRAPH = [
    _span("The nightly job writes its rows", 100, 100, 398, 125),
    _span("to the export table that is named", 100, 130, 400, 155),
]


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
                    "paddleocr_vl": "paddleocr-vl-1.6",
                    "layout": "pp-doclayout-v3",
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
            fallback.text("Fallback Screen Title")
            return httpx.Response(200, json={
                "status": "success", "document": fallback.json(), "errors": [],
            })
        if request.url.path == "/v1/picture/classify":
            reply = classify(request) if callable(classify) else classify
            return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)
        if request.url.path == "/v1/picture/table":
            reply = table(request) if callable(table) else table
            return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)
        if request.url.path == "/v1/picture/positions":
            reply = positions(request) if callable(positions) else positions
            return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)
        return httpx.Response(404)

    client = ReaderClient("http://reader.invalid", transport=httpx.MockTransport(handler))
    return DoclingReader(client, LocalDocling(version=lambda: None))


def _word(
    path: Path,
    media: dict[str, bytes],
    text: str = CONTEXT,
    classes: dict[str, tuple[str, float]] | None = None,
    sizes: dict[str, tuple[int, int]] | None = None,
) -> tuple[bytes, dict]:
    body = w.p("Configuration", style="Heading1") + w.p(text) + "".join(
        w.p(w.blip(rid)) for rid in media)
    data = w.docx(path, body, media=media).read_bytes()
    doc = Doc()
    doc.heading("Configuration")
    doc.text(text)
    for rid, content in media.items():
        size = (sizes or {}).get(rid, (1200, 800))
        doc.picture(content, size, kind=(classes or {}).get(rid))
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


# -- 1. _span_center [0..1000] scaling & layout_regions pixel normalization -----------------------

class TestCoordinateNormalization:
    def test_span_center_divides_by_1000_and_clamps(self):
        assert _span_center(_box(100, 200, 300, 400)) == (0.2, 0.3)
        assert _span_center(_box(750, 850, 950, 950)) == (0.85, 0.9)
        assert _span_center(_box(-50, -10, -10, 0)) == (0.0, 0.0)
        assert _span_center(_box(980, 1020, 1100, 1200)) == (1.0, 1.0)
        assert _span_center([]) == (None, None)
        assert _span_center([[100]]) == (None, None)

    @pytest.mark.parametrize(("image_bytes", "size"), [
        (LARGE_IMG, (2000, 1200)),
        (SMALL_IMG, (400, 200)),
    ], ids=["large-2000x1200", "small-400x200"])
    def test_flat_diagram_and_screenshot_positions_ignore_pixel_dimensions(
        self, tmp_path, image_bytes, size,
    ):
        store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
        data, doc = _word(
            root / "Scale v1.0.docx",
            {"rId1": image_bytes},
            classes={"rId1": ("flow_chart", 0.95)},
            sizes={"rId1": size},
        )
        reader = _mock_reader(
            docs={data: doc},
            clip=False,
            positions={
                "layout_regions": [],
                "spans": [
                    _span("Intake Service", 700, 800, 900, 900),
                ],
                "finish_reason": "stop",
                "model": "paddleocr-vl-1.6",
            },
        )
        job = scan_folder(root, store)["job"]
        extract_documents(store, job, reader, namespace="acme")
        extract_diagrams(store, job, reader=reader)
        (rec,) = _records(store, job).values()
        assert rec["kind"] == "labels"
        # Normalized [0..1000] polygon center (800, 850) must be (0.8, 0.85) on both 2000x1200
        # and 400x200 images (never divided by width/height).
        assert rec["labels"][0]["x"] == 0.8
        assert rec["labels"][0]["y"] == 0.85

    @pytest.mark.parametrize(("width", "height", "pixel_box"), [
        (2000, 1200, [100, 600, 400, 720]),
        (400, 200, [20, 100, 80, 120]),
    ], ids=["large-2000x1200", "small-400x200"])
    def test_layout_region_pixel_box_normalizes_by_image_dimensions(
        self, width, height, pixel_box,
    ):
        regions = normalize_layout_regions(
            [{"label": "number", "box": pixel_box}], width, height,
        )
        assert len(regions) == 1
        reg = regions[0]
        assert reg.label == "number"
        assert (reg.x1, reg.y1, reg.x2, reg.y2) == (50.0, 500.0, 200.0, 600.0)
        # Span inside the normalized [50..200, 500..600] number region is stripped; span outside stays.
        labels = process_positioned_spans(
            [
                _span("Page 12", 80, 520, 160, 580),
                _span("Order Queue", 400, 520, 600, 580),
            ],
            [{"label": "number", "box": pixel_box}],
            width,
            height,
        )
        assert [lbl.text for lbl in labels] == ["Order Queue"]
        assert (labels[0].x, labels[0].y) == (0.5, 0.55)


# -- 2. Deterministic screenshot post-processor ---------------------------------------------------

class TestScreenshotPostProcessor:
    def test_html_unescape_icon_noise_and_dedup(self):
        assert clean_text("Routing &gt; Rules &amp; Alerts") == "Routing > Rules & Alerts"
        for noise in ("?", "X", "Q", "v", r"\( x \)", r"\( > \)", "—", "☰", "⋮", ""):
            assert is_icon_noise(noise), f"expected noise for {noise!r}"
        for real in ("✓", "✗", "Save", "Order ID", "Routing > Rules"):
            assert not is_icon_noise(real), f"expected real text for {real!r}"

        spans = [
            _span("Settings &gt; Batch", 50, 50, 250, 80),
            _span("?", 260, 50, 280, 80),
            _span("X", 950, 50, 980, 80),
            _span(r"\( > \)", 300, 50, 320, 80),
            _span("Status ✓", 50, 120, 200, 150),
            _span("SETTINGS > BATCH", 50, 200, 250, 230),
        ]
        labels = dedup_ordered(process_positioned_spans(spans, [], 1000, 1000))
        assert [lbl.text for lbl in labels] == ["Settings > Batch", "Status ✓"]

    def test_wrapped_stamp_at_the_end_of_a_paragraph_is_joined(self):
        spans = [
            *_PARAGRAPH,
            _span("ExportBatch__defaultProfile__2025", 100, 160, 396, 185),
            _span("0102030405", 100, 190, 220, 215),
            _span("Status:", 100, 320, 180, 345),
            _span("ACTIVE", 100, 350, 180, 375),
            # Inside table region -> read only as a grid, never as labels
            _span("CFG::ITEM", 100, 520, 220, 545),
            _span("VALUE", 100, 550, 200, 575),
        ]
        regions = [
            {"label": "text", "box": [100, 100, 400, 215]},
            {"label": "table", "box": [80, 500, 400, 600]},
        ]
        labels = process_positioned_spans(spans, regions, 1000, 1000)
        assert [lbl.text for lbl in labels] == [
            *(span["text"] for span in _PARAGRAPH),
            "ExportBatch__defaultProfile__20250102030405",
            "Status:",
            "ACTIVE",
        ]

    @pytest.mark.parametrize(("spans", "boxes"), [
        ([_span("crate::config", 10, 100, 990, 125), _span("utils", 10, 130, 390, 155)], []),
        ([_span("logging::level", 100, 110, 400, 135), _span("DEBUG", 100, 140, 180, 165),
          _span("network::proxy", 100, 180, 395, 205), _span("direct", 100, 210, 180, 235),
          _span("ExportBatch__2025", 100, 250, 398, 275),
          _span("20250101", 100, 280, 250, 305)],
         [("text", [100, 100, 400, 400])]),
        ([_span("Archive__policy__default", 100, 130, 400, 155),
          _span("ExportBatch__2025", 100, 160, 398, 185), _span("20250101", 100, 190, 250, 215)],
         [("text", [100, 100, 400, 300])]),
        ([*_PARAGRAPH, _span("ExportBatch__2025", 100, 160, 300, 185),
          _span("20250101", 100, 190, 250, 215)],
         [("text", [100, 100, 400, 300])]),
        ([*_PARAGRAPH, _span("retry__max_attempts_3", 100, 160, 398, 185),
          _span("5", 100, 190, 115, 215)],
         [("text", [100, 100, 400, 300])]),
        ([*_PARAGRAPH, _span("job__total_bytes", 100, 160, 398, 185),
          _span("1048576", 100, 190, 200, 215)],
         [("text", [100, 100, 400, 300])]),
        ([*_PARAGRAPH, _span("ExportBatch__2025", 100, 160, 398, 185),
          _span("20250101", 100, 195, 250, 220)],
         [("text", [100, 100, 400, 185]), ("text", [100, 200, 400, 300])]),
        ([*_PARAGRAPH, _span("ExportBatch__2025", 100, 160, 398, 185),
          _span("20250101", 100, 190, 250, 215)], []),
        ([_span("APPROVED", 100, 100, 220, 125), _span("QA", 100, 130, 140, 155)],
         [("seal", [98, 98, 222, 157])]),
        ([_span(f"pkg::module_{c}", 100, 100 + 30 * i, 260, 125 + 30 * i)
          for i, c in enumerate("abcd")], [("text", [98, 98, 262, 217])]),
        ([_span("HTTP:80", 100, 100, 180, 125), _span("HTTPS:443", 100, 130, 200, 155)], []),
        ([_span("ENV:PROD", 100, 100, 220, 125), _span("ACTIVE", 100, 130, 190, 155)],
         [("text", [98, 98, 222, 157])]),
    ], ids=[
        "crop-edge-without-regions", "form-with-sibling-labels", "one-line-above",
        "head-short-of-edge", "tail-too-short", "head-ends-in-a-word", "tail-in-another-region",
        "paragraph-without-a-region", "stacked-stamp-words", "namespaced-list",
        "key-value-list", "key-value-over-value",
    ])
    def test_complete_lines_are_never_joined(self, spans, boxes):
        regions = [{"label": label, "box": box} for label, box in boxes]
        labels = process_positioned_spans(spans, regions, 1000, 1000)
        assert [lbl.text for lbl in labels] == [span["text"] for span in spans]

    def test_toolbar_words_scattered_over_a_form_are_kept(self):
        toolbar = [
            _span("Params", 50, 80, 130, 100),
            _span("Auth", 150, 80, 210, 100),
            _span("Body", 230, 80, 290, 100),
        ]
        form = [
            _span("Settings", 50, 28, 170, 52),
            _span("Code", 50, 138, 110, 162),
            _span("CUST001", 300, 138, 400, 162),
            _span("Save", 50, 888, 110, 912),
        ]
        labels = process_positioned_spans([*form, *toolbar], [], 1000, 1000)
        assert [lbl.text for lbl in labels] == ["Settings", "Code", "CUST001", "Save"]

    def test_stacked_field_labels_are_not_a_toolbar_row(self):
        spans = [
            _span("Code", 50, 138, 110, 162),
            _span("Body", 50, 168, 110, 192),
            _span("Settings", 50, 198, 170, 222),
        ]
        labels = process_positioned_spans(spans, [], 1000, 1000)
        assert [lbl.text for lbl in labels] == ["Code", "Body", "Settings"]

    def test_header_and_footer_regions_keep_their_text(self):
        spans = [
            _span("Settings", 40, 40, 160, 64),
            _span("Params", 300, 40, 380, 64),
            _span("Auth", 400, 40, 460, 64),
            _span("Body", 480, 40, 540, 64),
            _span("14:22:09", 40, 5, 140, 29),
            _span("Save", 40, 940, 100, 965),
            _span("Page 2 of 9", 300, 940, 460, 965),
        ]
        regions = [
            {"label": "header", "box": [0, 0, 200, 100]},
            {"label": "footer", "box": [0, 900, 1000, 1000]},
        ]
        labels = process_positioned_spans(spans, regions, 1000, 1000)
        assert [lbl.text for lbl in labels] == ["Settings", "Save"]

    def test_dates_times_and_counts_in_a_form_body_are_kept(self):
        spans = [
            _span("Start date", 300, 300, 420, 325),
            _span("2025-01-01", 300, 330, 420, 355),
            _span("14:22:09", 300, 360, 400, 385),
            _span("Quantity", 300, 400, 400, 425),
            *(_span(str(n), 300, 400 + 40 * n, 320, 425 + 40 * n) for n in range(1, 5)),
            # Left-margin numbers that are not a consecutive run are values, not line numbers
            _span("10", 20, 700, 45, 725),
            _span("20", 20, 740, 45, 765),
            _span("30", 20, 780, 45, 805),
            _span("40", 20, 820, 45, 845),
        ]
        labels = process_positioned_spans(spans, [], 1000, 1000)
        assert [lbl.text for lbl in labels] == [span["text"] for span in spans]

    @pytest.mark.parametrize("lines", [
        ["Start date", "2025-01-01", "Quantity", "1", "2", "3", "4"],
        ["Customer Code", "Code", "Settings", "Save", "None", "Body"],
    ], ids=["values", "field-labels"])
    def test_fallback_lines_without_positions_keep_values_and_field_labels(self, lines):
        assert [lbl.text for lbl in process_fallback_lines(lines)] == lines

    def test_cluster_gated_office_collab_and_api_chrome_strip(self):
        # Fewer than threshold items -> preserved (not stripped by accident!)
        small_form = [
            _span("Home", 50, 50, 120, 80),
            _span("File", 150, 50, 210, 80),
            _span("Send", 50, 100, 120, 130),
            _span("Save", 150, 100, 210, 130),
            _span("Batch Job", 50, 300, 200, 330),
        ]
        kept_small = [lbl.text for lbl in process_positioned_spans(small_form, [], 1000, 1000)]
        assert kept_small == ["Home", "File", "Send", "Save", "Batch Job"]

        # Office ribbon (>=4 items in top band) + Excel column bar -> stripped; body kept
        office_spans = [
            _span("AutoSave", 20, 20, 90, 45),
            _span("File", 20, 60, 60, 85),
            _span("Home", 80, 60, 130, 85),
            _span("Insert", 150, 60, 210, 85),
            _span("Formulas", 230, 60, 310, 85),
            # Top column letters A..E
            _span("A", 50, 180, 70, 200),
            _span("B", 150, 180, 170, 200),
            _span("C", 250, 180, 270, 200),
            _span("D", 350, 180, 370, 200),
            _span("E", 450, 180, 470, 200),
            # Real content below ribbon (even a word that overlaps ribbon vocab stays below cy=260!)
            _span("Order Summary", 50, 320, 240, 350),
            _span("Home", 50, 380, 120, 410),
        ]
        kept_office = [lbl.text for lbl in process_positioned_spans(office_spans, [], 1000, 1000)]
        assert kept_office == ["AutoSave", "Order Summary", "Home"]

        # Collaboration toolbar (>=3) and API-client chrome (>=3 including Headers (4)) -> stripped
        api_spans = [
            _span("Params", 50, 100, 120, 125),
            _span("Authorization", 140, 100, 260, 125),
            _span("Headers (4)", 280, 100, 380, 125),
            _span("Body", 400, 100, 460, 125),
            _span("POST /v2/orders/release", 50, 300, 360, 330),
        ]
        kept_api = [lbl.text for lbl in process_positioned_spans(api_spans, [], 1000, 1000)]
        assert kept_api == ["POST /v2/orders/release"]

        collab_spans = [
            _span("Posts", 50, 50, 110, 75),
            _span("Files", 130, 50, 190, 75),
            _span("Upload", 210, 50, 280, 75),
            _span("Download", 300, 50, 390, 75),
            _span("Release Checklist v2", 50, 260, 320, 290),
        ]
        kept_collab = [lbl.text for lbl in process_positioned_spans(collab_spans, [], 1000, 1000)]
        assert kept_collab == ["Release Checklist v2"]

    def test_tracked_balloons_timestamps_pagination_gutters_and_header_footer_retention(self):
        spans = [
            # Header & footer regions -> MUST BE PRESERVED
            _span("Order Allocation Screen", 50, 20, 350, 60),
            _span("Confirm Allocation", 50, 920, 260, 960),
            # Right-margin tracked-change formatting balloons (>=2 at x1 >= 600) -> stripped
            _span("Formatted: Font: Bold", 720, 150, 960, 180),
            _span("Formatted: Indent: Left", 720, 260, 960, 290),
            _span("Margin Comment Note", 730, 380, 950, 410),
            # Bottom-band clock and pagination bar -> stripped
            _span("2025-11-04 14:22:09", 700, 965, 960, 990),
            _span("Page 2 of 9", 400, 965, 560, 990),
            _span("Showing 1 - 25 of 140", 50, 450, 260, 475),
            # Sequential integer gutter (>=4 distinct in 1..50) -> stripped
            _span("1", 10, 500, 30, 520),
            _span("2", 10, 540, 30, 560),
            _span("3", 10, 580, 30, 600),
            _span("4", 10, 620, 30, 640),
            # Real body content -> kept
            _span("Priority Rule: High", 100, 500, 360, 525),
        ]
        regions = [
            {"label": "header", "box": [0, 0, 1000, 80]},
            {"label": "footer", "box": [0, 900, 1000, 1000]},
        ]
        labels = process_positioned_spans(spans, regions, 1000, 1000)
        assert [lbl.text for lbl in labels] == [
            "Order Allocation Screen",
            "Priority Rule: High",
            "Confirm Allocation",
        ]

    def test_fallback_lines_drop_noise_and_pagination_and_dedup(self):
        raw = [
            "AutoSave", "File", "Home", "Insert", "Formulas",
            "?", "X", "2025-10-01 09:00:00", "Page 1 of 4",
            "Routing &gt; Queue", "ROUTING > QUEUE",
            "Active ✓",
        ]
        labels = dedup_ordered(process_fallback_lines(raw))
        assert [lbl.text for lbl in labels] == [
            "AutoSave", "File", "Home", "Insert", "Formulas", "2025-10-01 09:00:00",
            "Routing > Queue", "Active ✓",
        ]
        assert all(lbl.x is None and lbl.y is None for lbl in labels)
        assert has_table_region([{"label": "table", "box": [0, 0, 10, 10]}]) is True
        assert has_table_region([{"label": "header", "box": [0, 0, 10, 10]}]) is False


# -- 3. End-to-end screenshot reader wiring, routing, fallback, tables & masking -----------------

@pytest.mark.parametrize(("docling_class", "hint"), [
    (None, "screenshot"),
    (None, "form"),
    (("screenshot_from_computer", 0.95), None),
    (("screenshot_from_manual", 0.94), None),
    (("photograph", 0.95), "diagram"),
    (("bar_chart", 0.30), ""),
    (None, None),
], ids=[
    "clip-screenshot", "clip-form", "docling-computer-screenshot",
    "docling-manual-screenshot", "sure-photo-not-diagram", "unsure-chart", "unclassified-png",
])
def test_paddleocr_vl_routes_content_screenshots_and_settles_without_self_checks(
    tmp_path, docling_class, hint,
):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    docs = {}
    if docling_class is not None:
        data, doc = _word(
            root / "Guide v1.0.docx",
            {"rId1": SCREEN_IMG},
            classes={"rId1": docling_class},
        )
        docs[data] = doc
    else:
        b.write(root / "screen.png", SCREEN_IMG)

    calls: list[str] = []
    reader = _mock_reader(
        docs=docs,
        clip=hint is not None,
        paddleocr_vl=True,
        classify={"label": "content", "probabilities": {"content": 0.95, "decoration": 0.05},
                  "kind_hint": hint or "", "model": "openclip-vit-b-32-v1"},
        positions={
            "layout_regions": [{"label": "header", "box": [0, 0, 1200, 100]}],
            "spans": [
                _span("Allocation Config", 100, 40, 400, 80),
                _span("?", 950, 40, 980, 80),
                _span("Routing &amp; Rules", 100, 200, 300, 230),
            ],
            "finish_reason": "stop",
            "model": "paddleocr-vl-1.6",
        },
        calls=calls,
    )
    job = scan_folder(root, store)["job"]
    extract_documents(store, job, reader, namespace="acme")
    summary = extract_diagrams(store, job, namespace="acme", reader=reader)

    assert summary["machine_read"] == 1
    assert pending_pictures(store, job)["count"] == 0
    assert "/v1/picture/positions" in calls
    assert "/v1/picture/table" not in calls

    (rec,) = _records(store, job).values()
    assert rec["kind"] == "screenshot"
    assert rec["derivation"] == "ocr"
    assert rec["converter"]["endpoint"] == "/v1/picture/positions"
    assert rec["converter"]["model"] == "paddleocr-vl-1.6"
    assert [lbl["text"] for lbl in rec["labels"]] == [
        "Allocation Config",
        "Routing & Rules",
    ]
    assert rec["tables"] == []
    assert rec["rows"] == []
    # No #edges gap on screenshots (unlike flat diagrams).
    assert list_diagram_elements(store, job, state="gap")["elements"] == []
    assert coverage(store, job)["diagrams"]["pictures"]["outcomes"]["read as screenshot"] == 1

    # Decide never raises legacy `text` self-check questions or calls Jev.
    decided = decide(store, job, _never_jev, reader=reader)
    assert decided["run"]["jev_asked"] == 0
    assert decided["ladder"]["waiting_for_claude"] == 0
    assert decided["ladder"]["person_queue"]["count"] == 0

    if docling_class is not None:
        doc_elems = list_elements(store, job, "acme/doc/guide@v1.0")["elements"]
        (figure,) = [e for e in doc_elems if e["kind"] == "figure"]
        assert figure["state"] == "recorded" and figure["diagram"] == rec["cite"]


@pytest.mark.parametrize(("docling_class", "hint", "kind"), [
    (None, "screenshot", "screenshot"),
    (None, "form", "screenshot"),
    (("screenshot_from_computer", 0.95), None, "screenshot"),
    (("screenshot_from_manual", 0.94), None, "screenshot"),
    (None, "", "labels"),
], ids=["clip-screenshot", "clip-form", "docling-computer", "docling-manual", "unclassified"])
def test_flat_diagrams_flag_leaves_identified_screenshots_to_the_screenshot_reader(
    tmp_path, docling_class, hint, kind,
):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    docs = {}
    if docling_class is not None:
        data, doc = _word(
            root / "Guide v1.0.docx", {"rId1": SCREEN_IMG}, classes={"rId1": docling_class})
        docs[data] = doc
    else:
        b.write(root / "screen.png", SCREEN_IMG)
    reader = _mock_reader(
        docs=docs,
        clip=hint is not None,
        paddleocr_vl=True,
        classify={"label": "content", "probabilities": {"content": 0.95, "decoration": 0.05},
                  "kind_hint": hint or "", "model": "openclip-vit-b-32-v1"},
        positions={
            "layout_regions": [],
            "spans": [_span("Allocation Config", 100, 100, 400, 140)],
            "finish_reason": "stop",
            "model": "paddleocr-vl-1.6",
        },
    )
    job = scan_folder(root, store)["job"]
    extract_documents(store, job, reader, namespace="acme")
    extract_diagrams(store, job, namespace="acme", reader=reader, flat_diagrams=True)

    (rec,) = _records(store, job).values()
    assert rec["kind"] == kind
    gaps = list_diagram_elements(store, job, state="gap")["elements"]
    assert bool(gaps) == (kind == "labels")


def test_screenshot_reader_never_steals_tables_or_positively_identified_diagrams(tmp_path):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    data, doc = _word(
        root / "Mixed v1.0.docx",
        {"rId1": TABLE_IMG, "rId2": FLOW_IMG, "rId3": SCREEN_IMG},
        classes={
            "rId1": ("table", 0.96),
            "rId2": ("flow_chart", 0.95),
            "rId3": ("screenshot_from_computer", 0.94),
        },
    )
    reader = _mock_reader(
        docs={data: doc},
        clip=False,
        paddleocr_vl=True,
        table={
            "tables": [{
                "num_rows": 2, "num_cols": 2,
                "cells": [
                    {"row": 0, "col": 0, "text": "Key"},
                    {"row": 0, "col": 1, "text": "Val"},
                    {"row": 1, "col": 0, "text": "Mode"},
                    {"row": 1, "col": 1, "text": "Auto"},
                ],
            }],
            "layout_regions": [],
            "finish_reason": "stop",
            "model": "paddleocr-vl-1.6",
        },
        positions={
            "layout_regions": [],
            "spans": [_span("Dispatcher Node", 100, 100, 300, 150)],
            "finish_reason": "stop",
            "model": "paddleocr-vl-1.6",
        },
    )
    job = scan_folder(root, store)["job"]
    extract_documents(store, job, reader, namespace="acme")
    summary = extract_diagrams(store, job, reader=reader)
    assert summary["machine_read"] == 3
    recs = _records(store, job)
    by_sha = {r["source"]["sha256"]: r for r in recs.values()}
    assert by_sha[hashlib.sha256(TABLE_IMG).hexdigest()]["kind"] == "table"
    assert by_sha[hashlib.sha256(FLOW_IMG).hexdigest()]["kind"] == "labels"
    assert by_sha[hashlib.sha256(SCREEN_IMG).hexdigest()]["kind"] == "screenshot"


@pytest.mark.parametrize("bad_reason", ["repetition", "length"])
def test_screenshot_non_stop_finish_reason_falls_back_to_docling_and_skips_table_call(
    tmp_path, bad_reason,
):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    data, doc = _word(
        root / "Fallback v1.0.docx",
        {"rId1": SCREEN_IMG},
        classes={"rId1": ("screenshot_from_computer", 0.95)},
    )
    docling_ocr = Doc()
    docling_ocr.text("AutoSave")
    docling_ocr.text("File")
    docling_ocr.text("Home")
    docling_ocr.text("Insert")
    docling_ocr.text("Formulas")
    docling_ocr.text("Batch Rules &gt; Priority")
    docling_ocr.text("?")

    calls: list[str] = []
    reader = _mock_reader(
        docs={data: doc, SCREEN_IMG: docling_ocr.json()},
        clip=False,
        paddleocr_vl=True,
        positions={
            "layout_regions": [{"label": "table", "box": [10, 10, 1000, 600]}],
            "spans": [_span("LOOP LOOP LOOP", 50, 50, 200, 80)],
            "finish_reason": bad_reason,
            "model": "paddleocr-vl-1.6",
        },
        calls=calls,
    )
    job = scan_folder(root, store)["job"]
    extract_documents(store, job, reader, namespace="acme")
    summary = extract_diagrams(store, job, reader=reader)
    assert summary["machine_read"] == 1
    assert "/v1/picture/positions" in calls
    assert "/v1/picture/table" not in calls

    (rec,) = _records(store, job).values()
    assert rec["kind"] == "screenshot"
    assert rec["derivation"] == "ocr"
    assert [lbl["text"] for lbl in rec["labels"]] == [
        "AutoSave", "File", "Home", "Insert", "Formulas", "Batch Rules > Priority",
    ]
    assert "LOOP" not in json.dumps(rec)
    assert f"finish_reason={bad_reason!r}" in rec["converter"]["fallback_reason"]
    assert rec["converter"]["endpoint"] == "/v1/read/file"


def test_screenshot_with_table_layout_region_attaches_normalized_masked_tables(tmp_path):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    data, doc = _word(
        root / "ScreenTable v1.0.docx",
        {"rId1": SCREEN_IMG},
        classes={"rId1": ("screenshot_from_computer", 0.96)},
    )
    calls: list[str] = []
    reader = _mock_reader(
        docs={data: doc},
        clip=False,
        paddleocr_vl=True,
        positions={
            "layout_regions": [
                {"label": "header", "box": [0, 0, 1200, 100]},
                {"label": "table", "box": [60, 200, 1140, 700]},
            ],
            "spans": [
                _span("Connector Credentials", 80, 40, 420, 80),
                _span(f"API token: {SECRET_TOKEN}", 80, 130, 560, 165),
                _span("Save Changes", 80, 920, 240, 960),
            ],
            "finish_reason": "stop",
            "model": "paddleocr-vl-1.6",
        },
        table={
            "tables": [{
                "num_rows": 2,
                "num_cols": 3,
                "cells": [
                    {"row": 1, "col": 2, "text": SECRET_PASS, "row_span": 1, "col_span": 1},
                    {"row": 0, "col": 0, "text": "Service", "column_header": True},
                    {"row": 0, "col": 1, "text": "Token", "column_header": True},
                    {"row": 0, "col": 2, "text": "Password", "column_header": True},
                    {"row": 1, "col": 0, "text": "Dispatcher"},
                    {"row": 1, "col": 1, "text": SECRET_TOKEN},
                ],
            }],
            "layout_regions": [],
            "finish_reason": "stop",
            "model": "paddleocr-vl-1.6",
        },
        calls=calls,
    )
    job = scan_folder(root, store)["job"]
    extract_documents(store, job, reader, namespace="acme")
    summary = extract_diagrams(store, job, reader=reader)
    assert summary["machine_read"] == 1
    assert "/v1/picture/positions" in calls
    assert "/v1/picture/table" in calls

    (rec,) = _records(store, job).values()
    assert rec["kind"] == "screenshot"
    assert rec["derivation"] == "ocr"
    assert [lbl["text"] for lbl in rec["labels"]] == [
        "Connector Credentials",
        "API token: [masked]",
        "Save Changes",
    ]
    assert rec["converter"]["endpoint"] == "/v1/picture/positions"
    assert rec["converter"]["table_endpoint"] == "/v1/picture/table"
    assert rec["converter"]["table_model"] == "paddleocr-vl-1.6"

    (table,) = rec["tables"]
    assert table["cells"] == [
        {"row": 0, "col": 0, "column_header": True, "text": "Service"},
        {"row": 0, "col": 1, "column_header": True, "text": "Token"},
        {"row": 0, "col": 2, "column_header": True, "text": "Password"},
        {"row": 1, "col": 0, "text": "Dispatcher"},
        {"row": 1, "col": 1, "text": "[masked]"},
        {"row": 1, "col": 2, "text": "[masked]"},
    ]
    assert [row["cells"] for row in rec["rows"]] == [
        ["Service", "Token", "Password"],
        ["Dispatcher", "[masked]", "[masked]"],
    ]

    saved_ocr = _saved_ocr(store, job, SCREEN_IMG)
    assert saved_ocr["tables"] == rec["tables"]

    # Masked ledger entries recorded and zero raw secret anywhere on disk outside pictures/.
    masked_elems = list_diagram_elements(store, job, state="left out")["elements"]
    assert any(e["kind"] == "masked value" for e in masked_elems)
    disk = "\n".join(
        f.read_text(encoding="utf-8", errors="replace")
        for f in (store.directory / job).rglob("*")
        if f.is_file() and f.parent.name != "pictures"
    )
    assert SECRET_TOKEN not in disk and SECRET_PASS not in disk


@pytest.mark.parametrize("docling_has_grid", [True, False], ids=["docling-grid", "no-grid"])
def test_screenshot_table_secret_is_never_saved_when_table_endpoint_fails(
    tmp_path, docling_has_grid,
):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    b.write(root / "screen.png", SCREEN_IMG)
    docling_ocr = Doc()
    if docling_has_grid:
        docling_ocr.table([["Service", "Password"], ["Dispatcher", SECRET_PASS]])
    reader = _mock_reader(
        docs={SCREEN_IMG: docling_ocr.json()},
        clip=False,
        paddleocr_vl=True,
        positions={
            "layout_regions": [{"label": "table", "box": [50, 100, 1100, 700]}],
            "spans": [
                _span("Queue Overview", 80, 40, 320, 80),
                _span("Password", 400, 200, 520, 240),
                _span(SECRET_PASS, 400, 260, 540, 300),
                _span(SECRET_PASS.upper(), 400, 320, 540, 360),
            ],
            "finish_reason": "stop",
            "model": "paddleocr-vl-1.6",
        },
        table={
            "tables": [], "layout_regions": [], "finish_reason": "repetition",
            "model": "paddleocr-vl-1.6",
        },
    )
    job = scan_folder(root, store)["job"]
    summary = extract_diagrams(store, job, namespace="acme", reader=reader)

    disk = "\n".join(
        f.read_text(encoding="utf-8", errors="replace")
        for f in (store.directory / job).rglob("*")
        if f.is_file() and f.parent.name != "pictures"
    )
    assert SECRET_PASS not in disk and SECRET_PASS.upper() not in disk
    if not docling_has_grid:
        assert "machine_read" not in summary
        assert pending_pictures(store, job)["count"] == 1
        assert _records(store, job) == {}
        return
    assert summary["machine_read"] == 1
    (rec,) = _records(store, job).values()
    assert [lbl["text"] for lbl in rec["labels"]] == ["Queue Overview"]
    assert [row["cells"] for row in rec["rows"]] == [
        ["Service", "Password"], ["Dispatcher", "[masked]"],
    ]
    assert "repetition" in rec["converter"]["table_fallback_reason"]


def test_credential_flagged_screenshot_is_never_sent_to_reader(tmp_path):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    data, doc = _word(
        root / "SecretScreen v1.0.docx",
        {"rId1": SCREEN_IMG},
        text=f"Root password: {SECRET_PASS}",
        classes={"rId1": ("screenshot_from_computer", 0.96)},
    )
    calls: list[str] = []
    reader = _mock_reader(
        docs={data: doc},
        clip=True,
        paddleocr_vl=True,
        classify={"label": "content", "probabilities": {"content": 0.99, "decoration": 0.01},
                  "kind_hint": "screenshot", "model": "openclip-vit-b-32-v1"},
        positions={
            "layout_regions": [],
            "spans": [_span("Should Never Run", 100, 100, 300, 140)],
            "finish_reason": "stop",
            "model": "paddleocr-vl-1.6",
        },
        calls=calls,
    )
    job = scan_folder(root, store)["job"]
    extract_documents(store, job, reader, namespace="acme")
    summary = extract_diagrams(store, job, reader=reader)
    assert "machine_read" not in summary
    assert "/v1/picture/classify" not in calls
    assert "/v1/picture/positions" not in calls
    assert "/v1/picture/table" not in calls
    assert pending_pictures(store, job)["count"] == 0

    # Also verify non-Docling-classified credential picture preserves RULE_WITHHELD_PICTURE.
    store2, root2 = JobStore(tmp_path / "jobs2"), tmp_path / "in2"
    data2, doc2 = _word(
        root2 / "SecretScreen2 v1.0.docx",
        {"rId1": SCREEN_IMG},
        text=f"Root password: {SECRET_PASS}",
    )
    calls2: list[str] = []
    reader2 = _mock_reader(docs={data2: doc2}, clip=True, paddleocr_vl=True, calls=calls2)
    job2 = scan_folder(root2, store2)["job"]
    extract_documents(store2, job2, reader2, namespace="acme")
    extract_diagrams(store2, job2, reader=reader2)
    decide(store2, job2, _never_jev, reader=reader2)
    assert "/v1/picture/positions" not in calls2
    pic_decisions = [d for d in store2.load(job2).decisions if d.kind == "picture"]
    assert len(pic_decisions) == 1
    assert pic_decisions[0].rule == RULE_WITHHELD_PICTURE


@pytest.mark.parametrize("outage", [
    lambda req: (_ for _ in ()).throw(httpx.ConnectError("connection refused", request=req)),
    lambda _: httpx.Response(503, text="service busy"),
], ids=["connect-error", "http-503"])
def test_transient_screenshot_failure_leaves_picture_retryable(tmp_path, outage):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    b.write(root / "screen.png", SCREEN_IMG)
    replies: list[Any] = [outage]
    reader = _mock_reader(
        docling=False,
        clip=True,
        paddleocr_vl=True,
        classify={"label": "content", "probabilities": {"content": 0.96, "decoration": 0.04},
                  "kind_hint": "screenshot", "model": "openclip-vit-b-32-v1"},
        positions=lambda req: replies[-1](req) if callable(replies[-1]) else replies[-1],
    )
    job = scan_folder(root, store)["job"]
    first = extract_diagrams(store, job, namespace="acme", reader=reader)
    assert "machine_read" not in first
    assert pending_pictures(store, job)["count"] == 1
    assert _records(store, job) == {}

    replies.append({
        "layout_regions": [],
        "spans": [_span("Recovered Screen", 100, 100, 350, 140)],
        "finish_reason": "stop",
        "model": "paddleocr-vl-1.6",
    })
    second = extract_diagrams(store, job, namespace="acme", reader=reader)
    assert second["machine_read"] == 1
    assert pending_pictures(store, job)["count"] == 0
    (rec,) = _records(store, job).values()
    assert rec["kind"] == "screenshot"
    assert [lbl["text"] for lbl in rec["labels"]] == ["Recovered Screen"]


def test_paddleocr_vl_off_preserves_legacy_waiting_behavior(tmp_path):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    data, doc = _word(
        root / "Legacy v1.0.docx",
        {"rId1": SCREEN_IMG},
        classes={"rId1": ("screenshot_from_computer", 0.96)},
    )
    calls: list[str] = []
    reader = _mock_reader(docs={data: doc}, clip=True, paddleocr_vl=False, calls=calls)
    job = scan_folder(root, store)["job"]
    extract_documents(store, job, reader, namespace="acme")
    summary = extract_diagrams(store, job, reader=reader)
    assert "machine_read" not in summary
    assert "/v1/picture/positions" not in calls
    assert pending_pictures(store, job)["count"] == 1


def test_screenshot_record_loads_in_hivegen_library_and_masks_split_label_secret(tmp_path):
    from hive.gen.records import Library, Root, parse_id

    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    b.write(root / "screen.png", LARGE_IMG)
    reader = _mock_reader(
        clip=False,
        paddleocr_vl=True,
        positions={
            "layout_regions": [
                {"label": "header", "box": [0, 0, 2000, 120]},
                {"label": "number", "box": [1800, 0, 2000, 120]},
                {"label": "footer", "box": [0, 1080, 2000, 1200]},
            ],
            "spans": [
                _span("Service Setup", 100, 30, 400, 70),
                _span("99", 920, 30, 960, 70),
                _span("Admin password:", 100, 200, 320, 230),
                _span(SECRET_PASS, 100, 240, 320, 270),
                _span("Apply Settings", 100, 920, 340, 960),
            ],
            "finish_reason": "stop",
            "model": "paddleocr-vl-1.6",
        },
    )
    job = scan_folder(root, store)["job"]
    extract_diagrams(store, job, namespace="acme", reader=reader)
    (rec,) = _records(store, job).values()
    assert [lbl["text"] for lbl in rec["labels"]] == [
        "Service Setup",
        "Admin password:",
        "[masked]",
        "Apply Settings",
    ]
    assert SECRET_PASS not in json.dumps(rec)

    # Confirm the written YAML diagram record loads cleanly via hive.gen.records.Library.
    diagrams_dir = store.directory / job / "diagrams" / "records"
    corpus_root = tmp_path / "corpus"
    (corpus_root / "diagrams").mkdir(parents=True)
    for yaml_file in diagrams_dir.glob("*.yaml"):
        (corpus_root / "diagrams" / yaml_file.name).write_text(
            yaml_file.read_text(encoding="utf-8"), encoding="utf-8",
        )
    lib = Library([Root(corpus_root, None)])
    rid = parse_id(rec["cite"])
    assert rid is not None
    version, elem = lib.resolve(rid)
    assert elem.data["kind"] == "screenshot"
    assert elem.data["derivation"] == "ocr"
    assert [e.data["text"] for e in version.elements("label")] == [
        "Service Setup", "Admin password:", "[masked]", "Apply Settings",
    ]



@pytest.mark.parametrize("finish_reason", ["stop", "length"], ids=["positions", "docling-fallback"])
@pytest.mark.parametrize("lines", [
    ["Password:", SECRET_PASS, "Password:", "Zx7!mK2pLq"],
    ["Password", "Password:", SECRET_PASS],
], ids=["two-password-fields", "heading-above-field"])
def test_repeated_password_labels_never_leave_a_value_unmasked(tmp_path, lines, finish_reason):
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    b.write(root / "screen.png", SCREEN_IMG)
    docling_ocr = Doc()
    for line in lines:
        docling_ocr.text(line)
    reader = _mock_reader(
        docs={SCREEN_IMG: docling_ocr.json()},
        clip=False,
        positions={
            "layout_regions": [],
            "spans": [_span(line, 100, 100 + 100 * n, 320, 130 + 100 * n)
                      for n, line in enumerate(lines)],
            "finish_reason": finish_reason,
            "model": "paddleocr-vl-1.6",
        },
    )
    job = scan_folder(root, store)["job"]
    extract_diagrams(store, job, namespace="acme", reader=reader)

    (rec,) = _records(store, job).values()
    assert "[masked]" in [lbl["text"] for lbl in rec["labels"]]
    saved = "".join(path.read_text(encoding="utf-8", errors="ignore")
                    for path in (store.directory / job).rglob("*") if path.is_file())
    assert SECRET_PASS not in saved
    assert "Zx7!mK2pLq" not in saved


def test_dedup_keeps_labels_that_differ_only_in_symbols(tmp_path):
    texts = ["Qty > 10", "Qty < 10", "-5", "5", "C++", "C#", "x=1", "x!=1"]
    store, root = JobStore(tmp_path / "jobs"), tmp_path / "in"
    b.write(root / "screen.png", SCREEN_IMG)
    reader = _mock_reader(
        clip=False,
        positions={
            "layout_regions": [],
            "spans": [_span(text, 100, 100 + 80 * n, 320, 130 + 80 * n)
                      for n, text in enumerate([*texts, "QTY  &gt; 10"])],
            "finish_reason": "stop",
            "model": "paddleocr-vl-1.6",
        },
    )
    job = scan_folder(root, store)["job"]
    extract_diagrams(store, job, namespace="acme", reader=reader)

    (rec,) = _records(store, job).values()
    assert [lbl["text"] for lbl in rec["labels"]] == texts
