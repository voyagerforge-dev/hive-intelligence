"""The closed facet taxonomy loads as data, is off when unset, and refuses a taxonomy that
cannot classify safely (empty dimension, or over the Choice 255-option limit)."""
from __future__ import annotations

import pytest

from hive.gen.facet_taxonomy import (
    FacetTaxonomyError,
    load_facet_taxonomy,
    parse_facet_taxonomy,
)


def test_parse_builds_dimensions():
    dims = parse_facet_taxonomy({"dimensions": [{"name": "topic", "options": {"a": "aa", "b": "bb"}}]})
    assert len(dims) == 1 and dims[0].name == "topic" and set(dims[0].options) == {"a", "b"}


def test_unset_is_off_not_a_refusal():
    assert load_facet_taxonomy(None) == []
    assert load_facet_taxonomy("") == []
    assert load_facet_taxonomy("   ") == []


def test_set_but_missing_path_refuses(tmp_path):
    with pytest.raises(FacetTaxonomyError):
        load_facet_taxonomy(str(tmp_path / "nope.yaml"))


def test_empty_dimension_refuses():
    with pytest.raises(FacetTaxonomyError):
        parse_facet_taxonomy({"dimensions": [{"name": "topic", "options": {}}]})


def test_over_the_choice_limit_refuses():
    opts = {str(i): str(i) for i in range(256)}
    with pytest.raises(FacetTaxonomyError):
        parse_facet_taxonomy({"dimensions": [{"name": "topic", "options": opts}]})


def test_load_from_file(tmp_path):
    p = tmp_path / "t.yaml"
    p.write_text("dimensions:\n  - name: topic\n    options:\n      rate-control: throttling\n")
    dims = load_facet_taxonomy(str(p))
    assert dims[0].name == "topic" and dims[0].options == {"rate-control": "throttling"}
