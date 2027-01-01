"""The content check of a reading: the texts of the source against what the record holds."""
import pytest

from hive.ingest.diagram.check import check_runs, check_shapes
from hive.ingest.diagram.model import Label, Node, Page


def page(*labels: str) -> Page:
    return Page(1, "Page", nodes=[Node("1", "Order Planner")],
                labels=[Label(str(n), text, "text") for n, text in enumerate(labels, 2)])


def failed(found: Page) -> list[tuple[str, str]]:
    return [(e.reason.rpartition(": ")[2], e.text) for e in found.elements]


@pytest.mark.parametrize(("labels", "texts", "expected"), [
    (("Broker",), ["Order\n Planner", "Broker"], []),
    ((), ["Order Planner", "Broker"], [("the source holds this text and the record does not",
                                        "Broker")]),
    (("Invented",), ["Order Planner"], [("the record holds this text and the source does not",
                                         "Invented")]),
])
def test_the_texts_of_shapes_are_compared_both_ways(labels, texts, expected):
    found = page(*labels)
    check_shapes(found, texts, [])
    assert failed(found) == expected
    assert all(e.state == "gap" for e in found.elements)


@pytest.mark.parametrize(("labels", "runs", "expected"), [
    # A line is the runs that continue one another.
    (("Pub Sub",), ["Order ", "Planner", "Pub ", "Sub"], []),
    ((), ["Order Planner", "Broker"], [("the source holds this text and the record does not",
                                        "Broker")]),
    (("Pub Subs",), ["Order Planner", "Pub ", "Sub"], [
        ("the record holds this text and the source does not", "Pub Subs")]),
])
def test_the_lines_of_a_metafile_are_compared_with_its_runs(labels, runs, expected):
    found = page(*labels)
    check_runs(found, runs)
    assert failed(found) == expected
