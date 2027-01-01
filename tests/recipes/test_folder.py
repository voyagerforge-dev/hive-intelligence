"""Intent: a recipe folder holds no secrets, guards production, and its examples can be checked."""
import pytest

from hive.cli import main
from hive.recipes import RecipeError
from hive.recipes.load import read_folder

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
])
def test_check_names_what_is_wrong(folder_copy, capsys, name, old, new, words):
    change(folder_copy, name, old, new)
    assert main(["recipes", "check", str(folder_copy)]) == 1
    assert words in capsys.readouterr().err


def test_an_example_that_cannot_be_compared_is_named_and_not_skipped(folder_copy, capsys):
    (folder_copy / "examples" / "list.yaml").write_text("- ShipmentId: SHP000900\n")
    assert main(["recipes", "check", str(folder_copy)]) == 1
    assert "examples/list.yaml: not a mapping" in capsys.readouterr().err


@pytest.mark.parametrize("folder", ["", "missing"])
def test_check_refuses_a_folder_that_is_not_there(tmp_path, folder):
    with pytest.raises(SystemExit, match="folder"):
        main(["recipes", "check", str(tmp_path / folder) if folder else ""])
