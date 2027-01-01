"""Intent: the requests page replaces the data creator's exports. A Postman environment, a Postman
collection and a curl script hold the text of the build, hold no secret, and mark production."""
import json
import os
import stat
import subprocess
import sys
from datetime import UTC, datetime

import pytest

from hive.recipes import RecipeError
from hive.recipes.build import build
from hive.recipes.export import (
    build_process,
    curl_script,
    postman_collection,
    postman_environment,
    process_collection,
)
from hive.recipes.load import read_folder

from .conftest import SAMPLE, change

NOW = datetime(2030, 1, 2, 3, 4, tzinfo=UTC)
# Stands in for curl: it keeps what the shell hands over and opens no connection.
RECORDING_CURL = f"""#!{sys.executable}
import json, os, sys
args = sys.argv[1:]
body = sys.stdin.read() if "@-" in args else None
with open(os.environ["CALLS"], "a") as calls:
    calls.write(json.dumps({{"args": args, "body": body}}) + "\\n")
"""


def shipment(folder, **options):
    options = {"counters": {"SHP": 120}, "now": NOW} | options
    return build(folder, "inbound-shipment", "standard", **options)


@pytest.fixture
def run(tmp_path):
    """Run a script in bash and give back each curl call: its method, address, headers and body."""
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    curl = bin_folder / "curl"
    curl.write_text(RECORDING_CURL)
    curl.chmod(curl.stat().st_mode | stat.S_IXUSR)

    def go(script):
        calls = tmp_path / "calls.jsonl"
        calls.unlink(missing_ok=True)
        subprocess.run(["bash", "-eu"], input=script, text=True, check=True, cwd=tmp_path, timeout=30,
                       env={"PATH": f"{bin_folder}{os.pathsep}{os.environ['PATH']}", "CALLS": str(calls)})
        out = []
        for line in calls.read_text().splitlines():
            call = json.loads(line)
            args = call["args"]
            out.append({"method": args[args.index("-X") + 1], "url": args[args.index("-X") + 2],
                        "headers": [args[n + 1] for n, arg in enumerate(args) if arg == "-H"],
                        "body": call["body"]})
        return out

    return go


def test_the_curl_script_sends_the_built_requests_with_the_environment_values(run):
    folder = read_folder(SAMPLE)
    calls = run(curl_script(folder, shipment(folder, steps={"arrive": True, "list": True})))

    base = "https://sandbox.example.invalid/receiving/api/shipments"
    assert [(call["method"], call["url"]) for call in calls] == [
        ("POST", base), ("POST", f"{base}/SHP000120/arrive"), ("POST", f"{base}/search"),
        ("GET", f"{base}?shipmentId=SHP000120")]
    assert calls[0]["headers"] == ["Authorization: Bearer <token>", "Content-Type: application/json",
                                   "Organization: QA"]
    assert json.loads(calls[0]["body"])["ShipmentId"] == "SHP000120"
    # The id an earlier step gives starts as the id that step sends.
    assert json.loads(calls[1]["body"]) == {"ShipmentId": "SHP000120"}
    assert calls[3]["body"] is None


def test_a_typed_value_reaches_the_body_as_text_and_runs_nothing(run, tmp_path):
    note = "$(touch ran) `touch ran` \\ \"quoted\" 'single' $HOME ! JSON"
    folder = read_folder(SAMPLE)
    calls = run(curl_script(folder, shipment(folder, values={"note": note})))

    assert json.loads(calls[0]["body"])["Note"] == note
    assert not (tmp_path / "ran").exists()


def test_recipe_words_cannot_add_a_command_to_the_script(folder_copy, run, tmp_path):
    change(folder_copy, "recipes/inbound-shipment.yaml", "title: Create the shipment",
           'title: "Create\\ntouch ran"')
    change(folder_copy, "environments.yaml", "Organization: \"{{organization}}\"",
           "Organization: \"{{organization}}$(touch ran)\"")
    folder = read_folder(folder_copy)
    calls = run(curl_script(folder, shipment(folder)))

    assert calls[0]["headers"][-1] == "Organization: QA$(touch ran)"
    assert not (tmp_path / "ran").exists()


def test_a_line_break_in_a_typed_variable_adds_no_header(run):
    folder = read_folder(SAMPLE)
    typed = {"organization": "QA\r\nX-Extra: 1"}
    calls = run(curl_script(folder, shipment(folder, variables=typed), typed))

    assert calls[0]["headers"][2:] == ["Organization: QA X-Extra: 1"]


def test_a_variable_the_shell_uses_itself_is_not_overwritten(folder_copy, run):
    change(folder_copy, "environments.yaml", "Content-Type: application/json",
           'Content-Type: application/json\n  X-Site: "{{path}}"')
    change(folder_copy, "environments.yaml", '{key: facility, value: ""}',
           '{key: path, value: north}')
    folder = read_folder(folder_copy)
    calls = run(curl_script(folder, shipment(folder)))

    assert "X-Site: north" in calls[0]["headers"]


def test_production_is_named_in_each_export():
    folder = read_folder(SAMPLE)
    built = shipment(folder, environment="live-MAIN", values={"item_id": "A-1"})

    assert "# WARNING: This request changes production data." in curl_script(folder, built)
    collection = postman_collection(folder, built)
    assert collection["info"]["name"] == "Sample - Inbound shipment: Standard (production)"
    assert "WARNING: This request changes production data." in collection["item"][0]["request"]["description"]
    assert postman_environment(folder, "live-MAIN")["name"] == "live-MAIN (production)"


def test_the_collection_holds_the_requests_of_the_build_and_no_token():
    folder = read_folder(SAMPLE)
    built = shipment(folder, steps={"arrive": True, "list": True})
    collection = postman_collection(folder, built)

    assert [item["name"] for item in collection["item"]] == [
        "1. Create the shipment", "2. Arrive the shipment", "3. Find the shipment",
        "4. List the shipments"]
    create, arrive, _, listed = (item["request"] for item in collection["item"])
    assert create["body"]["raw"] == built["requests"][0]["body"]
    assert create["header"][0] == {"key": "Authorization", "value": "Bearer {{token}}"}
    assert arrive["url"] == {"raw": "{{receiving}}/api/shipments/{{shipmentId}}/arrive",
                             "host": ["{{receiving}}"],
                             "path": ["api", "shipments", "{{shipmentId}}", "arrive"]}
    assert listed["url"]["query"] == [{"key": "shipmentId", "value": "SHP000120"}]
    assert "body" not in listed
    assert collection["variable"] == [{"key": "shipmentId", "value": "SHP000120"}]
    script = "\n".join(collection["item"][0]["event"][0]["script"]["exec"])
    assert 'publish("shipmentId", "data.ShipmentId", response);' in script


def test_a_folder_that_declares_no_token_variable_gets_none_in_the_collection(folder_copy):
    change(folder_copy, "environments.yaml", 'blank: [token]', 'blank: []')
    change(folder_copy, "environments.yaml", '  - {key: token, value: "", type: secret}\n', '')
    folder = read_folder(folder_copy)
    collection = postman_collection(folder, shipment(folder))

    assert [variable["key"] for variable in collection["variable"]] == ["shipmentId"]


def test_a_secret_named_variable_no_environment_declares_is_left_to_the_person(folder_copy):
    change(folder_copy, "environments.yaml", "Content-Type: application/json",
           'Content-Type: application/json\n  X-Api: "{{apiKey}}"')
    folder = read_folder(folder_copy)
    built = shipment(folder)

    assert [variable["key"] for variable in postman_collection(folder, built)["variable"]] == ["shipmentId"]
    assert "API_KEY='<apiKey>'  # type it here; never commit or share it" in curl_script(folder, built)


# Stands in for Postman's sandbox: it answers with a list and keeps what the script sets.
POSTMAN = """
const kept = {};
const pm = {
  response: {json: () => [{ShipmentId: "SHP000900"}]},
  request: {body: {raw: "{}"}},
  collectionVariables: {set: (name, value) => { kept[name] = value; }},
};
%s
console.log(JSON.stringify(kept));
"""


def test_the_collection_script_keeps_an_id_from_a_response_that_is_a_list(folder_copy):
    change(folder_copy, "recipes/inbound-shipment.yaml", "post_response_vars: {shipmentId: data.ShipmentId}",
           'post_response_vars: {shipmentId: "[0].ShipmentId"}')
    folder = read_folder(folder_copy)
    script = postman_collection(folder, shipment(folder))["item"][0]["event"][0]["script"]["exec"]
    ran = subprocess.run(["node"], input=POSTMAN % "\n".join(script), text=True, capture_output=True,
                         check=True, timeout=30)

    assert json.loads(ran.stdout) == {"shipmentId": "SHP000900"}


@pytest.mark.parametrize("refused", [{"values": {"note": "Bearer abcdefgh12345678abcdefgh"}},
                                     {"settings": {"customer_id": "Bearer abcdefgh12345678abcdefgh"}},
                                     {"counters": {"SHP": "soon"}}, {"variables": {"token": "abc"}}])
def test_an_input_no_build_takes_refuses_the_whole_process(refused):
    folder = read_folder(SAMPLE)
    _, process = folder.process_of("inbound-shipment", "standard")
    own = ("inbound-shipment", "standard", {"values": refused.pop("values", {})})
    with pytest.raises(RecipeError, match="bearer token|next free number|variables cannot set"):
        build_process(folder, process, own=own, now=NOW, **{"counters": {"SHP": 120}} | refused)


def test_the_environment_file_has_every_variable_and_an_empty_token():
    environment = postman_environment(read_folder(SAMPLE), "sandbox-QA", {"facility": "DOCK-1"})
    assert {row["key"]: row["value"] for row in environment["values"]} == {
        "envurl": "https://sandbox.example.invalid", "receiving": "{{envurl}}/receiving",
        "organization": "QA", "facility": "DOCK-1", "token": ""}


@pytest.mark.parametrize("variables", [{"token": "abc"}, {"nothing": "abc"}])
def test_an_export_takes_no_token_and_no_unknown_variable(variables):
    folder = read_folder(SAMPLE)
    for export in (lambda: postman_environment(folder, "sandbox-QA", variables),
                   lambda: curl_script(folder, shipment(folder), variables)):
        with pytest.raises(RecipeError, match="variables cannot set"):
            export()


def test_a_blocked_build_makes_no_collection_and_no_script():
    folder = read_folder(SAMPLE)
    blocked = shipment(folder, values={"quantity": 0})
    for export in (postman_collection, curl_script):
        with pytest.raises(RecipeError, match="blocked"):
            export(folder, blocked)


def test_a_process_has_a_folder_for_each_variant_with_ids_after_one_another(folder_copy):
    folder = read_folder(folder_copy)
    _, process = folder.process_of("inbound-shipment", "standard")
    built = build_process(folder, process, counters={"SHP": 120}, now=NOW)
    collection = process_collection(folder, "Inbound - Receive a shipment", built)

    assert [one["name"] for one in collection["item"]] == ["Standard shipment", "Urgent shipment"]
    ids = [json.loads(one["item"][0]["request"]["body"]["raw"])["ShipmentId"] for one in collection["item"]]
    assert ids == ["SHP000120", "SHP000121"]
    assert "Left out" not in collection["info"]["description"]


def test_a_variant_that_is_blocked_is_left_out_of_the_process_and_named(folder_copy):
    change(folder_copy, "checks.yaml", "rules:\n", "rules:\n  - {id: no-urgent, when: priority == 'HIGH', "
           "text: Urgent shipments are closed.}\n")
    folder = read_folder(folder_copy)
    _, process = folder.process_of("inbound-shipment", "standard")
    built = build_process(folder, process, counters={"SHP": 120}, now=NOW)
    collection = process_collection(folder, "Inbound - Receive a shipment", built)

    assert [one["name"] for one in collection["item"]] == ["Standard shipment"]
    assert "Left out:\n- Urgent shipment: Urgent shipments are closed." in collection["info"]["description"]


def test_a_process_with_no_variant_that_builds_makes_no_file():
    folder = read_folder(SAMPLE)
    _, process = folder.process_of("inbound-shipment", "standard")
    # No counter, so no shipment can take an id.
    with pytest.raises(RecipeError, match="no variant of this process builds"):
        process_collection(folder, "Inbound", build_process(folder, process, now=NOW))
