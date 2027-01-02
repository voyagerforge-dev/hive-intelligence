"""Intent: a signed-in member picks a recipe in Hive App, fills its values, chooses an environment
and copies the exact request text. The page gives the same text as the connector tools, refuses
stored secrets, guards production and shows a project's recipes to its members only."""
import json
import shutil
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from hive.app.db import Identity, Store
from hive.app.web import build_http_app
from tests.app.test_notes import PROXY_SECRET, mcp_request
from tests.app.test_shell import Provider

CONCEPTS = Path(__file__).parents[1] / "serve" / "fixtures" / "corpus" / "concepts"
SAMPLE = Path(__file__).parents[2] / "examples" / "requests"
SHIPMENT = "/projects/alpha/requests/inbound-shipment?variant=standard"
CARTONS = "/projects/alpha/requests/cartons?variant=loose"


class Page(HTMLParser):
    """The text a person can copy, and the fields the page's form would submit."""

    def __init__(self, html):
        super().__init__()
        self.html, self.fields, self.texts, self.links, self.action = html, [], {}, [], ""
        self.buttons: dict[str, bool] = {}
        self._text = self._select = self._textarea = None
        self.feed(html)

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "a":
            self.links.append(attrs.get("href", ""))
        if tag == "form" and attrs.get("id") == "request-form":
            self.action = attrs["action"]
        if tag == "input" and "disabled" not in attrs:
            if attrs.get("type") != "checkbox" or "checked" in attrs:
                self.fields.append([attrs.get("name"), attrs.get("value", "")])
        elif tag == "button" and attrs.get("name") == "action":
            self.buttons[attrs["value"]] = "disabled" not in attrs
        elif tag == "select":
            self._select = [attrs["name"], None]
            self.fields.append(self._select)
        elif tag == "option" and (self._select[1] is None or "selected" in attrs):
            self._select[1] = attrs["value"]
        elif tag == "textarea":
            self._textarea = [attrs["name"], ""]
            self.fields.append(self._textarea)
        if tag in ("pre", "code", "span") and attrs.get("id"):
            self._text = attrs["id"]
            self.texts[self._text] = ""

    def handle_endtag(self, tag):
        if tag in ("pre", "code", "span"):
            self._text = None
        if tag == "textarea":
            self._textarea[1] = self._textarea[1].removeprefix("\n")
            self._textarea = None

    def handle_data(self, data):
        if self._text:
            self.texts[self._text] += data
        if self._textarea:
            self._textarea[1] += data

    def value(self, name):
        return next(value for key, value in self.fields if key == name)

    def bodies(self):
        return [text for key, text in sorted(self.texts.items()) if key.startswith("body-")]


def submit(browser, page, button="build", ticks=(), unticks=(), **typed):
    """Submit the page's own form as a browser does, with what a person changed on it."""
    names = {name.replace("__", "."): value for name, value in typed.items()}
    assert set(names) <= {name for name, _ in page.fields}, "the page has no such field"
    data: dict[str, list[str]] = {}
    for name, value in page.fields:
        if name and name not in unticks:
            data.setdefault(name, []).append(value)
    for name, value in names.items():
        data[name] = [str(value)]
    for name in ticks:
        data.setdefault(name, []).append("on")
    for name in unticks:
        data[name] = ["off"]
    data["action"] = [button]
    path = urlsplit(page.action)
    return browser.post(f"{path.path}?{path.query}", data=data)


def read(browser, path) -> Page:
    reply = browser.get(path)
    assert reply.status_code == 200, f"{path}: {reply.status_code}"
    return Page(reply.text)


def built(browser, page, **options) -> Page:
    reply = submit(browser, page, **options)
    assert reply.status_code == 200, reply.text
    return Page(reply.text)


def tool(browser, arguments) -> dict:
    reply = mcp_request(browser, "tools/call", {"name": "build_request", "arguments": arguments},
                        groups=("team-alpha",))
    result = reply.json()["result"]
    assert not result["isError"], result
    return result["structuredContent"]


def same_text(page: Page, result: dict) -> None:
    for request in result["requests"]:
        number = request["step"]
        assert page.texts[f"url-{number}"] == request["url"]
        assert page.texts[f"headers-{number}"] == "\n".join(
            f"{key}: {value}" for key, value in request["headers"].items())
        assert page.texts.get(f"body-{number}") == request["body"]
        assert page.texts[f"name-{number}"] == request["request"]["name"]
    assert f"url-{len(result['requests']) + 1}" not in page.texts


@pytest.fixture
def corpus(tmp_path):
    shutil.copytree(CONCEPTS, tmp_path / "concepts")
    for project, title in (("alpha", "Inbound shipment"), ("beta", "Beta only shipment")):
        folder = shutil.copytree(SAMPLE, tmp_path / "clients" / project / "requests")
        recipe = folder / "recipes" / "inbound-shipment.yaml"
        recipe.write_text(recipe.read_text().replace("title: Inbound shipment", f"title: {title}", 1))
    return tmp_path


@pytest.fixture(scope="module")
def projects(database):
    store = Store(database[1])
    for slug in ("alpha", "beta", "gamma"):
        store.add_project(Identity("fictional-admin", ("sample-admins",)), slug=slug, name=slug.title(),
                          hive_name="Paper Insects", sign_in_group=f"team-{slug}")


@pytest.fixture
def served(settings, corpus, projects):
    return settings.model_copy(update={
        "connector_proxy_secret": SecretStr(PROXY_SECRET),
        "concepts_dir": str(corpus / "concepts"), "clients_dir": str(corpus / "clients")})


@pytest.fixture
def browser(served, monkeypatch):
    provider = Provider(served, monkeypatch)
    with TestClient(build_http_app(served), base_url=served.public_origin,
                    follow_redirects=False) as client:
        provider.sign_in(client, ["team-alpha"])
        yield client


def test_the_page_gives_the_text_the_connector_tool_gives(browser):
    page = built(browser, read(browser, SHIPMENT), environment="sandbox-UAT")
    page = built(browser, page, field__item_id="A-1", field__quantity="2",
                 field__expected_at="2030-01-02T03:04:00Z", setting__customer_id="CUST-9",
                 counter__SHP="900", ticks=["step.arrive", "step.list"])

    same_text(page, tool(browser, {
        "client": "alpha", "recipe": "inbound-shipment", "variant": "standard",
        "environment": "sandbox-UAT", "counters": {"SHP": 900}, "steps": {"arrive": True, "list": True},
        "values": {"item_id": "A-1", "quantity": 2, "expected_at": "2030-01-02T03:04:00Z"},
        "settings": {"customer_id": "CUST-9"}}))
    assert json.loads(page.texts["body-1"])["ShipmentId"] == "SHP000900"


def test_the_filled_in_view_matches_the_tool(browser):
    page = built(browser, read(browser, SHIPMENT), view="values", counter__SHP="7",
                 field__expected_at="2030-01-02T03:04:00Z")

    assert page.texts["url-1"] == "https://sandbox.example.invalid/receiving/api/shipments"
    same_text(page, tool(browser, {
        "client": "alpha", "recipe": "inbound-shipment", "variant": "standard", "view": "values",
        "counters": {"SHP": 7}, "values": {"expected_at": "2030-01-02T03:04:00Z"}}))


def test_the_default_shown_for_a_variable_follows_the_typed_host(browser):
    reply = submit(browser, read(browser, SHIPMENT), variable__envurl="https://qa.example.invalid")

    assert 'placeholder="https://qa.example.invalid/receiving"' in reply.text


def test_rows_are_added_filled_and_removed(browser):
    page = built(browser, read(browser, CARTONS), counter__CTN="7")
    page = built(browser, page, button="add:cartons")
    assert [json.loads(body)["CartonId"] for body in page.bodies()] == ["CTN00007", "CTN00008"]

    page = built(browser, page, row__cartons__1__quantity="3")
    page = built(browser, page, button="remove:cartons:0")

    same_text(page, tool(browser, {"client": "alpha", "recipe": "cartons", "variant": "loose",
                                   "counters": {"CTN": 7}, "values": {"cartons": [{"quantity": 3}]}}))
    assert json.loads(page.texts["body-1"]) == {"CartonId": "CTN00007", "ItemId": "SAMPLE-WIDGET",
                                                "Quantity": 3}


def test_a_default_is_taken_again_on_each_build_and_a_given_value_is_kept_until_reset(browser):
    page = built(browser, read(browser, SHIPMENT), counter__SHP="1")
    page = built(browser, page, field__quantity="4")
    # The id was never typed, so it follows the counter. The typed quantity stays.
    page = built(browser, page, counter__SHP="55")
    body = json.loads(page.texts["body-1"])
    assert (body["ShipmentId"], body["Lines"][0]["Quantity"]) == ("SHP000055", 4)

    page = built(browser, page, button="reset:quantity")
    assert json.loads(page.texts["body-1"])["Lines"][0]["Quantity"] == 10


def test_new_ids_are_taken_after_the_requests_are_sent(browser):
    page = built(browser, read(browser, SHIPMENT), counter__SHP="120")
    page = built(browser, page, button="advance")

    assert page.value("counter.SHP") == "121"
    assert json.loads(page.texts["body-1"])["ShipmentId"] == "SHP000121"


def test_a_test_value_of_one_environment_does_not_follow_to_another(browser):
    page = built(browser, read(browser, SHIPMENT), counter__SHP="1")
    assert page.value("field.item_id") == "SAMPLE-WIDGET"

    page = built(browser, page, environment="sandbox-UAT")

    # UAT has no sample item and no counter was given for it: nothing can be copied.
    assert page.value("field.item_id") == "" and page.value("counter.SHP") == ""
    assert page.bodies() == []
    assert "Give a value for: Item (item_id)." in page.html
    assert page.buttons["collection"] is False


def test_production_is_marked_and_takes_none_of_the_values_typed_elsewhere(browser):
    page = built(browser, read(browser, SHIPMENT), counter__SHP="1", field__item_id="TEST-ITEM",
                 field__quantity="99")

    page = built(browser, page, environment="live-MAIN")

    assert "Your values were cleared, because you switched to or from a production environment." in page.html
    assert "This is a production environment." in page.html
    assert "This request changes production data." in page.html
    assert "TEST-ITEM" not in page.html and page.value("field.quantity") == "10"
    assert page.bodies() == []


def test_a_typed_secret_is_refused_and_not_written_back(browser):
    secret = "Bearer abcdefgh12345678abcdefgh"
    reply = submit(browser, read(browser, SHIPMENT), field__note=secret, counter__SHP="1")

    assert reply.status_code == 422
    assert "values: note stores a bearer token." in reply.text
    assert "abcdefgh12345678" not in reply.text
    assert Page(reply.text).bodies() == []


@pytest.mark.parametrize("button", ["collection", "process", "environment"])
def test_a_typed_secret_gets_no_file(browser, button):
    page = read(browser, SHIPMENT)
    reply = submit(browser, page, button=button, field__note="Bearer abcdefgh12345678abcdefgh",
                   counter__SHP="1")

    assert reply.status_code == 422 and "content-disposition" not in reply.headers
    assert "values: note stores a bearer token." in reply.text
    assert "abcdefgh12345678" not in reply.text


def test_clearing_a_table_cell_keeps_it_empty_until_reset(browser, corpus):
    """Intent: clearing a pre-filled table cell keeps an optional cell empty and stops on a required one."""
    recipe = corpus / "clients" / "alpha" / "requests" / "recipes" / "cartons.yaml"
    text = recipe.read_text().replace("rows: [{}]", 'rows: [{item_id: "", quantity: 5}]').replace(
        "      - {id: serial, label: Serial number, kind: text}\n",
        '      - {id: expiry_date, label: Expiry date, kind: date, default: "2031-12-31"}\n'
        "      - {id: serial, label: Serial number, kind: text}\n",
        1,
    ).replace(
        "      SerialNumber: ${row.serial}",
        "      ExpiryDate: ${row.expiry_date}\n      SerialNumber: ${row.serial}",
        1,
    )
    recipe.write_text(text)

    page = built(browser, read(browser, CARTONS), counter__CTN="7")
    # An empty cell in the recipe's preset row still takes its column default, even after editing another cell.
    assert page.value("row.cartons.0.item_id") == "SAMPLE-WIDGET"
    assert page.value("row.cartons.0.quantity") == "5"
    assert page.value("row.cartons.0.expiry_date") == "2031-12-31"

    # Clearing an optional pre-filled cell omits it and stays empty across rebuilds.
    page = built(browser, page, row__cartons__0__expiry_date="")
    for _ in range(2):
        page = built(browser, page)
        assert page.value("row.cartons.0.expiry_date") == ""
        assert json.loads(page.texts["body-1"]) == {
            "CartonId": "CTN00007", "ItemId": "SAMPLE-WIDGET", "Quantity": 5}
    assert page.buttons["reset:cartons.0.expiry_date"]
    same_text(page, tool(browser, {
        "client": "alpha", "recipe": "cartons", "variant": "loose",
        "counters": {"CTN": 7}, "values": {"cartons": [{"quantity": 5, "expiry_date": ""}]}}))

    # Clearing required pre-filled cells stops the build, withholds the body and keeps them empty.
    page = built(browser, page, row__cartons__0__quantity="", row__cartons__0__item_id="")
    for _ in range(2):
        page = built(browser, page)
        assert page.value("row.cartons.0.quantity") == ""
        assert page.value("row.cartons.0.item_id") == ""
        assert page.bodies() == []
        assert "Cartons, row 1: give Item (item_id), Quantity (quantity)." in page.html
        assert page.buttons["collection"] is False
    assert page.buttons["reset:cartons.0.quantity"] and page.buttons["reset:cartons.0.item_id"]

    # Resetting each cell restores its recipe preset or column default.
    page = built(browser, page, button="reset:cartons.0.quantity")
    page = built(browser, page, button="reset:cartons.0.item_id")
    page = built(browser, page, button="reset:cartons.0.expiry_date")
    assert json.loads(page.texts["body-1"]) == {
        "CartonId": "CTN00007", "ItemId": "SAMPLE-WIDGET", "Quantity": 5, "ExpiryDate": "2031-12-31"}


def test_advancing_counters_keeps_a_cleared_optional_counter_field_empty(browser, corpus):
    """Intent: advancing counters releases hand-typed ids without refilling a cleared optional id."""
    recipe = corpus / "clients" / "alpha" / "requests" / "recipes" / "inbound-shipment.yaml"
    text = recipe.read_text().replace(
        '  - {id: note, label: Note, kind: text, default: ""}',
        '  - {id: tag_id, label: Tag id, kind: text, new_id: {prefix: TAG, digits: 4}}\n'
        '  - {id: note, label: Note, kind: text, default: ""}',
        1,
    ).replace(
        "      Note: ${note}",
        "      TagId: ${tag_id}\n      Note: ${note}",
        1,
    )
    recipe.write_text(text)

    page = built(browser, read(browser, SHIPMENT), counter__SHP="120", counter__TAG="5")
    assert json.loads(page.texts["body-1"])["TagId"] == "TAG0005"
    page = built(browser, page, field__tag_id="")
    assert "TagId" not in json.loads(page.texts["body-1"])

    page = built(browser, page, button="advance")
    body = json.loads(page.texts["body-1"])
    assert body["ShipmentId"] == "SHP000121"
    assert "TagId" not in body
    assert page.value("field.tag_id") == ""


def test_the_build_that_restores_remembered_numbers_keeps_the_notice(browser):
    notice = "Your values were cleared, because you switched to or from a production environment."
    page = built(browser, read(browser, SHIPMENT), counter__SHP="1", field__quantity="99")
    page = built(browser, page, environment="live-MAIN")
    # The page's script enables this field when it restores numbers and builds by itself.
    assert "switched_production" not in {name for name, _ in page.fields}
    page.fields.append(["switched_production", "yes"])

    page = built(browser, page, counter__SHP="3")
    assert notice in page.html
    assert notice not in built(browser, page).html


def test_the_token_cannot_be_filled_in(browser, corpus):
    environments = corpus / "clients" / "alpha" / "requests" / "environments.yaml"
    # A variable that reads the token must not carry a forced one back into the page.
    environments.write_text(environments.read_text().replace(
        "variables:\n", 'variables:\n  - {key: audit_tag, value: "user-{{token}}"}\n', 1))
    page = read(browser, SHIPMENT)
    assert "variable.token" not in {name for name, _ in page.fields}
    page.fields.append(["variable.token", "typed-by-hand"])

    reply = submit(browser, page)

    assert reply.status_code == 422 and "variables cannot set" in reply.text
    assert "typed-by-hand" not in reply.text
    assert "typed-by-hand" not in reply.text


def test_the_listing_is_the_tree_and_searches_titles_and_request_names(browser):
    def found(query):
        page = read(browser, f"/projects/alpha/requests?q={query}")
        return [link.partition("variant=")[2] for link in page.links if "?variant=" in link]

    listing = read(browser, "/projects/alpha/requests")
    assert "Receive a shipment" in listing.html and "Shipment from a paper note" in listing.html
    assert found("") == ["standard", "urgent", "loose"]
    assert found("urgent") == ["urgent"]
    # "Arrive shipment" is a request of the collection that both shipments can use.
    assert found("arrive+shipment") == ["standard", "urgent"]
    assert "Shipment from a paper note" in read(browser, "/projects/alpha/requests?q=paper").html
    assert "Nothing matched" in read(browser, "/projects/alpha/requests?q=zzz").html


def test_a_member_sees_the_recipes_of_their_own_projects_only(browser):
    listed = read(browser, "/requests").links
    assert {link.split("/")[2] for link in listed if "?variant=" in link} == {"alpha"}
    own = read(browser, SHIPMENT)
    assert "/projects/alpha/requests" in own.links
    for path in ("/projects/beta/requests", "/projects/beta/requests/inbound-shipment",
                 "/projects/nowhere/requests/inbound-shipment", "/projects/alpha/requests/nothing",
                 "/projects/alpha/requests/inbound-shipment?variant=nothing"):
        reply = browser.get(path)
        assert reply.status_code == 404, path
        assert "Beta" not in reply.text

    own.action = own.action.replace("/alpha/", "/beta/")
    for button in ("build", "collection", "process", "environment"):
        reply = submit(browser, own, button=button, counter__SHP="1")
        assert reply.status_code == 404 and "content-disposition" not in reply.headers, button


def test_a_project_without_recipes_says_so(served, monkeypatch):
    provider = Provider(served, monkeypatch)
    with TestClient(build_http_app(served), base_url=served.public_origin, follow_redirects=False) as client:
        provider.sign_in(client, ["team-gamma"])
        assert "No request recipes" in client.get("/projects/gamma/requests").text
        assert client.get("/projects/gamma/requests/inbound-shipment").status_code == 404


def test_the_pages_need_a_sign_in_and_their_own_form(browser):
    page = read(browser, SHIPMENT)
    assert submit(browser, page, csrf="forged").status_code == 403
    assert browser.get(SHIPMENT).headers["cache-control"] == "no-store"
    browser.cookies.clear()
    for reply in (browser.get("/requests"), browser.get(SHIPMENT), submit(browser, page)):
        assert reply.status_code == 303 and reply.headers["location"] == "/login"


def test_the_export_buttons_give_files_with_the_text_of_the_page(browser):
    page = built(browser, read(browser, SHIPMENT), view="values", counter__SHP="120",
                 variable__facility="DOCK-1")

    def download(button):
        reply = submit(browser, page, button=button)
        assert reply.status_code == 200, reply.text
        return reply.headers["content-disposition"], reply.json()

    name, collection = download("collection")
    assert name == 'attachment; filename="inbound-shipment-standard.postman_collection.json"'
    # The collection keeps the variables whatever view the page shows.
    assert collection["item"][0]["request"]["url"]["raw"] == "{{receiving}}/api/shipments"
    assert json.loads(collection["item"][0]["request"]["body"]["raw"])["ShipmentId"] == "SHP000120"

    name, process = download("process")
    assert name == 'attachment; filename="inbound-receive-shipment.postman_collection.json"'
    assert [folder["name"] for folder in process["item"]] == ["Standard shipment", "Urgent shipment"]

    name, environment = download("environment")
    assert name == 'attachment; filename="sandbox-QA.postman_environment.json"'
    assert {row["key"]: row["value"] for row in environment["values"]}["facility"] == "DOCK-1"

    assert page.texts["curl"].count("curl -sS -X POST 'https://sandbox.example.invalid/receiving/") == 2


def test_a_blocked_build_gives_no_collection(browser):
    reply = submit(browser, read(browser, SHIPMENT), button="collection", field__quantity="0",
                   counter__SHP="1")

    assert "content-disposition" not in reply.headers
    assert "No file was made: the requests are blocked." in reply.text


def test_without_client_folders_there_is_no_requests_section(served, monkeypatch):
    provider = Provider(served, monkeypatch)
    bare = served.model_copy(update={"clients_dir": ""})
    with TestClient(build_http_app(bare), base_url=served.public_origin, follow_redirects=False) as client:
        provider.sign_in(client, ["team-alpha"])
        assert client.get("/requests").status_code == 404
        assert client.get("/projects/alpha/requests").status_code == 404
        assert "/requests" not in Page(client.get("/knowledge").text).links
