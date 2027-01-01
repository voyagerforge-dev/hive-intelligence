"""Reading the records of a corpus: ids, client scope, elements and changes between versions."""
from __future__ import annotations

import pytest

from hive.gen.records import (
    Library,
    RecordError,
    Unresolved,
    _normalize_spaced_identifiers,
    extract_record_anchors,
    ids_in,
    parse_id,
    record_roots,
    require_shared_records,
    strip_frontmatter,
)
from tests.gen.recordbuild import diagram, document, mapping

COLUMNS = ["Component", "Topic", "Service"]
SPROCKET = ["sprocket", "WID_SPROCKET", "StoreSprocket"]
GEAR = ["gear", "WID_GEAR", "StoreGear"]
DESIGN = "acme/doc/widget-design"


def design(root, version, rows=(SPROCKET, GEAR), *, extra_table=False, note="Topics follow.",
           number="4", **more):
    overview = [(1, "1", "Purpose", "purpose", ["Why widgets."])]
    if extra_table:
        overview[0][4].append(("table", ["Term", "Meaning"], [["ASN", "advance notice"]]))
    return document(root, DESIGN, version, [
        *overview,
        (1, number, "List of widgets", "list-of-widgets", [
            note, ("table", COLUMNS, [list(r) for r in rows]),
            ("figure", "a" * 64, "Widget flow", ["Booth", "Rack"])]),
        (2, f"{number}.1", "Curing", "curing", ["Cure for five minutes."]),
    ], **more)


@pytest.fixture
def corpus(tmp_path):
    """records/<product>/ holds shared records, clients/<client>/ holds client records."""
    clients, shared = tmp_path / "clients", tmp_path / "records"
    design(clients / "acme", "v1.2")
    document(shared / "widgets", "widgets/doc/handbook", "v1",
             [(1, "", "Start", "start", ["Shared words."])])
    (clients / "beta").mkdir(parents=True)
    return tmp_path


def library(corpus, client=None):
    return Library(record_roots(corpus / "records", corpus / "clients", client))


def resolve(corpus, record_id, client="acme"):
    return library(corpus, client).resolve(parse_id(record_id))


def changed(corpus, record_id, client="acme"):
    return library(corpus, client).change(parse_id(record_id))


# -- ids ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("text, record, kind, version, anchor", [
    ("acme/doc/widget-design@v1.2#t4.r9", "acme/doc/widget-design", "doc", "v1.2", "t4.r9"),
    ("acme/mapping/paint-widget@sha-0a1b2c3d#colours.r8", "acme/mapping/paint-widget",
     "mapping", "sha-0a1b2c3d", "colours.r8"),
    ("doc/handbook@v1", "doc/handbook", "doc", "v1", None),
    ("a/b/diagram/flow@v2~0a1b2c3d#p2-e6", "a/b/diagram/flow", "diagram", "v2~0a1b2c3d", "p2-e6"),
    ("acme/table/matrix@v3#cases.r2", "acme/table/matrix", "table", "v3", "cases.r2"),
])
def test_a_record_id_is_read_into_its_parts(text, record, kind, version, anchor):
    found = parse_id(text)
    assert (found.record, found.kind, found.version, found.anchor) == (record, kind, version, anchor)
    assert str(found) == text


@pytest.mark.parametrize("text", [
    "clients/acme/memory/note", "https://example.org/doc/page@v1", "docs/widgets.md",
    "Widget design, version 1.2", "acme/doc/widget-design",
])
def test_other_references_are_not_record_ids(text):
    assert parse_id(text) is None
    assert ids_in(text) == []


def test_a_record_id_inside_other_text_is_found():
    [found] = ids_in("see (acme/doc/widget-design@v1.2#t4.r9), the sprocket row")
    assert "acme/doc/widget-design@v1.2#t4.r9" in found


# -- elements -----------------------------------------------------------------------------------

def test_a_table_row_resolves_to_its_fields(corpus):
    _, element = resolve(corpus, f"{DESIGN}@v1.2#t1.r1")
    assert element.type == "row"
    assert element.data["fields"]["Topic"] == "WID_SPROCKET"


@pytest.mark.parametrize("anchor, kind", [
    (None, "record"), ("list-of-widgets", "section"), ("t1", "table"), ("t1.r0", "column row"),
    ("fig01", "figure"),
])
def test_each_citable_element_of_a_document_resolves(corpus, anchor, kind):
    record_id = f"{DESIGN}@v1.2" + (f"#{anchor}" if anchor else "")
    assert resolve(corpus, record_id)[1].type == kind


def test_a_section_holds_its_text_and_its_subsections(corpus):
    version, _ = resolve(corpus, f"{DESIGN}@v1.2#list-of-widgets")
    whole = version.section_text("list-of-widgets")
    assert "WID_SPROCKET" in whole and "five minutes" in whole
    assert "Why widgets" not in whole
    assert "five minutes" not in version.section_text("list-of-widgets", subsections=False)


def test_text_before_the_first_heading_is_the_front_matter_section(corpus):
    design(corpus / "clients" / "acme", "v1.3", front=["A cover line."])
    version, element = resolve(corpus, f"{DESIGN}@v1.3#front-matter")
    assert element.type == "section"
    assert version.section_text("front-matter") == "A cover line."


def test_a_tracked_change_resolves(corpus):
    design(corpus / "clients" / "acme", "v1.3", note=("change", "inserted", "{++new++}"))
    _, element = resolve(corpus, f"{DESIGN}@v1.3#chg-1")
    assert element.type == "change" and element.data["change"] == "inserted"


@pytest.mark.parametrize("anchor, said", [
    ("t9.r9", "no element"), ("made-up", "no element"), ("p1", "cite its section"),
])
def test_an_anchor_that_the_record_does_not_hold_is_refused(corpus, anchor, said):
    with pytest.raises(Unresolved, match=said):
        resolve(corpus, f"{DESIGN}@v1.2#{anchor}")


def test_a_left_out_element_is_refused_with_its_reason(corpus):
    design(corpus / "clients" / "acme", "v1.3", ledger=[
        {"id": f"{DESIGN}@v1.3#left-1", "kind": "page footer", "state": "left out",
         "reason": "Docling furniture layer", "actor": "code", "text": "footer"}])
    with pytest.raises(Unresolved, match="left out: Docling furniture layer"):
        resolve(corpus, f"{DESIGN}@v1.3#left-1")


def test_a_section_whose_text_was_left_out_is_refused(corpus):
    directory = design(corpus / "clients" / "acme", "v1.3")
    text = (directory / "text.md").read_text()
    (directory / "text.md").write_text(text.replace("## 1 Purpose {#purpose}", ""))
    with pytest.raises(Unresolved, match="not in the text"):
        resolve(corpus, f"{DESIGN}@v1.3#purpose")


def test_a_missing_record_and_a_missing_version_are_told_apart(corpus):
    with pytest.raises(Unresolved, match="there is no record acme/doc/nothing"):
        resolve(corpus, "acme/doc/nothing@v1#t1.r1")
    with pytest.raises(Unresolved, match=r"has no version v9\.9; it has v1\.2"):
        resolve(corpus, f"{DESIGN}@v9.9#t1.r1")


def test_mapping_sheets_and_rows_resolve(corpus):
    mapping(corpus / "clients" / "acme", "acme/mapping/paint-widget", "v1",
            [("Colours", "colours", [(8, {"Field": "GlossKind", "Target value": "gloss"})])])
    _, row = resolve(corpus, "acme/mapping/paint-widget@v1#colours.r8")
    assert row.type == "sheet row" and row.data["fields"]["Target value"] == "gloss"
    assert resolve(corpus, "acme/mapping/paint-widget@v1#colours")[1].type == "sheet"


def test_table_records_live_beside_mapping_records(corpus):
    mapping(corpus / "records" / "widgets", "widgets/table/matrix", "v1",
            [("Cases", "cases", [(2, {"Case": "TC-1"})])], kind="table")
    _, row = resolve(corpus, "widgets/table/matrix@v1#cases.r2", client=None)
    assert row.data["fields"] == {"Case": "TC-1"}


def test_diagram_nodes_edges_and_labels_resolve(corpus):
    diagram(corpus / "clients" / "acme", "acme/diagram/flow", "v1",
            {"n1": "Booth", "n2": "Rack"}, [("e6", "n1", "n2", "jobs")],
            labels={"title": "Paint flow"})
    _, edge = resolve(corpus, "acme/diagram/flow@v1#e6")
    assert (edge.type, edge.data["from_label"], edge.data["to_label"]) == (
        "edge", "Booth", "Rack")
    assert resolve(corpus, "acme/diagram/flow@v1#n2")[1].type == "node"
    assert resolve(corpus, "acme/diagram/flow@v1#title")[1].type == "label"
    assert resolve(corpus, "acme/diagram/flow@v1")[1].type == "record"


# -- scope --------------------------------------------------------------------------------------

@pytest.mark.parametrize("client", [None, "beta", "nobody", "../acme", "acme/documents", ".", ""])
def test_a_client_record_resolves_only_in_its_own_context(corpus, client):
    with pytest.raises(Unresolved, match="there is no record"):
        resolve(corpus, f"{DESIGN}@v1.2#t1.r1", client=client)


@pytest.mark.parametrize("client", [None, "acme", "beta"])
def test_a_shared_record_resolves_in_every_context(corpus, client):
    assert resolve(corpus, "widgets/doc/handbook@v1#start", client=client)[1].type == "section"


def test_the_namespace_of_an_id_does_not_grant_scope(corpus):
    document(corpus / "clients" / "beta", "acme/doc/other", "v1",
             [(1, "", "Start", "start", ["x"])])
    with pytest.raises(Unresolved):
        resolve(corpus, "acme/doc/other@v1#start", client="acme")


def test_a_client_folder_that_is_a_link_to_another_client_is_not_read(corpus):
    (corpus / "clients" / "gamma").symlink_to(corpus / "clients" / "acme")
    with pytest.raises(Unresolved):
        resolve(corpus, f"{DESIGN}@v1.2#t1.r1", client="gamma")


def test_a_record_folder_that_leads_out_of_its_root_is_not_read(corpus):
    beta = corpus / "clients" / "beta" / "documents"
    beta.mkdir()
    (beta / "widget-design").symlink_to(corpus / "clients" / "acme" / "documents" / "widget-design")
    with pytest.raises(Unresolved):
        resolve(corpus, f"{DESIGN}@v1.2#t1.r1", client="beta")


def test_empty_settings_turn_records_off_and_do_not_read_the_working_directory(tmp_path, monkeypatch):
    design(tmp_path / "acme", "v1.2")
    monkeypatch.chdir(tmp_path)
    assert record_roots("", "", "acme") == []


def test_a_shared_records_setting_that_names_no_directory_is_refused(tmp_path):
    with pytest.raises(ValueError, match="RECORDS_DIR"):
        record_roots(tmp_path / "missing")


@pytest.mark.parametrize("given", [None, "", "missing", "a-file", "/dev/null"])
def test_a_clients_setting_that_names_no_directory_leaves_the_shared_records(corpus, given):
    (corpus / "a-file").write_text("")
    clients = corpus / given if given else given
    roots = record_roots(corpus / "records", clients, "acme")
    assert roots == record_roots(corpus / "records")
    assert roots


@pytest.mark.parametrize("given", ["empty", "records/widgets", "unpublished", "."])
def test_a_shared_records_setting_that_leads_to_no_record_is_refused(corpus, given):
    (corpus / "empty").mkdir()
    (corpus / "unpublished" / "widgets" / "documents").mkdir(parents=True)
    with pytest.raises(ValueError, match="RECORDS_DIR.*holds no record"):
        require_shared_records(corpus / given)


def test_two_records_with_one_id_are_refused(corpus):
    design(corpus / "records" / "widgets", "v1.2")
    with pytest.raises(Unresolved, match="more than one record"):
        resolve(corpus, f"{DESIGN}@v1.2#t1.r1")


def test_a_record_that_names_another_record_than_its_folder_is_reported(corpus):
    directory = corpus / "clients" / "acme" / "documents" / "widget-design" / "v1.2"
    directory.rename(directory.with_name("v7"))
    with pytest.raises(RecordError, match="v7"):
        resolve(corpus, f"{DESIGN}@v7#t1.r1")


def test_a_record_that_cannot_be_read_is_reported(corpus):
    directory = corpus / "clients" / "acme" / "documents" / "widget-design" / "v1.2"
    (directory / "record.yaml").write_text("id: [")
    with pytest.raises(RecordError, match="record.yaml"):
        resolve(corpus, f"{DESIGN}@v1.2#t1.r1")


# -- changes between versions -------------------------------------------------------------------

def newer(corpus, version="v1.10", **kwargs):
    design(corpus / "clients" / "acme", version, **kwargs)


def test_nothing_is_changed_while_the_cited_version_is_the_newest(corpus):
    assert changed(corpus, f"{DESIGN}@v1.2#t1.r1") is None


@pytest.mark.parametrize("anchor", [
    None, "list-of-widgets", "curing", "t1", "t1.r0", "t1.r1", "fig01",
])
def test_the_same_content_in_a_newer_version_is_not_a_change(corpus, anchor):
    newer(corpus)
    assert changed(corpus, f"{DESIGN}@v1.2" + (f"#{anchor}" if anchor else "")) is None


@pytest.mark.parametrize("anchor", ["list-of-widgets", "t1.r1", "t1.r0", "t1", "fig01"])
def test_moved_numbers_are_not_a_change(corpus, anchor):
    """A table and a section that stand before it renumber the tables and the headings."""
    newer(corpus, extra_table=True, number="5", rows=(SPROCKET, GEAR))
    assert changed(corpus, f"{DESIGN}@v1.2#{anchor}") is None


def test_a_row_that_moved_within_its_table_is_not_a_change(corpus):
    newer(corpus, rows=(["spring", "WID_SPRING", "StoreSpring"], SPROCKET, GEAR))
    assert changed(corpus, f"{DESIGN}@v1.2#t1.r1") is None


@pytest.mark.parametrize("anchor", [None, "list-of-widgets", "t1", "t1.r1"])
def test_a_changed_row_is_a_change(corpus, anchor):
    newer(corpus, rows=(["sprocket", "WID_SPROCKET_V2", "StoreSprocket"], GEAR))
    said = changed(corpus, f"{DESIGN}@v1.2" + (f"#{anchor}" if anchor else ""))
    assert "v1.10" in said and "changed or is gone" in said


def test_a_row_beside_the_changed_row_is_not_a_change(corpus):
    newer(corpus, rows=(["sprocket", "WID_SPROCKET_V2", "StoreSprocket"], GEAR))
    assert changed(corpus, f"{DESIGN}@v1.2#t1.r2") is None


def test_a_removed_row_is_a_change(corpus):
    newer(corpus, rows=(GEAR,))
    assert changed(corpus, f"{DESIGN}@v1.2#t1.r1")


def test_one_of_two_equal_rows_that_goes_is_a_change(corpus):
    design(corpus / "clients" / "acme", "v1.3", rows=(SPROCKET, SPROCKET))
    newer(corpus, rows=(SPROCKET,))
    assert changed(corpus, f"{DESIGN}@v1.3#t1.r1")


def test_a_change_in_a_subsection_changes_the_section_above_it(corpus):
    directory = design(corpus / "clients" / "acme", "v1.10")
    text = (directory / "text.md").read_text()
    (directory / "text.md").write_text(text.replace("five minutes", "ten minutes"))
    assert changed(corpus, f"{DESIGN}@v1.2#list-of-widgets")
    assert changed(corpus, f"{DESIGN}@v1.2#curing")
    assert changed(corpus, f"{DESIGN}@v1.2#t1.r1") is None
    assert changed(corpus, f"{DESIGN}@v1.2#purpose") is None


def test_a_pending_change_that_a_newer_version_settles_is_a_change(corpus):
    design(corpus / "clients" / "acme", "v1.3",
           rows=(["sprocket", "{++WID_SPROCKET++}", "StoreSprocket"], GEAR))
    newer(corpus)
    assert changed(corpus, f"{DESIGN}@v1.3#t1.r1")


def test_only_the_newest_version_is_compared(corpus):
    """A value that a middle version changed and the newest restores is as it was cited."""
    newer(corpus, "v1.3", rows=(GEAR,))
    newer(corpus, "v1.10")
    assert changed(corpus, f"{DESIGN}@v1.2#t1.r1") is None


def test_versions_without_numbers_are_ordered_by_extraction(corpus):
    root = corpus / "clients" / "acme"
    for version, value, when in (("sha-ffff0000", "old", "2026-01-01T00:00:00+00:00"),
                                 ("sha-0000ffff", "new", "2026-02-01T00:00:00+00:00")):
        mapping(root, "acme/mapping/paint-widget", version,
                [("Colours", "colours", [(8, {"Field": "Gloss", "Target value": value})])],
                extracted=when)
    assert changed(corpus, "acme/mapping/paint-widget@sha-ffff0000#colours.r8")
    assert changed(corpus, "acme/mapping/paint-widget@sha-0000ffff#colours.r8") is None


def test_versions_whose_order_is_not_known_are_compared_both_ways(corpus):
    root = corpus / "clients" / "acme"
    diagram(root, "acme/diagram/flow", "sha-aaaa0000", {"n1": "Booth", "n2": "Rack"},
            [("e1", "n1", "n2", "jobs")])
    diagram(root, "acme/diagram/flow", "sha-bbbb0000", {"n1": "Booth", "n2": "Rack"},
            [("e1", "n1", "n2", "returns")])
    for version in ("sha-aaaa0000", "sha-bbbb0000"):
        assert "order" in changed(corpus, f"acme/diagram/flow@{version}#e1")
        assert changed(corpus, f"acme/diagram/flow@{version}#n1") is None


def test_a_mapping_row_that_moved_down_is_not_a_change_and_an_edited_one_is(corpus):
    root = corpus / "clients" / "acme"
    for version, rows in (
            ("v1", [(8, {"Field": "Gloss", "Mapping": "a"}), (9, {"Field": "Matte", "Mapping": "b"})]),
            ("v2", [(9, {"Field": "Gloss", "Mapping": "a"}),
                    (10, {"Field": "Matte", "Mapping": "c"})])):
        mapping(root, "acme/mapping/paint-widget", version, [("Colours", "colours", rows)])
    assert changed(corpus, "acme/mapping/paint-widget@v1#colours.r8") is None
    assert changed(corpus, "acme/mapping/paint-widget@v1#colours.r9")
    assert changed(corpus, "acme/mapping/paint-widget@v1#colours")


def test_a_renumbered_diagram_edge_is_not_a_change_and_a_redirected_one_is(corpus):
    root = corpus / "clients" / "acme"
    nodes = {"n1": "Booth", "n2": "Rack", "n3": "Store"}
    diagram(root, "acme/diagram/flow", "v1", nodes,
            [("e1", "n1", "n2", "jobs"), ("e2", "n2", "n3", "tins")])
    diagram(root, "acme/diagram/flow", "v2", {"n7": "Booth", "n8": "Rack", "n9": "Store"},
            [("e4", "n7", "n8", "jobs"), ("e5", "n7", "n9", "tins")])
    assert changed(corpus, "acme/diagram/flow@v1#e1") is None
    assert changed(corpus, "acme/diagram/flow@v1#e2")
    assert changed(corpus, "acme/diagram/flow@v1#n3") is None


# -- frontmatter stripping & technical anchors --------------------------------------------------

def test_strip_frontmatter_removes_leading_yaml_only():
    raw = (
        "---\n"
        "type: document\n"
        "id: widget/doc/spec\n"
        "converter:\n"
        "  via: reader-service\n"
        "  url: http://reader.internal/v1/read/file\n"
        "  api_version: v1\n"
        "---\n\n"
        "## 1 Overview {#overview}\n\n"
        "Body text.\n\n"
        "---\n\n"
        "After thematic break.\n"
    )
    body = strip_frontmatter(raw)
    assert body.startswith("## 1 Overview {#overview}")
    assert "reader-service" not in body
    assert "/v1/read/file" not in body
    assert "After thematic break." in body
    assert strip_frontmatter("Plain body without frontmatter.\n") == (
        "Plain body without frontmatter.\n"
    )


def test_extract_record_anchors_strips_frontmatter_markdown_anchors_and_figure_ocr():
    raw_text_md = (
        "---\n"
        "type: document\n"
        "converter:\n"
        "  endpoint: /v1/read/file\n"
        "  api_version: v2\n"
        "  engine_name: SyntheticOcrEngine\n"
        "---\n\n"
        "## 1 Configuration {#config-section-alpha}\n\n"
        "Call `/api/v1/params/save` and set `service.param.depth` and `allowDuplicateScan`.\n"
        "Failures return `ERR::1010` when `PKG _ PKG _ ExportJob` is active.\n"
        "This is _italic_ prose and should stay untouched.\n"
        "Old value {--REMOVED_LEGACY_QUEUE--} replaced by {++ACTIVE_WORK_QUEUE++}.\n\n"
        "Table t1 {#t1}\n\n"
        "| row | Key | Value |\n"
        "|---|---|---|\n"
        "| t1.r1 | carrier.cancelEndPoint | StoreSprocketBatch |\n\n"
        "[[figure fig01]]\n"
        "Diagram: widget/diagram/flow@v1\n"
        "Caption: Architecture overview\n"
        "Text in the picture: OCR_ONLY_NOISE_TOKEN; /ocr/only/path; FakeOcrClassName\n"
    )
    rows = [{"fields": {"Key": "carrier.cancelEndPoint", "Value": "StoreSprocketBatch"}}]
    anchors = extract_record_anchors(raw_text_md, rows, max_anchors=12)
    assert "/api/v1/params/save" in anchors
    assert "service.param.depth" in anchors
    assert "ERR::1010" in anchors
    assert "PKG_PKG_ExportJob" in anchors
    assert "ACTIVE_WORK_QUEUE" in anchors
    assert "carrier.cancelEndPoint" in anchors
    assert "StoreSprocketBatch" in anchors
    assert "allowDuplicateScan" in anchors
    # Frontmatter metadata must never leak.
    for leaked in ("/v1/read/file", "api_version", "SyntheticOcrEngine"):
        assert leaked not in anchors
    # Markdown anchors, row IDs, deleted text, and uncorroborated figure OCR must never leak.
    for forbidden in (
        "config-section-alpha", "t1.r1", "REMOVED_LEGACY_QUEUE",
        "OCR_ONLY_NOISE_TOKEN", "/ocr/only/path", "FakeOcrClassName",
    ):
        assert forbidden not in anchors
    # Respects max_anchors cap.
    assert len(extract_record_anchors(raw_text_md, rows, max_anchors=4)) == 4


def test_version_body_text_excludes_yaml_frontmatter(corpus):
    version, _ = resolve(corpus, f"{DESIGN}@v1.2")
    assert version.body_text.startswith("## 1 Purpose {#purpose}")
    assert "sha256" not in version.body_text


def test_normalize_spaced_identifiers_repairs_lowercase_underscores_preserving_markdown():
    assert _normalize_spaced_identifiers("crash _ report.json") == "crash_report.json"
    assert _normalize_spaced_identifiers("app _ restrictions") == "app_restrictions"
    assert _normalize_spaced_identifiers("must _ not") == "must_not"
    assert _normalize_spaced_identifiers("app _restrictions") == "app_restrictions"
    assert _normalize_spaced_identifiers("app_ restrictions") == "app_restrictions"
    assert _normalize_spaced_identifiers("foo _ bar _ baz") == "foo_bar_baz"
    assert _normalize_spaced_identifiers("item1 _ item2") == "item1_item2"
    assert (
        _normalize_spaced_identifiers("Set `crash _report` and `app_ restrictions`.")
        == "Set `crash_report` and `app_restrictions`."
    )
    # Markdown emphasis, bold, bullets, and line boundaries stay untouched.
    assert (
        _normalize_spaced_identifiers("This is _italic_ prose and _two words_ stay untouched.")
        == "This is _italic_ prose and _two words_ stay untouched."
    )
    assert (
        _normalize_spaced_identifiers("Use __bold__ text beside app _ restrictions.")
        == "Use __bold__ text beside app_restrictions."
    )
    assert (
        _normalize_spaced_identifiers("- foo _ bar\n- _bullet_ item\nline\n_line2")
        == "- foo_bar\n- _bullet_ item\nline\n_line2"
    )
    assert _normalize_spaced_identifiers("see FOO_\nBAR and BAZ\n_QUX") == "see FOO_BAR and BAZ_QUX"
    assert _normalize_spaced_identifiers("calls ast ::\nrun") == "calls ast::run"


def test_normalize_spaced_identifiers_repairs_ids_across_emphasis_lookalike_spans():
    assert (
        _normalize_spaced_identifiers("Use the CUST _ID field or the ORDER_ NO column")
        == "Use the CUST_ID field or the ORDER_NO column"
    )
    assert (
        _normalize_spaced_identifiers("| user _id | account_ status |")
        == "| user_id | account_status |"
    )
