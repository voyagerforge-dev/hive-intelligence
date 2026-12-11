"""Offline tests for deterministic browser-PDF export cleaners and chrome bloat rules."""
from __future__ import annotations

import json

import pytest

from hiveingest.bloat import rules
from hiveingest.docling import DoclingReader, DoclingServe, LocalDocling
from hiveingest.document.extract import extract_documents
from hiveingest.document.pdf_clean import (
    clean_glyph_artifacts,
    strip_code_gutter,
)
from hiveingest.document.record import build
from hiveingest.jobs import JobStore
from hiveingest.ladder import RULE_BLOAT_SAFE_KEEP, Thresholds
from hiveingest.routing import decide
from hiveingest.scan import scan_folder
from tests import builders as b
from tests.doclingjson import Doc
from tests.fake_docling import FakeServe, serving

BASE = "acme/doc/export-sample@v1.0"
PROSE = "The dispatch service validates every outbound order before allocation."


# -- code-block gutter line-number stripping ----------------------------------------------------


def test_strip_code_gutter_cleans_sql_blocks_including_mid_block_page_breaks():
    sql = "1 SELECT o.order_id, o.status\n2 FROM orders o\n3 WHERE o.id = 1\n4   AND o.total > 10;"
    assert strip_code_gutter(sql) == (
        "SELECT o.order_id, o.status\nFROM orders o\nWHERE o.id = 1\n  AND o.total > 10;"
    )

    fragment = "34   AND o.warehouse_id = 42\n35   AND o.status = 'OPEN'\n36 ORDER BY o.created_at DESC;"
    assert strip_code_gutter(fragment) == (
        "  AND o.warehouse_id = 42\n  AND o.status = 'OPEN'\nORDER BY o.created_at DESC;"
    )


def test_strip_code_gutter_preserves_json_indentation_and_validity():
    raw = (
        "1 {\n"
        '2   "orderId": "ORD-100",\n'
        '3   "items": [\n'
        '4     {"sku": "SKU-1", "qty": 2}\n'
        "5   ]\n"
        "6 }"
    )
    cleaned = strip_code_gutter(raw)
    assert json.loads(cleaned) == {"orderId": "ORD-100", "items": [{"sku": "SKU-1", "qty": 2}]}


def test_strip_code_gutter_handles_java_blank_lines_and_digit_width_transition():
    raw = (
        " 9   int count = items.size();\n"
        "10\n"
        "11   return count;\n"
        "12 }"
    )
    assert strip_code_gutter(raw) == "  int count = items.size();\n\n  return count;\n}"


@pytest.mark.parametrize("is_code_block", [False, True])
@pytest.mark.parametrize(
    "code",
    [
        [
            'String sql = "SELECT 1";',
            "Connection conn = ds.getConnection();",
            "PreparedStatement ps = conn.prepareStatement(sql);",
            "ResultSet rs = ps.executeQuery();",
        ],
        [
            "List<String> names = new ArrayList<>(); // buffered",
            "Integer total = 0;",
            "String getName() {",
        ],
        ["Select * from orders;", "Select * from shipments;", "Select * from waves;"],
    ],
)
def test_strip_code_gutter_cleans_code_that_starts_with_a_capital(
    code: list[str], is_code_block: bool
):
    numbered = "\n".join(f"{number} {line}" for number, line in enumerate(code, 1))
    assert strip_code_gutter(numbered, is_code_block=is_code_block) == "\n".join(code)


def test_strip_code_gutter_preserves_surrounding_prose_in_mixed_block():
    raw = "Example query:\n1 SELECT *\n2 FROM orders\n3 WHERE id = 1"
    assert strip_code_gutter(raw) == "Example query:\nSELECT *\nFROM orders\nWHERE id = 1"


@pytest.mark.parametrize(
    "unchanged",
    [
        # Ordinary numbered prose lists with punctuation.
        "1. First step in the process\n2. Second step in the process\n3. Third step in the process",
        "1) Configure the endpoint\n2) Restart the worker\n3) Verify health",
        "1: Alpha\n2: Beta\n3: Gamma",
        # Space-separated numbered prose sentences.
        "1 Open the configuration screen.\n2 Select the warehouse profile.\n3 Save changes and restart.",
        # English prose opening with SQL-like words.
        "1 Select the warehouse from the menu.\n2 From there open the orders tab.\n3 Update the priority and click Save.",
        # Dates.
        "1 Jan 2025 Kickoff meeting\n2 Jan 2025 Architecture review\n3 Jan 2025 Deployment complete",
        # Indented quantities.
        "  10 boxes of widgets\n  11 boxes of gadgets\n  12 boxes of bolts",
        # Markdown table rows.
        "| 1 | alpha |\n| 2 | beta |\n| 3 | gamma |",
        # Too short (< 3 consecutive lines).
        "1 SELECT *\n2 FROM orders",
        # Non-consecutive numbers.
        "1 SELECT *\n3 FROM orders\n5 WHERE id = 1",
    ],
)
def test_strip_code_gutter_never_alters_prose_lists_dates_quantities_or_tables(unchanged: str):
    assert strip_code_gutter(unchanged) == unchanged


def test_pdf_record_cleans_inline_and_split_code_gutters_but_leaves_non_pdf_alone():
    doc = Doc()
    doc.page(1)
    doc.heading("Queries", page=1)
    doc.text("1 SELECT *\n2 FROM orders\n3 WHERE id = 1", "code")
    # Also simulate Docling splitting one code block into consecutive single-line text blocks.
    doc.text("46   int count = items.size();")
    doc.text("47   return count;")
    doc.text("48 }")
    doc.text("1. First step\n2. Second step\n3. Third step")

    pdf_record = build(doc.json(), BASE, "pdf", probe=None)
    assert "```\nSELECT *\nFROM orders\nWHERE id = 1\n```" in pdf_record.markdown
    assert "  int count = items.size();" in pdf_record.markdown
    assert "  return count;" in pdf_record.markdown
    assert "\n}\n" in pdf_record.markdown
    assert "1. First step\n2. Second step\n3. Third step" in pdf_record.markdown

    # Non-PDF records must remain completely verbatim.
    docx_record = build(doc.json(), BASE, "docx", probe=None)
    assert "1 SELECT *\n2 FROM orders\n3 WHERE id = 1" in docx_record.markdown
    assert "46   int count = items.size();" in docx_record.markdown


@pytest.mark.parametrize("is_code_block", [False, True])
@pytest.mark.parametrize(
    "numbered",
    [
        "1 apple 10\n2 banana 20\n3 cherry 30",
        "1 Set max_retries = 5 in the config\n2 Set timeout = 30 in the config\n3 Restart the dispatcher",
        "1 Select Orders from the menu\n2 Select Waves from the toolbar\n3 Click Release",
        '1 Click "Save", then close\n2 Click "Apply", then wait\n3 Restart the dispatcher',
        "1 Open Settings -> Users\n2 Click Add -> New user\n3 Save",
        "1 Call client.connect() first\n2 Then call client.send(data)\n3 Finally call client.close()",
        "1 Run SELECT * FROM orders;\n2 Then DELETE FROM tmp;\n3 Commit the work",
    ],
)
def test_strip_code_gutter_keeps_numbered_data_and_steps(numbered: str, is_code_block: bool):
    assert strip_code_gutter(numbered, is_code_block=is_code_block) == numbered


@pytest.mark.parametrize(
    "steps",
    [
        [
            "1 Set max_retries = 5 in the config",
            "2 Set timeout = 30 in the config",
            "3 Restart the dispatcher",
        ],
        ["1 Open Settings -> Users", "2 Click Add -> New user", "3 Save"],
        [
            "1 Call client.connect() first",
            "2 Then call client.send(data)",
            "3 Finally call client.close()",
        ],
        ["1 Run SELECT * FROM orders;", "2 Then DELETE FROM tmp;", "3 Commit the work"],
    ],
)
def test_pdf_record_keeps_numbers_of_steps_that_arrive_as_separate_paragraphs(steps: list[str]):
    doc = Doc()
    doc.page(1)
    doc.heading("Setup", page=1)
    for step in steps:
        doc.text(step)

    markdown = build(doc.json(), BASE, "pdf", probe=None).markdown
    assert all(step in markdown for step in steps)


# -- /g0 glyph artifacts ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Topic A /g0 Topic B /g0 Tag", "Topic A, Topic B, Tag"),
        ("/g0 Topic A /g0 Topic B /g0", "Topic A, Topic B"),
        ("Topic A /g0 /g0 Topic B", "Topic A, Topic B"),
        ("Labels: /g0 Topic A /g0 Topic B", "Labels: Topic A, Topic B"),
        ("/g0", ""),
        # URLs, filesystem paths, and non-standalone tokens must never change.
        ("https://example.com/g0/items", "https://example.com/g0/items"),
        ("Path /var/g0/cache stays", "Path /var/g0/cache stays"),
        ("Token /g01 stays", "Token /g01 stays"),
    ],
)
def test_clean_glyph_artifacts(raw: str, expected: str):
    assert clean_glyph_artifacts(raw) == expected


# -- deterministic export chrome bloat rules ----------------------------------------------------


@pytest.mark.parametrize(
    ("line", "expected_rule"),
    [
        ("... 24 Oct 2025, 07:16 pm 5.pptx", rules.ATTACHMENT_PREVIEW),
        ("… 03 Jan 2024, 11:45 am report.pdf", rules.ATTACHMENT_PREVIEW),
        ("Overview Deck... 14 Mar 2025, 02:30 pm 5.pptx", rules.ATTACHMENT_PREVIEW),
        ("24 Oct 2025, 07:16 pm 5.pptx", rules.ATTACHMENT_PREVIEW),
        ("Architecture Deck.pptx 24 Oct 2025, 07:16 pm", rules.ATTACHMENT_PREVIEW),
        ("0:00 / 2:24 1x", rules.VIDEO_CONTROLS),
        ("00:00 / 01:02:24 1.5x", rules.VIDEO_CONTROLS),
        ("0:00 / 2:24 1x CC Fullscreen", rules.VIDEO_CONTROLS),
        ("Play 0:00 / 4:15 1.25x Mute", rules.VIDEO_CONTROLS),
        ("0.5x 1x 1.25x 1.5x 2x", rules.VIDEO_CONTROLS),
        ("0.5x / 1x / 1.5x / 2x", rules.VIDEO_CONTROLS),
        ("Playback speed 1x", rules.VIDEO_CONTROLS),
        ("/g0", rules.GLYPH_ARTIFACT),
        ("/g0 /g0", rules.GLYPH_ARTIFACT),
    ],
)
def test_export_chrome_rules_match_unmistakable_chrome(line: str, expected_rule: str):
    assert rules.line_rule(line, "pdf") == expected_rule
    for fmt in ("docx", "pptx", "html"):
        assert rules.line_rule(line, fmt) is None


@pytest.mark.parametrize(
    "prose",
    [
        "The deployment finished on 24 Oct 2025, 07:16 pm without errors.",
        "See report.pdf from 24 Oct 2025, 07:16 pm for migration details.",
        "Updated 24 Oct 2025, 07:16 pm: retry timeout changed to 5s.",
        "Release date: 24 Oct 2025",
        "14 Mar 2025, 09:30 am",
        "06:00 / 14:00",
        "The retry window is 0:05 / 0:30 in failover mode.",
        "Video walkthrough (0:00 / 2:24): see step 3 for allocation rules.",
        "Scale throughput 2x during peak season.",
        "0.5x / 1x magnification",
        "Visit https://example.com/g0/items for reference.",
    ],
)
def test_export_chrome_rules_never_match_prose(prose: str):
    assert rules.line_rule(prose, "pdf") is None


def test_end_to_end_pdf_extraction_cleans_chrome_and_keeps_gap3_safe_keep(tmp_path):
    """End-to-end check: PDF export chrome is stripped deterministically while grey-zone prose
    still obeys Gap 3's keep-only contract (`RULE_BLOAT_SAFE_KEEP`)."""
    doc = Doc()
    doc.page(1)
    doc.heading("Runbook", page=1)
    doc.text(PROSE)
    doc.text("Topic A /g0 Topic B /g0 Tag")
    doc.text("/g0")
    doc.text("... 24 Oct 2025, 07:16 pm 5.pptx")
    doc.text("0:00 / 2:24 1x")
    doc.text("1 SELECT *\n2 FROM orders\n3 WHERE status = 'OPEN'", "code")
    legal = "This architecture guide is confidential and proprietary to Acme."
    doc.text(legal)

    folder = tmp_path / "folder"
    folder.mkdir()
    pdf_path = b.titled_pdf(folder / "Runbook v1.0.pdf", "Runbook")
    assert pdf_path.is_file()
    store = JobStore(tmp_path / "jobs")

    with serving(FakeServe(doc.json(), pending_polls=0)) as server:
        reader = DoclingReader(DoclingServe(server.url), LocalDocling(version=lambda: None))
        job = scan_folder(folder, store)["job"]
        summary = extract_documents(store, job, reader, namespace="acme")

    assert summary["failed"]["count"] == 0
    assert summary["bloat"]["rules"] == {
        rules.ATTACHMENT_PREVIEW: 1,
        rules.GLYPH_ARTIFACT: 1,
        rules.VIDEO_CONTROLS: 1,
    }

    (ver_dir,) = (store.directory / job / "documents" / "runbook").iterdir()
    text = (ver_dir / "text.md").read_text(encoding="utf-8")
    assert PROSE in text
    assert "Topic A, Topic B, Tag" in text
    assert "/g0" not in text
    assert "5.pptx" not in text
    assert "0:00 / 2:24 1x" not in text
    assert "```\nSELECT *\nFROM orders\nWHERE status = 'OPEN'\n```" in text
    assert legal in text

    # Confirm Gap 3 keep-only contract still protects grey-zone legal passage even if Jev votes remove.
    class AlwaysRemoveJev:
        def __call__(self):
            return self

        def ask(self, state, questions, *, model):
            return {
                "model": model,
                "answers": {qid: {"type": "noul", "noul": 0.01} for qid in questions},
            }

    decide(store, job, AlwaysRemoveJev(), thresholds=Thresholds(act=0.9, lean=0.6))
    (decision,) = store.load(job).decisions
    assert (decision.kind, decision.actor, decision.choice, decision.rule) == (
        "bloat",
        "code",
        "keep",
        RULE_BLOAT_SAFE_KEEP,
    )
    assert legal in (ver_dir / "text.md").read_text(encoding="utf-8")
