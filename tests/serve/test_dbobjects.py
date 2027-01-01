import json
import os
import threading

import pytest

from hive.serve import dbobjects
from hive.serve.dbobjects import search


@pytest.fixture(autouse=True)
def _fresh_index_cache():
    """The index is cached per process; no test may see another's."""
    dbobjects.clear_cache()
    yield
    dbobjects.clear_cache()


def _seed(tmp_path):
    d = tmp_path / "widgets" / "db"
    d.mkdir(parents=True)
    rows = [
        {"id": "widgets/db/tables/ALLOCATION", "kind": "table", "module": "STOCK", "product": "widgets",
         "title": "ALLOCATION, order allocation records",
         "description": "Holds allocation of inventory to orders", "tags": ["table", "STOCK"]},
        {"id": "widgets/db/tables/STAGING_EVENT", "kind": "table", "module": "SALES", "product": "widgets",
         "title": "STAGING_EVENT", "description": "Stage inbound inventory events",
         "tags": ["table", "SALES"]},
        {"id": "widgets/db/plsql/SALES_ALLOC", "kind": "package", "module": "SALES", "product": "widgets",
         "title": "SALES_ALLOC", "description": "Allocation package", "tags": ["plsql", "SALES"]},
    ]
    (d / "manifest.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def test_search_by_comment_keyword_and_filters(tmp_path):
    _seed(tmp_path)
    hits = search(tmp_path, "allocation")
    ids = [h["id"] for h in hits]
    assert "widgets/db/tables/ALLOCATION" in ids and "widgets/db/plsql/SALES_ALLOC" in ids
    assert "widgets/db/tables/STAGING_EVENT" not in ids     # no 'allocation' match
    assert [h["id"] for h in search(tmp_path, "allocation", kind="table")] == ["widgets/db/tables/ALLOCATION"]
    assert search(tmp_path, "inbound", module="SALES")[0]["id"] == "widgets/db/tables/STAGING_EVENT"
    assert len(search(tmp_path, "allocation", limit=1)) == 1


def test_missing_manifest_returns_empty(tmp_path):
    assert search(tmp_path, "allocation") == []


def test_projected_fields_only(tmp_path):
    _seed(tmp_path)
    hit = search(tmp_path, "allocation")[0]
    assert set(hit.keys()) == {"id", "kind", "module", "product", "title", "description"}


def test_ranking_more_tokens_matched_first(tmp_path):
    _seed(tmp_path)
    hits = search(tmp_path, "allocation order inventory")
    ids = [h["id"] for h in hits]
    # ALLOCATION table matches all three tokens; SALES_ALLOC only matches 'allocation'
    assert ids[0] == "widgets/db/tables/ALLOCATION"


def test_search_matches_a_fragment_of_an_object_name(tmp_path):
    """A half-remembered name is how an agent reaches a schema object.

    Object names are identifiers, not English words, so this door matches substrings:
    `alloc` has to reach `ALLOCATION` and `stag` has to reach `STAGING_EVENT`.
    Whole-token matching, which `find_concepts` uses, would return neither.
    """
    _seed(tmp_path)
    assert "widgets/db/tables/ALLOCATION" in [h["id"] for h in search(tmp_path, "alloc")]
    assert [h["id"] for h in search(tmp_path, "stag")] == ["widgets/db/tables/STAGING_EVENT"]


# --- ranking: natural-language schema question ---------------------------------------------

SERIALISED_QUESTION = "How do we tell if a catalog part is serialised or non-serialised in Shop?"
PART_ID = "shop/db/schemas/catalog/Part_1a2b3c4d~5e6f70"


def _write(tmp_path, rows, product="shop"):
    d = tmp_path / product / "db"
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def _row(row_id, kind, title, description, module="catalog", tags=None):
    return {"id": row_id, "kind": kind, "module": module, "product": "shop", "title": title,
            "description": description, "tags": tags if tags is not None else [kind, module]}


def _serialised_corpus():
    """The shape that failed: the Part schema object, whose description names the field that
    answers the question, extension objects that share the words `part` and `is`, and user-exit
    callouts whose long descriptions contain `in`, `is`, `or`, `an` and `if`."""
    rows = [
        _row(PART_ID, "schema", "Part",
             "Catalog Part Record. Serialised or non-serialised tracking is set by TrackingGroupId "
             "(value SERIAL_NUMBER means serialised) and SerialTrackingMode"),
    ]
    for n in range(1, 6):
        rows.append(_row(f"shop/db/schemas/catalog/PartExtension{n}", "schema", f"PartExtension{n}",
                         "Extension fields of a Part, customer defined; the part is looked up by its key.",
                         module="catalog"))
    for n in range(40):   # alphabetically before every other id: the old tie-break winners
        rows.append(_row(
            f"shop/db/callouts/aux-svcs/AuxServices__Document__UserExit__Processor{n}", "callout",
            f"AuxServices:Document:UserExit:Processor{n} - document pre processor",
            "This user exit is called in the document flow before an answer is accepted, or if it "
            "is rejected, and an exception is raised in the caller when the check fails.",
            module="aux-svcs"))
    rows.append(_row("shop/db/schemas/inventory/SerialNumberCount", "schema", "SerialNumberCount",
                     "Entity to store counted serial numbers", module="inventory"))
    return rows


def test_serialised_question_ranks_the_object_that_names_the_field_first(tmp_path):
    _write(tmp_path, _serialised_corpus())
    hits = search(tmp_path, SERIALISED_QUESTION, limit=10)
    assert hits[0]["id"] == PART_ID
    kinds = [h["kind"] for h in hits[:3]]
    assert "callout" not in kinds


def test_function_words_alone_match_nothing(tmp_path):
    _write(tmp_path, _serialised_corpus())
    assert search(tmp_path, "how do we find if it is or in an", limit=10) == []
    assert search(tmp_path, "   ??? ", limit=10) == []


def test_punctuation_does_not_stick_to_a_term(tmp_path):
    _write(tmp_path, _serialised_corpus())
    assert PART_ID in [h["id"] for h in search(tmp_path, "serialised?", limit=3)]


def test_a_rare_word_outweighs_a_common_one(tmp_path):
    _write(tmp_path, _serialised_corpus())
    # `part` is in the description of six rows and the name of five; `serial` is in two.
    assert search(tmp_path, "part serial", limit=1)[0]["id"] == PART_ID


def test_stemmed_forms_meet(tmp_path):
    _write(tmp_path, _serialised_corpus())
    for query in ("serialised", "serialized", "serial", "serials"):
        ids = [h["id"] for h in search(tmp_path, query, limit=10)]
        assert PART_ID in ids, query


@pytest.mark.parametrize("singular,plural", [
    ("service", "services"), ("value", "values"), ("price", "prices"), ("package", "packages"),
    ("status", "statuses"), ("address", "addresses"), ("class", "classes"),
    ("category", "categories"), ("entry", "entries"), ("property", "properties"),
    ("tax", "taxes"), ("box", "boxes"), ("bin", "bins"), ("lot", "lots"), ("fee", "fees"),
    ("type", "types"), ("database", "databases"), ("size", "sizes"),
    ("organization", "organizations"), ("customisation", "customisations"), ("serialise", "serialises"),
    ("alias", "aliases"), ("analysis", "analyses"), ("schema", "schemas"), ("case", "cases"),
])
def test_singular_and_plural_forms_meet_in_both_directions(tmp_path, singular, plural):
    for name, query in ((plural, singular), (singular, plural)):
        row_id = f"shop/db/t/{name.upper()}"
        _write(tmp_path, [_row(row_id, "table", name.upper(), "Rows", module="m")])
        assert [h["id"] for h in search(tmp_path, query)] == [row_id], (name, query)


@pytest.mark.parametrize("term,name", [
    ("store", "ITEM_HISTORY"), ("state", "STATUS_CODE"), ("route", "ROUTINE_LOG"),
    ("role", "INVENTORY_CONTROL"), ("lane", "WAVE_PLAN"), ("site", "IN_TRANSIT"),
])
def test_a_term_is_not_a_fragment_of_an_unrelated_word(tmp_path, term, name):
    _write(tmp_path, [_row(f"shop/db/t/{name}", "table", name, "Rows", module="m")])
    assert search(tmp_path, term) == []


@pytest.mark.parametrize("term,name", [
    ("type", "itemtype"), ("code", "STATUSCODE"), ("zone", "pickzone"), ("source", "RESOURCE"),
    ("category", "itemcategories"), ("categories", "itemcategory"), ("entry", "LINEENTRIES"),
    ("property", "ITEMPROPERTIES"),
])
def test_a_term_is_a_fragment_of_a_compound_name_that_ends_in_it(tmp_path, term, name):
    row_id = f"shop/db/t/{name}"
    _write(tmp_path, [_row(row_id, "table", name, "Rows", module="m")])
    assert [h["id"] for h in search(tmp_path, term)] == [row_id]


def test_the_object_named_for_a_plural_outranks_a_description_that_uses_it(tmp_path):
    _write(tmp_path, [
        _row("shop/db/schemas/m/Organization", "schema", "Organization", "A legal entity", module="m"),
        _row("shop/db/schemas/m/Facility", "schema", "Facility", "A site shared across organizations", module="m"),
    ])
    for query in ("organization", "organizations"):
        assert search(tmp_path, query)[0]["id"] == "shop/db/schemas/m/Organization", query


def test_a_short_plural_is_not_a_fragment(tmp_path):
    _write(tmp_path, [
        _row("shop/db/t/USER_LOGS", "table", "USER_LOGS", "Rows", module="m"),
        _row("shop/db/t/CATALOG", "table", "CATALOG", "Rows", module="m"),
        _row("shop/db/t/ITEM_FEEDBACK", "table", "ITEM_FEEDBACK", "Rows", module="m"),
    ])
    assert [h["id"] for h in search(tmp_path, "logs")] == ["shop/db/t/USER_LOGS"]
    assert search(tmp_path, "fees") == []


def test_a_fragment_reaches_a_name_but_not_a_description(tmp_path):
    _write(tmp_path, [
        _row("shop/db/t/ALLOCATION_RULE", "table", "ALLOCATION_RULE", "Rules", module="m"),
        _row("shop/db/t/ZONE_MAP", "table", "ZONE_MAP", "Rows written by the allocator nightly", module="m"),
    ])
    assert [h["id"] for h in search(tmp_path, "alloc")] == ["shop/db/t/ALLOCATION_RULE"]


def test_name_hit_outranks_description_hit(tmp_path):
    _write(tmp_path, [
        _row("shop/db/schemas/m/Alpha", "schema", "Alpha", "Holds a reservation for stock", module="m"),
        _row("shop/db/schemas/m/Reservation", "schema", "Reservation", "Alpha", module="m"),
    ])
    assert [h["id"] for h in search(tmp_path, "reservation", limit=2)] == [
        "shop/db/schemas/m/Reservation", "shop/db/schemas/m/Alpha"]


def test_an_exact_word_outranks_a_fragment(tmp_path):
    _write(tmp_path, [
        _row("shop/db/t/ALLOCATION_RULE", "table", "ALLOCATION_RULE", "Rules", module="m"),
        _row("shop/db/t/ALLOC", "table", "ALLOC", "Short name", module="m"),
    ])
    assert search(tmp_path, "alloc", limit=2)[0]["id"] == "shop/db/t/ALLOC"
    assert len(search(tmp_path, "alloc", limit=2)) == 2     # the fragment still reaches the longer name


def test_camel_case_object_name_is_searchable_by_its_words_and_whole(tmp_path):
    _write(tmp_path, [_row("shop/db/schemas/m/SerialTrackingMode", "schema", "SerialTrackingMode",
                           "How serial numbers are tracked", module="m")])
    for query in ("serial tracking mode", "SerialTrackingMode", "serialtracking"):
        assert search(tmp_path, query), query


def test_a_hash_suffixed_id_is_searched_by_its_object_name(tmp_path):
    _write(tmp_path, [_row("shop/db/schemas/catalog/Part_a1b2c3d4~5e6f70", "schema", "", "", module="catalog")])
    assert search(tmp_path, "part")
    assert search(tmp_path, "a1b2c3d4") == []


def test_kind_and_module_filters_still_apply_to_the_new_ranking(tmp_path):
    _write(tmp_path, _serialised_corpus())
    assert {h["kind"] for h in search(tmp_path, SERIALISED_QUESTION, kind="callout", limit=5)} == set()
    assert {h["kind"] for h in search(tmp_path, "document processor", kind="callout", limit=5)} == {"callout"}
    assert {h["module"] for h in search(tmp_path, "serial", module="inventory", limit=5)} == {"inventory"}


def test_ties_break_on_id(tmp_path):
    _write(tmp_path, [_row(f"shop/db/t/T{n}", "table", "Same", "same", module="m") for n in (3, 1, 2)])
    assert [h["id"] for h in search(tmp_path, "same")] == ["shop/db/t/T1", "shop/db/t/T2", "shop/db/t/T3"]


# --- the manifest is parsed once and reloaded when it changes -------------------------------

@pytest.fixture
def builds(monkeypatch):
    """Count how many times a manifest set is parsed."""
    calls = []
    real = dbobjects._build

    def counting(manifests):
        calls.append([m.name for m in manifests])
        return real(manifests)

    monkeypatch.setattr(dbobjects, "_build", counting)
    return calls


def test_manifest_is_parsed_once_across_searches(tmp_path, builds):
    _seed(tmp_path)
    for query in ("allocation", "inbound", "alloc", "dom"):
        search(tmp_path, query)
    assert len(builds) == 1


def test_manifest_is_not_reread_on_a_search(tmp_path, monkeypatch):
    _seed(tmp_path)
    search(tmp_path, "allocation")

    def boom(self, *a, **k):
        raise AssertionError("the manifest was opened again")

    monkeypatch.setattr(type(tmp_path / "x"), "open", boom)
    monkeypatch.setattr(type(tmp_path / "x"), "read_text", boom)
    assert search(tmp_path, "allocation")


def test_manifest_is_reloaded_when_the_file_changes(tmp_path, builds):
    _seed(tmp_path)
    assert search(tmp_path, "brand") == []
    manifest = tmp_path / "widgets" / "db" / "manifest.jsonl"
    before = manifest.stat()
    with manifest.open("a") as f:
        f.write(json.dumps({"id": "widgets/db/tables/BRAND_NEW", "kind": "table", "module": "STOCK",
                            "product": "widgets", "title": "BRAND_NEW", "description": "added later",
                            "tags": []}) + "\n")
    os.utime(manifest, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))   # even on a coarse clock
    assert [h["id"] for h in search(tmp_path, "brand")] == ["widgets/db/tables/BRAND_NEW"]
    assert len(builds) == 2
    search(tmp_path, "brand")
    assert len(builds) == 2     # and then cached again


def test_manifest_is_reloaded_when_only_the_mtime_changes(tmp_path, builds):
    _seed(tmp_path)
    search(tmp_path, "allocation")
    manifest = tmp_path / "widgets" / "db" / "manifest.jsonl"
    stat = manifest.stat()
    os.utime(manifest, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
    search(tmp_path, "allocation")
    assert len(builds) == 2


def test_a_manifest_that_appears_or_vanishes_is_noticed(tmp_path, builds):
    assert search(tmp_path, "allocation") == []
    _seed(tmp_path)
    assert search(tmp_path, "allocation")
    (tmp_path / "widgets" / "db" / "manifest.jsonl").unlink()
    assert search(tmp_path, "allocation") == []


def test_two_corpora_do_not_share_an_index(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    _write(a, [_row("shop/db/t/ONLY_A", "table", "ONLY_A", "alpha only", module="m")])
    _write(b, [_row("shop/db/t/ONLY_B", "table", "ONLY_B", "beta only", module="m")])
    assert [h["id"] for h in search(a, "only")] == ["shop/db/t/ONLY_A"]
    assert [h["id"] for h in search(b, "only")] == ["shop/db/t/ONLY_B"]
    assert [h["id"] for h in search(a, "only")] == ["shop/db/t/ONLY_A"]


def test_concurrent_first_searches_parse_once(tmp_path, builds):
    _write(tmp_path, _serialised_corpus())
    start = threading.Barrier(8)
    results, errors = [], []

    def worker():
        try:
            start.wait()
            results.append(search(tmp_path, SERIALISED_QUESTION, limit=3)[0]["id"])
        except Exception as exc:   # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert results == [PART_ID] * 8
    assert len(builds) == 1


def test_warm_builds_the_index_before_the_first_search(tmp_path, builds):
    _seed(tmp_path)
    dbobjects.warm(tmp_path).join(timeout=30)
    assert len(builds) == 1
    assert search(tmp_path, "allocation")
    assert len(builds) == 1


def test_warm_does_not_raise_on_a_corrupt_manifest(tmp_path, caplog):
    d = tmp_path / "shop" / "db"
    d.mkdir(parents=True)
    (d / "manifest.jsonl").write_text("{not json\n")
    dbobjects.warm(tmp_path).join(timeout=30)
    assert "could not pre-build" in caplog.text
    with pytest.raises(ValueError):      # the search that needs the index reports it
        search(tmp_path, "anything")


def test_index_holds_only_what_the_tool_returns(tmp_path):
    """The manifest rows carry operation ids, anchors and example bodies the tool never returns;
    keeping them would hold the whole file in memory again."""
    row = _row("shop/db/t/X", "table", "X", "x thing", module="m")
    row["body"] = "z" * 100_000
    _write(tmp_path, [row])
    search(tmp_path, "thing")
    index = next(iter(dbobjects._cache.values()))[1]
    assert all(len(r) == 6 for r in index.rows)
    assert "z" * 1000 not in repr(index.rows)
