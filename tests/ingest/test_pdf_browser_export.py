"""Gutter line numbers of a real browser export.

`fixtures/browser-gutter*.pdf` are HTML pages with numbered code blocks that Chromium printed,
and `*.docling.json` is what Docling 2.156.0 returned for each. Docling joins the lines of a
block with a space. The expected text is the code of the page, with the characters that Docling
returned and without the gutter numbers.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hive.ingest.document.probe import probe
from hive.ingest.document.record import build

FIXTURES = Path(__file__).parent / "fixtures"


def _markdown(name: str, fmt: str = "pdf") -> str:
    source = (FIXTURES / f"{name}.pdf").read_bytes()
    document = json.loads((FIXTURES / f"{name}.docling.json").read_text(encoding="utf-8"))
    return build(document, f"acme/doc/{name}@v1.0", fmt, probe(source, "pdf")).markdown


@pytest.mark.parametrize(
    "lines",
    [
        # SQL. Line 4 ends in the number of line 5; spaced underscores repair on PDF.
        ["SELECT o.order_id, o.status", "FROM orders o",
         "INNER JOIN waves w ON w.id = o.wave_id", "WHERE o.priority = 5",
         "AND o.status = 'OPEN'", "ORDER BY o.created_at DESC;"],
        # JSON.
        ["{", '"orderId": "ORD-100"', '"lines": 4,', '"priority": "HIGH"', "}"],
        # Java.
        ['String sql = "SELECT 1";', "Connection conn = ds.getConnection();",
         "PreparedStatement ps = conn.prepareStatement(sql);", "ResultSet rs = ps.executeQuery();"],
        # The numbers in a table column of their own, which says nothing of where a line starts.
        ["SELECT w.id, w.state FROM waves w WHERE w.state = 'RELEASED' ORDER BY w.id;"],
        # One paragraph for each line.
        ["DELETE FROM staging_orders", "WHERE batch_id = 7", "AND status = 'DONE';"],
        ["UPDATE waves", "SET state = 'HELD'", "WHERE id = 9;"],
    ],
)
def test_gutter_numbers_leave_each_printed_code_block(lines: list[str]):
    assert "```\n" + "\n".join(lines) + "\n```" in _markdown("browser-gutter")


def test_numbered_steps_of_a_printed_page_keep_their_numbers():
    assert (
        "1 Open Settings -> Users and select the operator. 2 Assign the role -> Dispatcher to the "
        "account. 3 Confirm the change -> Save and sign out."
    ) in _markdown("browser-gutter")


def test_gutter_numbers_leave_a_block_that_docling_cut_in_two():
    markdown = _markdown("browser-gutter-split")
    assert (
        "SELECT o.order_id, o.status\nFROM orders o\n"
        "INNER JOIN waves w ON w.id = o.wave_id\nWHERE o.status = 'OPEN'"
    ) in markdown
    assert "- ORDER BY o.created_at DESC;" in markdown


def test_a_record_that_is_not_of_a_pdf_keeps_every_number():
    assert "1 SELECT o.order _ id" in _markdown("browser-gutter", "docx")
