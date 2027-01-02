"""Hive App serves the corpus to assistants and on its pages, each person their own projects only.

The corpus is the synthetic one hive serve is tested with: two projects, `alpha` and `beta`,
whose client folders are named for them.
"""

import base64
import json
import shutil
from pathlib import Path
from urllib.parse import quote

import anyio
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from hive.app import browse
from hive.app.db import Identity, Store
from hive.app.web import build_http_app
from hive.core.corpus import BULK_TABLE_ROWS
from hive.serve.config import Settings as ServeSettings
from hive.serve.mcp_app import build_mcp as build_serve_mcp
from hive.serve.retrieval import Corpus
from tests.app.test_notes import PROXY_SECRET, mcp_request
from tests.app.test_shell import Provider
from tests.serve.test_exact_id_and_scoped_records import _write_table_record

FIXTURES = Path(__file__).parents[1] / "serve" / "fixtures"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9"
                       "awAAAABJRU5ErkJggg==")
BETA_CARD = "clients/beta/memory/routing-override"
BETA_ASSET = "clients/beta/wiring.png"
BETA_RECORD = "beta/doc/gadget-design@v1"
# Words that only beta's note and record hold.
BETA_WORDS = ("Beta", "BETA_", "beta/", "clients/beta", "outbound buffer")


def note(path: Path, fields: str, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{fields}---\n\n{body}\n", encoding="utf-8")


@pytest.fixture(scope="module")
def corpus(tmp_path_factory):
    root = tmp_path_factory.mktemp("hive")
    shutil.copytree(FIXTURES / "corpus" / "concepts", root / "concepts")
    shutil.copytree(FIXTURES / "corpus" / "clients", root / "clients")
    shutil.copytree(FIXTURES / "records" / "shared", root / "records")
    shutil.copytree(FIXTURES / "records" / "clients", root / "clients", dirs_exist_ok=True)
    note(root / "clients/alpha/memory/not-yet-reviewed.md",
         "type: memory\ntitle: Unreviewed calibration note\nclient: alpha\nproduct: widget\n"
         "status: draft\n", "Nobody has reviewed this calibration note.")
    note(root / "concepts/widget/db/tables/calibration-log.md",
         "type: dbobject\ntitle: calibration_log\ndescription: One row for each calibration run.\n"
         "kind: table\nproduct: widget\n", "| column | type |\n|---|---|\n| run_id | integer |")
    (root / "concepts/widget/db/manifest.jsonl").write_text(json.dumps({
        "id": "widget/db/tables/calibration-log", "kind": "table", "module": "calibration",
        "product": "widget", "title": "calibration_log", "description": "One row for each calibration run.",
        "tags": []}) + "\n")
    beta_note = root / "clients/beta/memory/routing-override.md"
    beta_note.write_text(beta_note.read_text().replace("---\n", f"---\nassets:\n- {BETA_ASSET}\n", 1))
    (root / "assets/clients/beta").mkdir(parents=True)
    (root / "assets" / BETA_ASSET).write_bytes(PNG)
    _write_table_record(
        root / "records/widget", "widget", "paint-rates", "v1",
        sheets=[{"id": "rates", "cite": "widget/table/paint-rates@v1#rates", "name": "Rates",
                 "state": "visible", "rows": 1,
                 "headers": [{"row": 1, "columns": {"A": "Code", "B": "Rate"}}]}],
        rows=[{"id": "widget/table/paint-rates@v1#rates.r2", "sheet": "Rates", "row": 2,
               "kind": "field", "fields": {"Code": "PAINT_RATE_01", "Rate": None}}])
    _write_table_record(
        root / "records/widget", "widget", "stock-extract", "v1",
        sheets=[{"id": "stock", "cite": "widget/table/stock-extract@v1#stock", "name": "Stock Ledger",
                 "state": "visible", "rows": BULK_TABLE_ROWS + 1,
                 "headers": [{"row": 1, "columns": {"A": "SKU_CATALOG_CODE"}}]}],
        rows=[])
    return root


@pytest.fixture(scope="module")
def projects(database):
    store = Store(database[1])
    for slug, group in (("alpha", "team-alpha"), ("beta", "team-beta")):
        store.add_project(Identity("fictional-admin", ("sample-admins",)), slug=slug, name=slug.title(),
                          hive_name="Paper Insects", sign_in_group=group)


def served(settings, corpus, **extra):
    return settings.model_copy(update={
        "connector_proxy_secret": SecretStr(PROXY_SECRET),
        "concepts_dir": str(corpus / "concepts"), "clients_dir": str(corpus / "clients"),
        "records_dir": str(corpus / "records"), "assets_dir": str(corpus / "assets"),
    } | extra)


@pytest.fixture
def app(settings, corpus, projects, monkeypatch):
    provider = Provider(settings, monkeypatch)
    with TestClient(build_http_app(served(settings, corpus)), base_url=settings.public_origin,
                    follow_redirects=False) as client:
        yield client, provider


def call(client, name, arguments, group="team-alpha"):
    reply = mcp_request(client, "tools/call", {"name": name, "arguments": arguments}, groups=(group,))
    assert reply.status_code == 200, reply.text
    return reply.json()["result"]


def answer(client, name, arguments, group="team-alpha") -> str:
    result = call(client, name, arguments, group)
    assert not result["isError"], result
    return json.dumps(result, ensure_ascii=False)


def serve_tools(corpus, tmp_path):
    """What `hive serve` registers over the same folders, without its ledger tools."""
    mcp = build_serve_mcp(ServeSettings(
        _env_file=None, tool_profile="retrieval", concepts_dir=str(corpus / "concepts"),
        clients_dir=str(corpus / "clients"), records_dir=str(corpus / "records"),
        assets_dir=str(corpus / "assets")), None)
    return mcp, {tool.name: tool for tool in anyio.run(mcp.list_tools)}


def test_app_connector_serves_every_hive_serve_retrieval_tool(app, corpus, tmp_path):
    """One connector for search and review: each tool takes what it takes on hive serve."""
    client, _ = app
    _, expected = serve_tools(corpus, tmp_path)
    listed = {tool["name"]: tool for tool in mcp_request(client, "tools/list").json()["result"]["tools"]}
    assert expected.keys() <= listed.keys()
    for name, tool in expected.items():
        assert listed[name]["inputSchema"] == tool.input_schema, name
        assert listed[name]["annotations"]["readOnlyHint"], name
    assert {"submit_card", "decide"} <= listed.keys()


@pytest.mark.parametrize(("name", "arguments", "words"), [
    ("list_concepts", {"client": "alpha"}, "clients/alpha/memory/calibration-override"),
    ("find_concepts", {"query": "calibration tolerance", "client": "alpha"}, "0.1 units"),
    ("get_card", {"card_id": "widget/calibration-routine"}, "default tolerance is 0.5"),
    ("resolve", {"ids": ["widget/calibration-routine"]}, "widget/corrections/calibration-tolerance-restated"),
    ("find_db_objects", {"query": "calibration log"}, "widget/db/tables/calibration-log"),
    ("find_records", {"query": "WID_GEAR_QUEUE", "client": "alpha"}, "alpha/doc/widget-design@v1.10#t1.r2"),
    ("get_record", {"record_id": "alpha/doc/widget-design@v1.10#t1.r2", "client": "alpha"}, "StoreGearBatch"),
])
def test_member_reads_shared_and_own_project(app, name, arguments, words):
    client, _ = app
    assert words in answer(client, name, arguments)


@pytest.mark.parametrize(("name", "arguments", "words"), [
    ("find_concepts", {"query": "gadget outbound buffer routing", "client": "beta"}, "outbound buffer"),
    ("find_records", {"query": "BETA_SPROCKET_QUEUE", "client": "beta"}, "StoreBetaSprocket"),
])
def test_other_project_member_finds_what_is_hidden_from_alpha(app, name, arguments, words):
    """The searches below that must stay silent for alpha do find something for beta."""
    client, _ = app
    assert words in answer(client, name, arguments, "team-beta")


def test_member_gets_their_picture(app):
    client, _ = app
    result = call(client, "get_asset", {"asset_id": BETA_ASSET, "client": "beta"}, "team-beta")
    assert not result["isError"], result
    assert result["content"][1]["data"] == base64.b64encode(PNG).decode()


@pytest.mark.parametrize(("name", "arguments"), [
    ("list_concepts", {"client": "beta"}),
    ("find_concepts", {"query": "routing", "client": "beta"}),
    ("resolve", {"ids": [BETA_CARD], "client": "beta"}),
    ("find_records", {"query": "gadget", "client": "beta"}),
    ("get_record", {"record_id": BETA_RECORD, "client": "beta"}),
    ("get_asset", {"asset_id": BETA_ASSET, "client": "beta"}),
])
def test_naming_another_project_is_refused(app, name, arguments):
    """A `client` argument chooses among the caller's projects. It cannot add one."""
    client, _ = app
    refused = call(client, name, arguments)
    assert refused["isError"]
    assert "Project not available to this account." in refused["content"][0]["text"]
    unknown = call(client, name, arguments | {"client": "no-such-project"})
    assert unknown["content"] == refused["content"]


@pytest.mark.parametrize(("name", "arguments"), [
    ("list_concepts", {}),
    ("find_concepts", {"query": "gadget outbound buffer routing"}),
    ("find_concepts", {"query": "gadget outbound buffer routing", "client": "alpha"}),
    ("get_card", {"card_id": "gadget/routing-rules"}),
    ("resolve", {"ids": ["gadget/routing-rules"]}),
    ("resolve", {"ids": ["gadget/routing-rules", BETA_CARD], "client": "alpha"}),
    ("find_records", {"query": "BETA_SPROCKET_QUEUE"}),
    ("find_records", {"query": "BETA_SPROCKET_QUEUE", "client": "alpha"}),
    ("find_records", {"query": "sprocket queue", "card_id": BETA_CARD, "client": "alpha"}),
    ("get_record", {"record_id": BETA_RECORD}),
    ("get_record", {"record_id": BETA_RECORD, "client": "alpha"}),
    ("get_asset", {"asset_id": BETA_ASSET, "client": "alpha"}),
])
def test_no_answer_carries_another_projects_text(app, name, arguments):
    client, _ = app
    result = call(client, name, arguments)
    text = json.dumps(result["content"], ensure_ascii=False)
    # A refusal may repeat the id that was asked for, and nothing else of beta's.
    for value in (arguments.get("card_id"), arguments.get("record_id"), arguments.get("asset_id"),
                  *arguments.get("ids", [])):
        if value:
            text = text.replace(value, "").replace(value.split("@")[0], "")
    assert not [word for word in BETA_WORDS if word in text], text
    assert "iVBOR" not in text


def test_another_projects_card_answers_like_a_missing_one(app):
    client, _ = app
    refused = answer(client, "get_card", {"card_id": BETA_CARD})
    missing = answer(client, "get_card", {"card_id": "clients/beta/memory/no-such-note"})
    assert refused == missing.replace("no-such-note", "routing-override")


def test_person_without_a_project_reads_shared_cards_only(app):
    client, _ = app
    assert "default tolerance is 0.5" in answer(client, "get_card", {"card_id": "widget/calibration-routine"},
                                                "sample-others")
    assert "0.1 units" not in answer(client, "get_card",
                                     {"card_id": "clients/alpha/memory/calibration-override"}, "sample-others")
    assert call(client, "find_concepts", {"query": "calibration", "client": "alpha"}, "sample-others")["isError"]


def signed_in(app, *groups):
    client, provider = app
    provider.sign_in(client, list(groups))
    return client


def shown(client, path):
    reply = client.get(path)
    assert reply.status_code == 200, f"{path}: {reply.status_code}"
    return reply.text


def test_a_card_that_cannot_be_read_costs_no_other_card_its_page(app, corpus):
    """One broken header made Knowledge, Ask and each card's page fail."""
    browser = signed_in(app, "team-alpha")
    broken = corpus / "concepts/widget/torn.md"
    note(broken, "title: Torn card: no quotes\n", "Invented calibration text.")
    try:
        for path in ("/knowledge", "/ask?q=calibration", "/knowledge/card?id=widget/calibration-routine"):
            assert "Widget Calibration Routine" in shown(browser, path), path
        assert browser.get("/knowledge/card?id=widget/torn").status_code == 404
    finally:
        broken.unlink()


def test_pages_list_and_show_the_persons_own_knowledge(app):
    browser = signed_in(app, "team-alpha")
    listing = shown(browser, "/knowledge")
    assert "Alpha calibrates to 0.1 units" in listing and "Widget Calibration Routine" in listing
    assert "Unreviewed calibration note" not in listing
    assert "calibration_log" in shown(browser, "/knowledge?show=database")
    assert "widget-design" in shown(browser, "/knowledge?show=records")
    card = shown(browser, "/projects/alpha/knowledge/card?id=clients/alpha/memory/calibration-override")
    # Who filed a note is shown only where the contributor setting allows, never from the file.
    assert "tighter than the bench standard" in card and "fixture@example.invalid" not in card
    record = shown(browser, "/projects/alpha/knowledge/record?id=" + quote("alpha/doc/widget-design@v1.10#t1.r2"))
    assert "StoreGearBatch" in record
    found = shown(browser, "/ask?q=calibration+tolerance")
    assert "Alpha calibrates to 0.1 units" in found and "Widget Calibration Routine" in found
    assert "WID_GEAR_QUEUE" in shown(browser, "/projects/alpha/ask?q=WID_GEAR_QUEUE")


def test_record_pages_show_rows_and_large_tables_in_plain_words(app):
    """Bug: record pages drew an empty box, printed None and named the record's own files."""
    browser = signed_in(app, "team-alpha")
    record = "/knowledge/record?id=" + quote("widget/table/paint-rates@v1")
    row = shown(browser, record + quote("#rates.r2"))
    assert "PAINT_RATE_01" in row and row.count("<table") == 1 and "None" not in row
    assert "None" not in shown(browser, record + quote("#rates"))
    assert "None" not in shown(browser, "/ask?q=PAINT_RATE_01")
    large = "/knowledge/record?id=" + quote("widget/table/stock-extract@v1")
    for page in (shown(browser, large), shown(browser, large + quote("#stock"))):
        assert "too large to show row by row" in page and "SKU_CATALOG_CODE" in page
        assert "record.yaml" not in page and "rows.jsonl" not in page
    assert "10,001 rows" in shown(browser, large)
    assert "1 row<" in browser.get("/knowledge/record?id=" + quote("widget/table/paint-rates@v1")).text
    found = shown(browser, "/ask?q=SKU_CATALOG_CODE")
    assert "10,001 rows in Stock Ledger" in found and "summary_only" not in found


def test_database_object_and_picture_pages(app):
    browser = signed_in(app, "team-beta")
    assert "run_id" in shown(browser, "/knowledge/card?id=widget/db/tables/calibration-log")
    card = shown(browser, f"/projects/beta/knowledge/card?id={BETA_CARD}")
    assert f"/projects/beta/knowledge/asset?id={quote(BETA_ASSET)}" in card
    picture = browser.get(f"/projects/beta/knowledge/asset?id={BETA_ASSET}")
    assert picture.status_code == 200 and picture.content == PNG
    assert picture.headers["content-type"] == "image/png"


def test_pages_refuse_another_projects_cards_records_and_pictures(app):
    browser = signed_in(app, "team-alpha")
    for path in ("/projects/beta/knowledge", "/projects/beta/ask?q=routing",
                 f"/knowledge/card?id={BETA_CARD}", f"/projects/alpha/knowledge/card?id={BETA_CARD}",
                 f"/projects/beta/knowledge/card?id={BETA_CARD}",
                 f"/knowledge/record?id={quote(BETA_RECORD)}",
                 f"/projects/alpha/knowledge/record?id={quote(BETA_RECORD)}",
                 f"/projects/alpha/knowledge/record?id={quote(BETA_RECORD)}&client=beta",
                 f"/knowledge/asset?id={BETA_ASSET}", f"/projects/alpha/knowledge/asset?id={BETA_ASSET}",
                 "/knowledge/card?id=clients/alpha/memory/not-yet-reviewed",
                 "/projects/alpha/knowledge/card?id=clients/alpha/memory/not-yet-reviewed"):
        assert browser.get(path).status_code == 404, path
    for path in ("/knowledge", "/knowledge?show=records", "/ask?q=gadget+outbound+buffer",
                 "/ask?q=BETA_SPROCKET_QUEUE&client=beta", "/projects/alpha/ask?q=BETA_SPROCKET_QUEUE",
                 "/knowledge/card?id=gadget/routing-rules"):
        text = shown(browser, path)
        assert BETA_CARD not in text and "gadget-design" not in text and "Beta holds" not in text, path


def test_pages_ask_a_visitor_to_sign_in(app):
    client, _ = app
    for path in ("/knowledge", "/ask?q=calibration", "/knowledge/card?id=widget/calibration-routine",
                 "/knowledge/record?id=widget/doc/handbook@v1", f"/knowledge/asset?id={BETA_ASSET}"):
        reply = client.get(path)
        assert reply.status_code == 303 and reply.headers["location"] == "/login", path


def test_app_without_a_corpus_only_reviews(settings, projects, monkeypatch):
    provider = Provider(settings, monkeypatch)
    settings = settings.model_copy(update={"connector_proxy_secret": SecretStr(PROXY_SECRET)})
    with TestClient(build_http_app(settings), base_url=settings.public_origin,
                    follow_redirects=False) as client:
        names = {tool["name"] for tool in mcp_request(client, "tools/list").json()["result"]["tools"]}
        assert "submit_card" in names and not names & {"find_concepts", "get_card", "find_records"}
        provider.sign_in(client, ["team-alpha"])
        assert "Cards are not set up" in shown(client, "/knowledge")
        assert "Search is not set up" in shown(client, "/ask?q=calibration")
        assert client.get("/knowledge/card?id=widget/calibration-routine").status_code == 404


@pytest.mark.parametrize(("change", "named"), [
    ({"concepts_dir": ""}, "HIVE_APP_CLIENTS_DIR is set but HIVE_APP_CONCEPTS_DIR is not"),
    ({"concepts_dir": "{root}/missing"}, "HIVE_APP_CONCEPTS_DIR"),
    ({"clients_dir": "{root}/missing"}, "HIVE_APP_CLIENTS_DIR"),
    ({"clients_dir": "{root}/concepts/widget"}, "HIVE_APP_CLIENTS_DIR overlaps HIVE_APP_CONCEPTS_DIR"),
    ({"records_dir": "{root}/clients"}, "HIVE_APP_CLIENTS_DIR overlaps HIVE_APP_RECORDS_DIR"),
    # Bug: a folder written with ~ was compared unexpanded, so the overlap passed.
    ({"clients_dir": "~/concepts/widget"}, "HIVE_APP_CLIENTS_DIR overlaps HIVE_APP_CONCEPTS_DIR"),
    ({"skills_dir": "{root}/missing"}, "HIVE_APP_SKILLS_DIR"),
])
def test_app_refuses_to_start_on_a_wrong_folder(settings, corpus, change, named, monkeypatch):
    monkeypatch.setenv("HOME", str(corpus))
    change = {key: value.format(root=corpus) for key, value in change.items()}
    with pytest.raises(SystemExit) as refused:
        build_http_app(served(settings, corpus, **change))
    assert named in str(refused.value)


def test_corpus_skills_are_served_beside_the_apps(settings, corpus, projects, tmp_path):
    skill = tmp_path / "read-a-diagram" / "SKILL.md"
    note(skill, "name: read-a-diagram\ndescription: How to read this Hive's diagrams.\n", "Follow the arrows.")
    settings = served(settings, corpus, skills_dir=str(tmp_path))
    with TestClient(build_http_app(settings), base_url=settings.public_origin) as client:
        read = mcp_request(client, "resources/read", {"uri": "skill://read-a-diagram/SKILL.md"})
        assert read.json()["result"]["contents"][0]["text"] == skill.read_text()
        assert "skill://contribute/SKILL.md" in mcp_request(client, "resources/list").text
    note(tmp_path / "review" / "SKILL.md", "name: review\ndescription: A second review skill.\n", "Text.")
    with pytest.raises(SystemExit, match="HIVE_APP_SKILLS_DIR"):
        build_http_app(settings)


def test_the_pages_leave_out_a_retired_shared_card_and_its_own_page_says_why(tmp_path):
    """The pages must not list a card that search no longer returns (the rule of hive serve)."""
    concepts = tmp_path / "concepts"
    note(concepts / "widget/calibrate.md", "title: Calibrate\nstatus: approved\n", "Turn the dial.")
    note(concepts / "widget/shim.md", "title: Use a shim\nstatus: retired\n", "Add a shim.")
    shared = Corpus(concepts_dir=concepts, clients_dir="", records_dir="", assets_dir=None,
                    prebuilt=None, max_cards=8, max_chars=40_000)

    assert [card["id"] for card in browse.cards(shared, [])] == ["widget/calibrate"]
    assert browse.card(shared, "widget/shim", None)["notice"] == (
        "This card is replaced or retired. Search no longer returns it.")
    assert browse.card(shared, "widget/calibrate", None)["notice"] is None
