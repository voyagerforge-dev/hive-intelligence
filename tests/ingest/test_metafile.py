"""EMF and WMF text records with their positions."""
import pytest

from hive.ingest.diagram.metafile import read_metafile
from hive.ingest.ledger import GAP, LEFT_OUT, RECORDED
from tests.ingest import metabuild as m


def labels(page):
    return [(x.text, round(x.x, 3), round(x.y, 3)) for x in page.labels]


def test_emf_text_records_become_labels_with_their_place_in_the_picture():
    page = read_metafile(m.emf(m.font(1, 20), m.text(100, 50, "Planner"),
                               m.text(500, 250, "Broker")), "emf")
    assert labels(page) == [("Planner", 0.1, 0.1), ("Broker", 0.5, 0.5)]
    assert [e.state for e in page.elements] == [RECORDED, RECORDED]


def test_runs_that_continue_one_line_are_one_label():
    page = read_metafile(m.emf(
        m.font(1, 20), m.text(100, 50, "Pub "), m.text(140, 50, "Sub"),
        m.text(100, 80, "topic"), m.text(400, 50, "far")), "emf")
    assert [x.text for x in page.labels] == ["Pub Sub", "topic", "far"]


def test_words_written_one_record_each_keep_the_space_between_them():
    page = read_metafile(m.emf(
        m.font(1, 20), m.text(100, 50, "Order"), m.text(155, 50, "Ent"), m.text(185, 50, "ry")),
        "emf")
    assert [x.text for x in page.labels] == ["Order Entry"]


def test_the_window_and_world_transforms_place_the_text():
    page = read_metafile(m.emf(m.window(10000, 5000), m.font(1, 200),
                               m.text(5000, 2500, "Middle"), m.world(2.0, 2.0, 1000, 500),
                               m.text(1000, 500, "Moved")), "emf")
    assert labels(page) == [("Middle", 0.5, 0.5), ("Moved", 0.3, 0.3)]


def test_text_written_upwards_is_one_label():
    letters = [m.text(990, 400 - 10 * at, letter) for at, letter in enumerate("Side")]
    page = read_metafile(m.emf(m.font(1, 20, 900), *letters), "emf")
    assert [x.text for x in page.labels] == ["Side"]


def test_a_copyright_notice_and_a_page_number_in_the_margin_are_left_out():
    page = read_metafile(m.emf(
        m.font(1, 20), m.text(100, 485, "(c) 2020 Invented Ltd. All rights reserved."),
        m.text(980, 10, "5"), m.text(500, 250, "7"), m.text(100, 50, "Planner")), "emf")
    assert [x.text for x in page.labels] == ["7", "Planner"]
    left = [(e.text, e.reason.split(":")[0]) for e in page.elements if e.state == LEFT_OUT]
    assert left == [("(c) 2020 Invented Ltd. All rights reserved.", "a copyright notice"),
                    ("5", "a number alone in the margin")]


def test_gdi_plus_text_is_read_when_there_is_no_other():
    page = read_metafile(m.emf(m.emf_plus_text("Planner", 100, 50)), "emf")
    assert labels(page) == [("Planner", 0.1, 0.1)]


def test_text_written_as_glyph_numbers_is_a_gap():
    page = read_metafile(m.emf(m.text(10, 10, "ab", options=0x10)), "emf")
    assert page.labels == []
    (gap,) = [e for e in page.elements if e.state == GAP]
    assert "glyph" in gap.reason


@pytest.mark.parametrize("write", [m.wmf_text, m.wmf_ext_text])
def test_wmf_text_records_become_labels(write):
    page = read_metafile(m.wmf(m.wmf_font(20), write(100, 50, "Planner"),
                               write(500, 250, "Broker")), "wmf")
    assert labels(page) == [("Planner", 0.1, 0.1), ("Broker", 0.5, 0.5)]


def test_a_picture_without_text_records_has_no_label():
    assert read_metafile(m.emf(), "emf").labels == []


@pytest.mark.parametrize(("data", "fmt"), [(b"not a metafile", "emf"), (b"\0" * 8, "wmf")])
def test_a_broken_metafile_is_refused(data, fmt):
    with pytest.raises(ValueError):
        read_metafile(data, fmt)


def test_a_record_cut_off_ends_the_reading_with_a_gap():
    data = m.emf(m.font(1, 20), m.text(100, 50, "Planner"), m.text(100, 80, "Broker"))
    page = read_metafile(data[:-30], "emf")
    assert [x.text for x in page.labels] == ["Planner"]
    assert any(e.state == GAP and "cut off" in e.reason for e in page.elements)
