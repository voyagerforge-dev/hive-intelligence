"""The Visio reader: shapes and text from the page XML, edges from the Connect elements."""
import pytest

from hive.ingest.diagram.model import EXACT, GEOMETRIC
from hive.ingest.diagram.visio import read_visio
from hive.ingest.ledger import GAP, LEFT_OUT, RECORDED
from tests.ingest import visiobuild as v

CONNECTOR = {11: ("Dynamic Connector", v.shape(5, v.cells(EndArrow=4)))}


def flow(tmp_path, shapes, connects="", **more):
    return read_visio(v.vsdx(tmp_path / "flow.vsdx", [v.page(shapes, connects)], **more)
                      .read_bytes())


def boxes():
    return (v.shape(1, v.at(1, 5), "Receive widget")
            + v.shape(2, v.at(4, 5), "Check widget")
            + v.shape(3, v.at(4, 2), "Store widget"))


def edges(page):
    names = {n.key: n.label for n in page.nodes}
    return [(names[e.source], names[e.target], e.derivation, e.arrow, e.label)
            for e in page.edges]


def element(page, key):
    return next(e for e in page.elements if e.key == key)


def test_connect_elements_are_exact_edges_from_begin_to_end(tmp_path):
    shapes = boxes() + v.shape(4, v.line((1.5, 5), (3.5, 5)), "ok", master=11) + v.shape(
        5, v.line((4, 4.75), (4, 2.25)), master=11)
    connects = (v.glue(4, "End", 2) + v.glue(4, "Begin", 1)
                + v.glue(5, "Begin", 2) + v.glue(5, "End", 3))
    (page,) = flow(tmp_path, shapes, connects, masters=CONNECTOR).pages
    assert edges(page) == [
        ("Receive widget", "Check widget", EXACT, "forward", "ok"),
        ("Check widget", "Store widget", EXACT, "forward", "")]
    assert [n.label for n in page.nodes] == ["Receive widget", "Check widget", "Store widget"]
    assert {e.state for e in page.elements} == {RECORDED}
    assert len(page.elements) == 5


@pytest.mark.parametrize(("arrows", "expected"), [
    ({"BeginArrow": 4, "EndArrow": 0}, ("Check widget", "Receive widget", "forward")),
    ({"BeginArrow": 4, "EndArrow": 4}, ("Receive widget", "Check widget", "both")),
    ({"BeginArrow": 0, "EndArrow": 0}, ("Receive widget", "Check widget", "none")),
])
def test_the_arrow_heads_say_which_way_an_edge_points(tmp_path, arrows, expected):
    shapes = boxes() + v.shape(4, v.line((1.5, 5), (3.5, 5)) + v.cells(**arrows))
    (page,) = flow(tmp_path, shapes, v.glue(4, "Begin", 1) + v.glue(4, "End", 2)).pages
    ((source, target, _, arrow, _),) = edges(page)
    assert (source, target, arrow) == expected


def test_text_and_cells_come_from_the_master_when_the_shape_has_none(tmp_path):
    masters = {7: ("Task", v.shape(5, v.cells(Width=1, Height=0.5), "Default task")), **CONNECTOR}
    shapes = (v.shape(1, v.cells(PinX=1, PinY=5), master=7)
              + v.shape(2, v.cells(PinX=4, PinY=5), "Own text", master=7)
              + v.shape(4, v.line((1.5, 5), (3.5, 5)), master=11))
    (page,) = flow(tmp_path, shapes, v.glue(4, "Begin", 1) + v.glue(4, "End", 2),
                   masters=masters).pages
    assert edges(page) == [("Default task", "Own text", EXACT, "forward", "")]


def test_a_connector_glued_to_a_part_of_a_group_joins_the_group(tmp_path):
    group = v.shape(1, v.at(1, 5), "Receive widget", kind="Group",
                    children=v.shape(6, v.at(0.1, 0.1)) + v.shape(7, v.at(0.2, 0.2), "BPMN"))
    shapes = group + v.shape(2, v.at(4, 5), "Check widget") + v.shape(
        4, v.line((1.5, 5), (3.5, 5)))
    (page,) = flow(tmp_path, shapes, v.glue(4, "Begin", 6) + v.glue(4, "End", 2)).pages
    assert edges(page)[0][:2] == ("Receive widget", "Check widget")
    assert [n.label for n in page.nodes] == ["Receive widget", "Check widget"]
    assert (element(page, "6").state, element(page, "6").role) == (LEFT_OUT, "part")
    part = element(page, "7")
    assert (part.state, part.role) == (RECORDED, "part")
    assert page.nodes[0].detail == ["BPMN"]


def test_a_lane_is_a_container_and_not_a_node(tmp_path):
    lane = v.shape(1, v.at(3, 3, 6, 6), "Warehouse lane", kind="Group", structure="Container")
    (page,) = flow(tmp_path, lane + v.shape(2, v.at(1, 5), "Receive widget")).pages
    assert [n.label for n in page.nodes] == ["Receive widget"]
    assert [(x.text, x.role) for x in page.labels] == [("Warehouse lane", "container")]


def test_the_heading_of_a_lane_is_its_name_and_not_a_node(tmp_path):
    lane = v.shape(1, v.at(3, 3, 6, 6), kind="Group", structure="Container",
                   children=v.shape(7, v.at(1, 1), "Picking lane", structure="Heading"))
    (page,) = flow(tmp_path, lane + v.shape(2, v.at(1, 5), "Receive widget")).pages
    assert [n.label for n in page.nodes] == ["Receive widget"]
    assert [(x.text, x.role) for x in page.labels] == [("Picking lane", "heading")]


def test_an_end_that_is_not_glued_is_found_by_where_it_lies(tmp_path):
    shapes = boxes() + v.shape(4, v.line((1.5, 5), (3.45, 5)) + v.cells(EndArrow=4))
    (page,) = flow(tmp_path, shapes, v.glue(4, "Begin", 1)).pages
    assert edges(page) == [("Receive widget", "Check widget", GEOMETRIC, "forward", "")]


def test_a_connector_whose_end_lies_nowhere_is_a_gap(tmp_path):
    shapes = boxes() + v.shape(4, v.line((1.5, 5), (9, 9)) + v.cells(EndArrow=4), "lost")
    (page,) = flow(tmp_path, shapes, v.glue(4, "Begin", 1)).pages
    assert page.edges == []
    gap = element(page, "4")
    assert gap.state == GAP and "one end" in gap.reason and gap.text == "lost"


def test_a_connector_glued_to_an_imported_icon_joins_it_as_a_node(tmp_path):
    shapes = boxes() + v.foreign(9, "img1") + v.shape(4, v.line((1.5, 5), (1, 1.2)))
    (page,) = flow(tmp_path, shapes, v.glue(4, "Begin", 1) + v.glue(4, "End", 9),
                   media={"img1": b"\x89PNG picture"}).pages
    assert edges(page) == [("Receive widget", "", EXACT, "forward", "")]
    assert [p.key for p in page.pictures] == ["9"]
    assert (element(page, "9").state, element(page, "9").role) == (RECORDED, "node")


def test_a_connector_glued_to_another_connector_is_a_gap(tmp_path):
    shapes = boxes() + v.shape(4, v.line((1.5, 5), (3.5, 5))) + v.shape(
        5, v.line((4, 2.25), (2.5, 5)))
    connects = (v.glue(4, "Begin", 1) + v.glue(4, "End", 2)
                + v.glue(5, "Begin", 3) + v.glue(5, "End", 4))
    (page,) = flow(tmp_path, shapes, connects).pages
    assert [e.key for e in page.edges] == ["4"]
    assert element(page, "5").state == GAP


def test_shapes_with_no_text_and_no_connector_are_left_out_with_a_reason(tmp_path):
    (page,) = flow(tmp_path, boxes() + v.shape(8, v.at(8, 8))).pages
    left = element(page, "8")
    assert (left.state, left.actor) == (LEFT_OUT, "code") and "no text" in left.reason


def test_every_page_is_read_and_a_background_page_is_left_out(tmp_path):
    data = v.vsdx(tmp_path / "two.vsdx",
                  [v.page(boxes()), v.page(v.shape(1, v.at(1, 1), "Company frame"))],
                  background=(2,)).read_bytes()
    first, second = read_visio(data).pages
    assert (first.number, len(first.nodes)) == (1, 3)
    assert second.nodes == [] and second.elements[0].state == LEFT_OUT
    assert "background page" in second.elements[0].reason
    assert second.elements[0].text == "Company frame"


def test_a_picture_on_a_page_is_listed(tmp_path):
    data = v.vsdx(tmp_path / "pic.vsdx", [v.page(boxes() + v.foreign(9, "img1"))],
                  media={"img1": b"\x89PNG picture"}).read_bytes()
    (page,) = read_visio(data).pages
    assert [(p.key, p.part) for p in page.pictures] == [("9", "visio/media/img1.png")]
    assert element(page, "9").role == "picture"
