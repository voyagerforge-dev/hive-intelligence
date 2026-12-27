"""The readers turn real model answers into the v1 contract's shapes.

Each fixture is a recorded output from the pinned model: PaddleOCR-VL-1.6's
`Table Recognition:` on a feature matrix with a title banner and on a bar chart, its
`Spotting:` on a putaway form screenshot, and CLIP's 17 logits for five pictures.
"""

from __future__ import annotations

import json
from pathlib import Path

from hive_reader import clip, guard, otsl, spotting

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def row(table: dict, number: int) -> list[dict]:
    return [cell for cell in table["cells"] if cell["row"] == number]


def test_a_table_grid_keeps_its_banner_span_and_every_check_mark():
    table = otsl.parse(fixture("table-recognition-feature-matrix.txt"))

    assert (table["num_rows"], table["num_cols"]) == (8, 5)
    assert row(table, 0) == [{
        "row": 0, "col": 0, "col_span": 5,
        "text": "Warehouse scanner firmware 4.2 - supported features",
    }]
    marks = [[cell["text"] for cell in row(table, r)][1:4] for r in range(2, 8)]
    assert marks == [
        ["☑", "☑", "☑"],
        ["☒", "☑", "☑"],
        ["☑", "☑", "☒"],
        ["☒", "☒", "☑"],
        ["☒", "☑", "☑"],
        ["☑", "☒", "☑"],
    ]


def test_the_first_row_below_a_title_banner_is_the_column_header():
    table = otsl.parse(fixture("table-recognition-feature-matrix.txt"))

    assert [cell for cell in table["cells"] if cell.get("column_header")] == [
        {"row": 1, "col": 0, "column_header": True, "text": "Feature"},
        {"row": 1, "col": 1, "column_header": True, "text": "Model A100"},
        {"row": 1, "col": 2, "column_header": True, "text": "Model B220"},
        {"row": 1, "col": 3, "column_header": True, "text": "Model C310"},
        {"row": 1, "col": 4, "column_header": True, "text": "Notes"},
    ]


def test_empty_cells_stay_in_the_grid_with_no_text():
    table = otsl.parse(fixture("table-recognition-bar-chart.txt"))

    assert (table["num_rows"], table["num_cols"]) == (5, 6)
    assert row(table, 1)[0] == {"row": 1, "col": 0, "column_header": True, "text": ""}
    assert [cell["text"] for cell in row(table, 2)] == ["800", "", "", "800", "", ""]


def test_an_answer_with_no_cell_is_no_table():
    assert otsl.parse("") is None
    assert otsl.parse("Orders shipped per week") is None
    # Continuation markers alone open no cell, so they describe no grid either.
    assert otsl.parse("<lcel><lcel><nl><ucel><nl>") is None


def test_spotting_gives_each_text_run_its_four_corners():
    spans = spotting.parse(fixture("spotting-putaway-form.txt"))

    assert [span["text"] for span in spans] == [
        "Inventory Console Dashboard Receiving", "Putaway.", "Reports",
        "Create putaway task", "Pallet ID", "PLT-0042817", "Source location", "DOCK-03",
        "Destination zone", "Aisle 14-High bay", "Priority", "Normal", "Save task", "Cancel",
    ]
    assert spans[5]["polygon"] == [[137, 243], [242, 243], [242, 269], [137, 269]]


def test_the_guard_passes_a_long_real_table_and_stops_a_row_written_over_and_over():
    answer = fixture("table-recognition-feature-matrix.txt")
    rows = answer.split("<nl>")[2:-1]
    long_table = "<nl>".join(f"{r} batch {n}" for n in range(40) for r in rows) + "<nl>"
    looping = answer + (rows[0] + "<nl>") * 40

    assert len(long_table) > guard.WINDOW
    assert not guard.repeating(long_table)
    assert guard.repeating(looping)


def test_clip_calls_tables_charts_and_screens_content_and_a_logo_and_photo_decoration():
    logits = json.loads(fixture("clip-logits.json"))

    answers = {name: clip.decide(values) for name, values in logits.items()}

    assert {name: (a["label"], a["kind_hint"]) for name, a in answers.items()} == {
        "table.png": ("content", "screenshot"),
        "chart.png": ("content", "chart"),
        "screen.png": ("content", "screenshot"),
        "logo.png": ("decoration", "icon"),
        "photo.jpg": ("decoration", "photo"),
    }
    # The held-out set was 98/98 right at a probability of 0.90 or more.
    assert all(max(a["probabilities"].values()) >= 0.90 for a in answers.values())
