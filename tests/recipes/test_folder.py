"""Intent: a recipe folder holds no secrets, guards production, and its examples can be checked."""
import pytest

from hive.cli import main
from hive.recipes import RecipeError
from hive.recipes.load import load, read_folder

from .conftest import change

JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmaXh0dXJlIn0.c2lnbmF0dXJl"


@pytest.mark.parametrize(("name", "old", "new", "words"), [
    ("environments.yaml", '{key: token, value: "", type: secret}',
     '{key: token, value: "abc123", type: secret}', "token must stay empty"),
    ("environments.yaml", '{key: facility, value: ""}',
     '{key: apiKey, value: "abc123"}', "apiKey is a secret"),
    ("environments.yaml", "samples: {item: SAMPLE-WIDGET}",
     "values: {token: abc123}", "token must stay empty"),
    ("recipes/inbound-shipment.yaml", "default: SAMPLE-WIDGET", f"default: {JWT}",
     "recipes/inbound-shipment.yaml: form[1].default stores a JSON web token"),
    ("examples/shipment-standard.yaml", "Priority: NORMAL", "Priority: Bearer abcdefgh12345678abcdefgh",
     "examples/shipment-standard.yaml: payload.Priority stores a bearer token"),
    ("environments.yaml", "https://sandbox.example.invalid", "https://svc:hunter2@sandbox.example.invalid",
     "stores a login inside an address"),
    ("environments.yaml", "environment: QA}", "environment: QA", "not valid YAML"),
])
def test_a_folder_that_stores_a_secret_is_refused_without_showing_it(folder_copy, name, old, new, words):
    change(folder_copy, name, old, new)
    with pytest.raises(RecipeError) as refusal:
        read_folder(folder_copy)
    message = str(refusal.value)
    assert words in message
    assert not any(secret in message for secret in ("abc123", "eyJ", "abcdefgh12345678", "hunter2"))


@pytest.mark.parametrize(("name", "old", "new", "words"), [
    ("environments.yaml", 'values: {envurl: "https://sandbox.example.invalid"}',
     'values: {envurl: "https://sandbox.example.invalid", apiKey: abc123}', "sandbox-QA: apiKey stores a secret"),
    ("environments.yaml", "samples: {item: SAMPLE-WIDGET}", "values: {apiKey: abc123}",
     "sandbox-QA: apiKey stores a secret"),
    ("environments.yaml", "samples: {item: SAMPLE-WIDGET}", "samples: {apiKey: abc123}",
     "sandbox-QA: samples: apiKey stores a secret"),
    ("environments.yaml", "Content-Type: application/json", "Cookie: sid=abc123",
     "headers: Cookie stores a secret"),
    ("recipes/inbound-shipment.yaml", "why: The shipment is what the dock receives against.",
     "headers: {Authorization: Basic abc123}", "step create: headers: Authorization stores a secret"),
    ("recipes/inbound-shipment.yaml", 'query: {shipmentId: "${shipment_id}"}', "query: {api_key: abc123}",
     "step list: query: api_key stores a secret"),
])
def test_a_secret_written_under_a_secret_name_is_refused(folder_copy, name, old, new, words):
    change(folder_copy, "environments.yaml", '{key: facility, value: ""}', '{key: apiKey, value: ""}')
    change(folder_copy, name, old, new)
    with pytest.raises(RecipeError) as refusal:
        read_folder(folder_copy)
    assert words in str(refusal.value)
    assert "abc123" not in str(refusal.value)


def test_a_secret_named_query_may_take_its_value_from_a_field(folder_copy):
    change(folder_copy, "recipes/inbound-shipment.yaml", 'query: {shipmentId: "${shipment_id}"}',
           'query: {pageToken: "${shipment_id}"}')
    assert read_folder(folder_copy).recipes["inbound-shipment"]


def test_a_postman_placeholder_is_not_a_secret(folder_copy):
    change(folder_copy, "examples/shipment-standard.yaml", "Made up for this example.",
           '"Sent with Authorization: Bearer {{warehouseAccessToken}}"')
    assert read_folder(folder_copy).examples


@pytest.mark.parametrize(("name", "old", "new", "words"), [
    ("environments.yaml", "default: {stack: sandbox, environment: QA}",
     "default: {stack: live, environment: MAIN}", "the default environment is production"),
    ("environments.yaml", "      - name: MAIN", "      - name: MAIN\n        samples: {item: A}",
     "live-MAIN is production, so it takes no samples or data"),
])
def test_a_folder_that_does_not_guard_production_is_refused(folder_copy, name, old, new, words):
    change(folder_copy, name, old, new)
    with pytest.raises(RecipeError, match=words):
        read_folder(folder_copy)


@pytest.mark.parametrize(("name", "old", "new", "words"), [
    ("environments.yaml", "      - name: MAIN", "      - name: MAIN\n        production: true",
     "stack live: environments: unknown keys: production"),
    ("environments.yaml", "    production: true", "    prodution: true", "stacks: unknown keys: prodution"),
    ("environments.yaml", "blank: [token]", "blank: token", "environments.yaml: blank is a list"),
    ("requests.yaml", "name: Create carton}", "nmae: x, name: Create carton}", "unknown keys: nmae"),
    ("checks.yaml", "step: create", "stpe: create", "rule quantity-above-zero: unknown keys: stpe"),
    ("checks.yaml", "level: stop", "level: stop\n    recipe: cartons", "recipe is a list"),
    ("recipes/inbound-shipment.yaml", "required: true, default: 10}", "requried: true, default: 10}",
     "quantity: unknown keys: requried"),
    ("recipes/inbound-shipment.yaml", 'label: Note, kind: text, default: ""}',
     'label: Note, kind: text, default: "", only: standard}', "note: only is a list"),
    ("recipes/inbound-shipment.yaml", "optional: {label: List it", "optinal: {label: List it",
     "step list: unknown keys: optinal"),
    ("recipes/cartons.yaml", "variants:", 'derived:\n  total: {expr: "1 +"}\nvariants:',
     "is not a valid expression"),
    ("recipes/cartons.yaml", "variants:", "derived:\n  total: {first: cartons}\nvariants:",
     "derived total: first is a list"),
])
def test_a_folder_that_would_drop_a_rule_in_silence_is_refused(folder_copy, name, old, new, words):
    change(folder_copy, name, old, new)
    with pytest.raises(RecipeError, match=words):
        read_folder(folder_copy)


def test_a_file_that_cannot_be_looked_at_is_named(folder_copy):
    (folder_copy / "recipes" / "long.yaml").symlink_to("a" * 300)
    with pytest.raises(RecipeError, match="recipes/long.yaml: cannot be read"):
        load(folder_copy)


def test_a_link_out_of_the_folder_is_refused(folder_copy, tmp_path):
    outside = tmp_path / "outside.yaml"
    outside.write_text("id: stray\n")
    (folder_copy / "recipes" / "stray.yaml").symlink_to(outside)
    with pytest.raises(RecipeError, match="recipes/stray.yaml: links outside"):
        read_folder(folder_copy)


def test_check_passes_the_shipped_sample(folder_copy, capsys):
    assert main(["recipes", "check", str(folder_copy)]) == 0
    assert capsys.readouterr().out == "2 recipes, 3 variants, 3 environments, 1 examples: all pass\n"


@pytest.mark.parametrize(("name", "old", "new", "words"), [
    ("examples/shipment-standard.yaml", "Quantity: 5}", "Quantity: 6}",
     "examples/shipment-standard.yaml: Lines[0].Quantity: the body sends 5, the payload holds 6"),
    ("checks.yaml", "when: quantity <= 0", "when: quantity <= nothing.here.at + 1", "variant standard"),
    ("recipes/cartons.yaml", "ItemId: ${row.item_id}", "ItemId: ${row.itemid}",
     "unknown value ${row.itemid}"),
    ("requests.yaml", "name: Create carton}",
     "name: Create carton}\n  - {method: POST, path: /receiving/api/cartons, folder: Inbound, name: Other}",
     "2 entries for POST /receiving/api/cartons"),
    ("recipes/cartons.yaml", "{id: serial, label: Serial number, kind: text}",
     "{id: serial, label: Serial number, kind: select, options: [a, b]}",
     "serial: each option is a mapping with a value"),
    ("recipes/inbound-shipment.yaml", "target: Attributes, ", "",
     "step create: an attribute needs a name, a value and a target"),
    ("checks.yaml", "step: create\n    level: stop\n    when: quantity <= 0",
     "step: arrive\n    level: stop\n    when: quantity <= nothing.here.at + 1", "variant standard"),
])
def test_check_names_what_is_wrong(folder_copy, capsys, name, old, new, words):
    change(folder_copy, name, old, new)
    assert main(["recipes", "check", str(folder_copy)]) == 1
    assert words in capsys.readouterr().err


def test_an_example_that_cannot_be_compared_is_named_and_not_skipped(folder_copy, capsys):
    (folder_copy / "examples" / "list.yaml").write_text("- ShipmentId: SHP000900\n")
    assert main(["recipes", "check", str(folder_copy)]) == 1
    assert "examples/list.yaml: not a mapping" in capsys.readouterr().err


def test_check_runs_the_rules_on_the_ids_that_counters_give(folder_copy):
    # Each rule divides by zero on an id that did not come from its counter.
    change(folder_copy, "checks.yaml", "when: quantity <= 0", 'when: 1 / (shipment_id[:3] == "SHP") < 0')
    change(folder_copy, "checks.yaml", "when: row.serial and row.quantity != 1",
           'when: 1 / (row.carton_id[:3] == "CTN") < 0')
    assert main(["recipes", "check", str(folder_copy)]) == 0


@pytest.mark.parametrize("folder", ["", "missing"])
def test_check_refuses_a_folder_that_is_not_there(tmp_path, folder):
    with pytest.raises(SystemExit, match="folder"):
        main(["recipes", "check", str(tmp_path / folder) if folder else ""])
