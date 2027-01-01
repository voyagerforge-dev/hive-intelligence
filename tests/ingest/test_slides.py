"""The PowerPoint reader: exact connector ends, block arrow geometry and shape accounting."""
from collections import Counter

import pytest

from hive.ingest.diagram.model import BOTH, EXACT, FORWARD, GEOMETRIC, UNDIRECTED
from hive.ingest.diagram.slides import read_slides
from hive.ingest.ledger import GAP, LEFT_OUT, RECORDED
from tests.ingest import slidebuild as s


def slide(tmp_path, tree, **more):
    (page,) = read_slides(s.deck(tmp_path / "deck.pptx", [tree], **more).read_bytes()).pages
    return page


def edges(page):
    names = {n.key: n.label for n in page.nodes}
    return [(names[e.source], names[e.target], e.derivation, e.arrow, e.label)
            for e in page.edges]


def element(page, key):
    return next(e for e in page.elements if e.key == key)


def pair(extra=""):
    return (s.sp(2, (5, 10, 20, 10), "Planner") + s.sp(3, (60, 10, 20, 10), "Broker") + extra)


def test_block_arrows_between_boxes_are_geometric_edges_with_the_text_beside_them(tmp_path):
    page = slide(tmp_path, s.interfaces())
    assert [n.label for n in page.nodes] == ["Planner", "Broker", "Warehouse"]
    assert edges(page) == [
        ("Planner", "Broker", GEOMETRIC, FORWARD, "Orders"),
        ("Broker", "Warehouse", GEOMETRIC, FORWARD, "Order lines"),
        ("Warehouse", "Broker", GEOMETRIC, FORWARD, "Stock"),
        ("Broker", "Planner", GEOMETRIC, FORWARD, "Stock report")]
    assert page.edges[0].detail == ["WID_ORD_Q"] and page.edges[0].label_key == "8"
    assert page.title == "Widget interfaces Orders and stock"


def test_every_shape_is_accounted_for_once(tmp_path):
    page = slide(tmp_path, s.interfaces())
    assert sorted(int(e.key) for e in page.elements) == list(range(2, 14))
    assert {e.state for e in page.elements} == {RECORDED}
    assert Counter(e.role for e in page.elements) == {
        "node": 3, "edge": 4, "edge label": 4, "title": 1}


def test_connector_ends_are_exact_edges(tmp_path):
    page = slide(tmp_path, pair(s.connector(4, (25, 15, 35, 0), 2, 3, words="orders")))
    assert edges(page) == [("Planner", "Broker", EXACT, FORWARD, "orders")]


def test_a_connector_glued_to_another_connector_is_a_gap(tmp_path):
    page = slide(tmp_path, pair(s.connector(4, (25, 15, 35, 0), 2, 3)
                                + s.connector(5, (25, 15, 10, 20), 2, 4)))
    assert [e.key for e in page.edges] == ["4"]
    assert element(page, "5").state == GAP


@pytest.mark.parametrize(("line", "expected"), [
    (s.heads("triangle", "none"), ("Broker", "Planner", FORWARD)),
    (s.heads("triangle", "triangle"), ("Planner", "Broker", BOTH)),
    ("", ("Planner", "Broker", UNDIRECTED)),
])
def test_the_line_ends_say_which_way_a_connector_points(tmp_path, line, expected):
    page = slide(tmp_path, pair(s.connector(4, (25, 15, 35, 0), 2, 3, line=line)))
    ((source, target, _, arrow, _),) = edges(page)
    assert (source, target, arrow) == expected


@pytest.mark.parametrize(("flip", "expected"), [
    ("", ("Planner", "Broker")), ("H", ("Broker", "Planner"))])
def test_a_connector_that_is_not_glued_is_read_from_where_its_ends_lie(tmp_path, flip, expected):
    page = slide(tmp_path, pair(s.connector(4, (25.5, 15, 34, 0), flip=flip)))
    ((source, target, derivation, _, _),) = edges(page)
    assert ((source, target), derivation) == (expected, GEOMETRIC)


def test_a_connector_glued_at_one_end_and_lost_at_the_other_is_a_gap(tmp_path):
    page = slide(tmp_path, pair(s.connector(4, (25, 15, 10, 40), 2, words="lost")))
    assert page.edges == []
    gap = element(page, "4")
    assert gap.state == GAP and "no box" in gap.reason and gap.text == "lost"


@pytest.mark.parametrize("box", [(40, 40, 30, 0), (7, 15, 10, 0)], ids=["adrift", "in a box"])
def test_a_plain_line_that_joins_no_two_boxes_is_decoration(tmp_path, box):
    page = slide(tmp_path, pair(s.connector(4, box, line="")))
    line = element(page, "4")
    assert (line.state, line.actor) == (LEFT_OUT, "code") and "no arrow head" in line.reason


@pytest.mark.parametrize(("prst", "rot", "flip", "expected"), [
    ("rightArrow", 0, "", ("Planner", "Broker")),
    ("leftArrow", 0, "", ("Broker", "Planner")),
    ("rightArrow", 180, "", ("Broker", "Planner")),
    ("rightArrow", 0, "H", ("Broker", "Planner")),
    ("notchedRightArrow", 0, "", ("Planner", "Broker")),
])
def test_a_block_arrow_points_where_its_shape_rotation_and_flip_say(
        tmp_path, prst, rot, flip, expected):
    page = slide(tmp_path, pair(s.sp(4, (28, 13, 28, 4), prst=prst, rot=rot, flip=flip)))
    assert edges(page)[0][:2] == expected


def test_a_two_headed_block_arrow_joins_both_ways(tmp_path):
    page = slide(tmp_path, pair(s.sp(4, (28, 13, 28, 4), "sync", "leftRightArrow")))
    assert edges(page) == [("Planner", "Broker", GEOMETRIC, BOTH, "sync")]


def test_a_downward_arrow_joins_the_box_above_to_the_box_below(tmp_path):
    tree = (s.sp(2, (20, 5, 30, 10), "Upper") + s.sp(3, (20, 40, 30, 10), "Lower")
            + s.sp(4, (32, 18, 6, 18), prst="downArrow")
            + s.text(5, (39, 22, 20, 6), "then"))
    assert edges(slide(tmp_path, tree)) == [("Upper", "Lower", GEOMETRIC, FORWARD, "then")]


@pytest.mark.parametrize("prst", ["rightArrow", "bentArrow"])
def test_an_arrow_whose_ends_are_not_known_is_a_gap(tmp_path, prst):
    tree = s.sp(2, (5, 10, 20, 10), "Alone") + s.sp(4, (28, 13, 28, 4), prst=prst)
    page = slide(tmp_path, tree)
    assert page.edges == [] and element(page, "4").state == GAP


def test_shapes_of_a_group_lie_where_the_group_puts_them(tmp_path):
    inner = s.sp(7, (0, 0, 200, 100), "Planner") + s.sp(8, (550, 0, 200, 100), "Broker")
    tree = s.group(6, (5, 10, 75, 10), (0, 0, 750, 100), inner) + s.sp(
        4, (28, 13, 28, 4), prst="rightArrow")
    page = slide(tmp_path, tree)
    assert edges(page)[0][:3] == ("Planner", "Broker", GEOMETRIC)
    assert element(page, "6").role == "group"


def test_a_picture_that_a_connector_joins_is_a_node_and_a_picture(tmp_path):
    tree = (s.sp(2, (5, 10, 20, 10), "Planner") + s.pic(3, (60, 10, 20, 10), "img", "Printer")
            + s.connector(4, (25, 15, 35, 0), 2, 3))
    page = slide(tmp_path, tree, media={"img": b"\x89PNG printer"})
    assert edges(page) == [("Planner", "Printer", EXACT, FORWARD, "")]
    assert [(p.key, p.part, p.alt) for p in page.pictures] == [
        ("3", "ppt/media/img.png", "Printer")]


def test_a_slide_with_no_connector_or_arrow_is_not_a_diagram(tmp_path):
    tree = s.sp(2, (5, 10, 60, 40), "Agenda") + s.pic(3, (80, 10, 20, 10), "img")
    page = slide(tmp_path, tree, media={"img": b"\x89PNG logo"})
    assert page.nodes == [] and page.edges == []
    (only,) = page.elements
    assert (only.state, only.role) == (LEFT_OUT, "slide")
    assert "no connector or arrow" in only.reason
    assert [p.key for p in page.pictures] == ["3"]


def test_what_a_diagram_slide_does_not_read_is_listed(tmp_path):
    tree = s.interfaces() + (
        s.graphic(20, (5, 72, 20, 2), "table") + s.graphic(21, (30, 72, 20, 2), "diagram")
        + s.sp(22, (0, 0, 133, 75)) + s.sp(23, (120, 71, 10, 3), "7", placeholder="sldNum"))
    page = slide(tmp_path, tree)
    assert len(page.edges) == 4
    assert (element(page, "20").state, element(page, "21").state) == (LEFT_OUT, GAP)
    assert element(page, "22").state == LEFT_OUT and element(page, "23").state == LEFT_OUT


def test_a_placeholder_without_a_place_takes_the_place_of_its_layout(tmp_path):
    layout = s.sp(2, (5, 2, 123, 8), placeholder="title")
    tree = s.sp(9, None, "Placed by the layout", placeholder="title") + pair(
        s.sp(4, (28, 13, 28, 4), prst="rightArrow"))
    page = slide(tmp_path, tree, layout=layout)
    assert page.title == "Placed by the layout" and element(page, "9").role == "title"


def test_slides_are_read_in_the_order_of_the_presentation(tmp_path):
    data = s.deck(tmp_path / "two.pptx", [s.interfaces(), s.sp(2, (5, 5, 5, 5), "End"),
                                          s.interfaces()], order=[2, 1])
    assert [(p.number, bool(p.edges)) for p in read_slides(data.read_bytes()).pages] == [
        (1, False), (2, True)]
