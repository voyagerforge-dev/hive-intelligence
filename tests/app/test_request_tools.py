"""Intent: Claude in a project builds exact request text through the connector, for that
project's members only."""
import json
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from hive.app.db import Identity, Store
from hive.app.web import build_http_app
from tests.app.test_notes import PROXY_SECRET, mcp_request
from tests.app.test_shell import Provider

CONCEPTS = Path(__file__).parents[1] / "serve" / "fixtures" / "corpus" / "concepts"
SAMPLE = Path(__file__).parents[2] / "examples" / "requests"
TOOLS = ("list_request_recipes", "describe_request", "build_request")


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
def app(settings, corpus, projects, monkeypatch):
    Provider(settings, monkeypatch)
    served = settings.model_copy(update={
        "connector_proxy_secret": SecretStr(PROXY_SECRET),
        "concepts_dir": str(corpus / "concepts"), "clients_dir": str(corpus / "clients")})
    with TestClient(build_http_app(served), base_url=settings.public_origin) as client:
        yield client


def call(client, name, arguments, group="team-alpha"):
    reply = mcp_request(client, "tools/call", {"name": name, "arguments": arguments}, groups=(group,))
    assert reply.status_code == 200, reply.text
    return reply.json()["result"]


def built(client, name, arguments, group="team-alpha") -> dict:
    result = call(client, name, arguments, group)
    assert not result["isError"], result
    return result["structuredContent"]


def refusal(client, name, arguments, group="team-alpha") -> str:
    result = call(client, name, arguments, group)
    assert result["isError"], result
    return " ".join(part["text"] for part in result["content"])


SHIPMENT = {"client": "alpha", "recipe": "inbound-shipment", "variant": "standard"}


def test_a_member_lists_describes_and_builds(app):
    listed = built(app, "list_request_recipes", {})["projects"]
    assert [project["client"] for project in listed] == ["alpha"]
    assert [recipe["id"] for recipe in listed[0]["recipes"]] == ["inbound-shipment", "cartons"]
    assert listed[0]["environments"][-1] == {"name": "live-MAIN", "production": True, "default": False}

    fields = built(app, "describe_request", SHIPMENT)["fields"]
    assert {"shipment_id", "item_id", "quantity"} <= {field["id"] for field in fields}

    result = built(app, "build_request", SHIPMENT | {
        "environment": "sandbox-UAT", "values": {"item_id": "A-1", "quantity": 2},
        "counters": {"SHP": 900}})
    assert not result["blocked"]
    body = json.loads(result["requests"][0]["body"])
    assert (body["ShipmentId"], body["Lines"]) == ("SHP000900", [{"ItemId": "A-1", "Quantity": 2}])


def test_the_tools_say_they_change_nothing(app):
    listed = mcp_request(app, "tools/list", groups=("team-alpha",)).json()["result"]["tools"]
    annotations = {tool["name"]: tool["annotations"] for tool in listed if tool["name"] in TOOLS}
    assert set(annotations) == set(TOOLS)
    assert all(a["readOnlyHint"] and not a["destructiveHint"] for a in annotations.values())


@pytest.mark.parametrize("name", TOOLS)
def test_another_projects_recipes_are_not_given(app, name):
    words = refusal(app, name, SHIPMENT | {"client": "beta"} if name != "list_request_recipes"
                    else {"client": "beta"})
    assert words.endswith("You are not a member of a project with that name, or it has no request recipes.")
    assert "Beta only" not in words
    assert "Beta only" not in json.dumps(built(app, "list_request_recipes", {}))
    # The project's own member reads it.
    assert "Beta only" in json.dumps(built(app, "list_request_recipes", {}, group="team-beta"))


@pytest.mark.parametrize("client", ["../alpha", "nowhere", "gamma"])
def test_a_name_that_is_no_project_with_recipes_builds_nothing(app, client):
    words = refusal(app, "build_request", SHIPMENT | {"client": client}, group="team-gamma")
    assert words.endswith("it has no request recipes.")


def test_a_link_to_another_projects_folder_gives_nothing(app, corpus):
    (corpus / "clients" / "gamma").mkdir()
    (corpus / "clients" / "gamma" / "requests").symlink_to(corpus / "clients" / "beta" / "requests")
    assert built(app, "list_request_recipes", {}, group="team-gamma") == {"projects": []}


def test_a_project_folder_that_links_to_another_project_gives_nothing(app, corpus):
    (corpus / "clients" / "gamma").symlink_to(corpus / "clients" / "beta")
    assert built(app, "list_request_recipes", {}, group="team-gamma") == {"projects": []}
    words = refusal(app, "build_request", SHIPMENT | {"client": "gamma"}, group="team-gamma")
    assert words.endswith("it has no request recipes.")


def test_a_folder_that_cannot_be_used_is_named_and_not_shown(app, corpus):
    path = corpus / "clients" / "alpha" / "requests" / "environments.yaml"
    path.write_text(path.read_text().replace('{key: token, value: "", type: secret}',
                                             '{key: token, value: "abc123", type: secret}'))
    project = built(app, "list_request_recipes", {})["projects"][0]
    assert project == {"client": "alpha", "problem": "The recipes cannot be used: environments.yaml: "
                       "token must stay empty. A recipe folder holds no secrets."}
    assert "abc123" not in refusal(app, "build_request", SHIPMENT)


def test_build_request_distinguishes_cleared_values_from_missing_ones(app, corpus):
    """Intent: build_request keeps cleared optional values empty and stops on cleared required ones."""
    cartons = corpus / "clients" / "alpha" / "requests" / "recipes" / "cartons.yaml"
    text = cartons.read_text()
    text = text.replace(
        "      - {id: serial, label: Serial number, kind: text}\n",
        '      - {id: expiry_date, label: Expiry date, kind: date, default: "2031-12-31"}\n'
        "      - {id: serial, label: Serial number, kind: text}\n",
        1,
    ).replace(
        "      SerialNumber: ${row.serial}",
        "      ExpiryDate: ${row.expiry_date}\n      SerialNumber: ${row.serial}",
        1,
    )
    cartons.write_text(text)

    base = {"client": "alpha", "recipe": "cartons", "variant": "loose", "counters": {"CTN": 7}}
    defaulted = built(app, "build_request", base)
    assert not defaulted["blocked"]
    assert json.loads(defaulted["requests"][0]["body"]) == {
        "CartonId": "CTN00007", "ItemId": "SAMPLE-WIDGET", "Quantity": 1, "ExpiryDate": "2031-12-31"}

    for empty in ("", None):
        cleared_opt = built(app, "build_request", base | {"values": {"cartons": [{"expiry_date": empty}]}})
        assert not cleared_opt["blocked"]
        assert json.loads(cleared_opt["requests"][0]["body"]) == {
            "CartonId": "CTN00007", "ItemId": "SAMPLE-WIDGET", "Quantity": 1}

        cleared_req = built(app, "build_request", base | {"values": {"cartons": [{"item_id": empty}]}})
        assert cleared_req["blocked"]
        assert cleared_req["requests"][0]["body"] is None
        assert [c["text"] for c in cleared_req["checks"] if c["kind"] == "stop"] == [
            "Cartons, row 1: give Item (item_id)."]

    listed = mcp_request(app, "tools/list", groups=("team-alpha",)).json()["result"]["tools"]
    build_tool = next(tool for tool in listed if tool["name"] == "build_request")
    assert "clear a pre-filled value" in build_tool["inputSchema"]["properties"]["values"]["description"]
