from pathlib import Path

import pytest

from hive.ingest.detect import Detection
from hive.ingest.handlers import HANDLER_KINDS, default_registry
from hive.ingest.handlers.base import Claim, FileContext, Handler
from hive.ingest.registry import ClaimConflictError, Registry


class Fixed(Handler):
    def __init__(self, name, strength):
        self.name = name
        self.strength = strength

    def claim(self, file):
        return Claim(self.strength, f"{self.name} says {self.strength}")


class Broken(Handler):
    name = "broken"

    def claim(self, file):
        raise RuntimeError("cannot read it")


def context(fmt="docx", name="a.docx", defect=None):
    return FileContext(path=Path("/nowhere") / name, relative=name, size=1, sha256="0" * 64,
                       detection=Detection(fmt, ("synthetic",), defect))


def test_exactly_one_certain_claim_wins_over_probable_ones():
    route = Registry([Fixed("a", "probable"), Fixed("b", "certain"), Fixed("c", "no")]).route(
        context())
    assert (route.state, route.handler) == ("claimed", "b")
    assert [c.handler for c in route.claims] == ["a", "b"]


def test_two_certain_claims_stop_and_name_both_handlers():
    with pytest.raises(ClaimConflictError) as stop:
        Registry([Fixed("left", "certain"), Fixed("right", "certain")]).route(context())
    assert "left" in str(stop.value) and "right" in str(stop.value)
    assert "a.docx" in str(stop.value)


def test_probable_only_claims_are_ambiguous():
    route = Registry([Fixed("a", "probable"), Fixed("b", "probable")]).route(context())
    assert (route.state, route.handler, route.candidates) == ("ambiguous", None, ("a", "b"))


def test_one_probable_claim_is_ambiguous_too():
    assert Registry([Fixed("a", "probable")]).route(context()).state == "ambiguous"


def test_no_claim_goes_to_the_catch_all_with_a_reason():
    route = Registry([Fixed("a", "no")]).route(context("onenote", "a.one"))
    assert (route.state, route.handler) == ("unhandled", "catch-all")
    assert "onenote" in route.reason


def test_a_handler_that_raises_lands_the_file_in_the_catch_all():
    route = Registry([Fixed("a", "certain"), Broken()]).route(context())
    assert (route.state, route.handler) == ("unhandled", "catch-all")
    assert "broken" in route.reason and "cannot read it" in route.reason


def test_a_defective_file_goes_to_the_catch_all_with_the_defect():
    route = Registry([Fixed("a", "certain")]).route(context(defect="corrupt ZIP container"))
    assert (route.state, route.reason) == ("unhandled", "corrupt ZIP container")


@pytest.mark.parametrize(
    ("handlers", "defect", "word"),
    [
        ([Fixed("a", "certain")], "encrypted Office file", "encrypted"),
        ([Fixed("a", "certain"), Broken()], None, "cannot read it"),
    ],
)
def test_a_pin_does_not_hide_a_defect_or_a_handler_failure(handlers, defect, word):
    route = Registry(handlers).route(context(defect=defect), pinned="a")
    assert (route.state, route.handler) == ("unhandled", "catch-all")
    assert word in route.reason


def test_handler_names_are_unique_and_the_catch_all_is_reserved():
    with pytest.raises(ValueError, match="twice"):
        Registry([Fixed("a", "no"), Fixed("a", "no")])
    with pytest.raises(ValueError, match="catch-all"):
        Registry([Fixed("catch-all", "no")])


def test_the_default_registry_holds_the_ten_handler_kinds():
    assert HANDLER_KINDS == (
        "document", "mapping", "table", "diagram", "api", "xml-schema", "dbobject",
        "template", "archive", "media",
    )
    assert default_registry().names == HANDLER_KINDS


@pytest.mark.parametrize(
    ("fmt", "handler"),
    [
        ("docx", "document"), ("doc", "document"), ("pdf", "document"), ("html", "document"),
        ("mhtml", "document"), ("markdown", "document"), ("vsdx", "diagram"),
        ("pptx", "diagram"), ("bpmn", "diagram"), ("drawio", "diagram"), ("emf", "diagram"),
        ("wmf", "diagram"), ("png", "diagram"), ("jpeg", "diagram"), ("openapi", "api"),
        ("json-schema", "api"), ("postman-collection", "api"), ("postman-environment", "api"), ("xsd", "api"),
        ("wsdl", "api"), ("sql-ddl", "dbobject"), ("information-schema-xlsx", "dbobject"),
        ("velocity", "template"),
        ("zpl", "template"), ("zip", "archive"), ("mp4", "media"), ("wav", "media"),
    ],
)
def test_each_format_has_one_certain_handler(fmt, handler):
    route = default_registry().route(context(fmt, "a"))
    assert (route.state, route.handler) == ("claimed", handler)


@pytest.mark.parametrize(
    ("fmt", "name", "candidates"),
    [
        ("xlsx", "a.xlsx", ("mapping", "table")), ("xls", "a.xls", ("mapping", "table")),
        ("csv", "a.csv", ("mapping", "table")), ("xml", "a.xml", ("xml-schema",)),
        ("sql", "a.sql", ("dbobject",)), ("text", "a.log", ("document",)),
    ],
)
def test_unsettled_formats_are_ambiguous(fmt, name, candidates):
    route = default_registry().route(context(fmt, name))
    assert (route.state, route.candidates) == ("ambiguous", candidates)


def test_a_swagger_file_goes_to_the_catch_all_and_says_why():
    route = default_registry().route(context("swagger", "a.json"))
    assert (route.state, route.handler, route.candidates) == ("unhandled", "catch-all", ())
    assert route.reason == "Swagger 2.0: hive-apispec reads OpenAPI 3 only"


def test_a_txt_file_is_certainly_a_document():
    assert default_registry().route(context("text", "a.txt")).handler == "document"


@pytest.mark.parametrize("fmt", ["onenote", "mpp", "json", "binary", "gzip", "ppt"])
def test_formats_without_a_handler_are_unhandled(fmt):
    assert default_registry().route(context(fmt, "a")).state == "unhandled"
