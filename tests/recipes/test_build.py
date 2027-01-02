"""Intent: the request tools give exact request text, as the data creator they replace does."""
import json
import socket
from datetime import UTC, datetime

import pytest

from hive.recipes import RecipeError
from hive.recipes.build import build, describe
from hive.recipes.expr import evaluate
from hive.recipes.load import load, read_folder
from hive.recipes.template import coerce

from .conftest import SAMPLE, change

NOW = datetime(2030, 3, 1, 8, 0, 30, tzinfo=UTC)


@pytest.fixture(scope="module")
def sample():
    return read_folder(SAMPLE)


def shipment(sample, **options):
    options.setdefault("counters", {"SHP": 41})
    return build(sample, "inbound-shipment", options.pop("variant", "standard"), now=NOW, **options)


def texts(result, kind):
    return [check["text"] for check in result["checks"] if check["kind"] == kind]


def test_a_request_is_the_exact_text_to_paste(sample):
    result = shipment(sample)
    create = result["requests"][0]
    assert create["request"] == {"collection": "Sample", "folder": ["Inbound"], "name": "Create shipment"}
    assert (create["method"], create["url"]) == ("POST", "{{receiving}}/api/shipments")
    assert create["headers"] == {"Authorization": "Bearer {{token}}", "Content-Type": "application/json",
                                 "Organization": "{{organization}}"}
    # The key order is the order of the template; the empty Note and Attributes are left out.
    assert create["body"] == """{
  "ShipmentId": "SHP000041",
  "Priority": "NORMAL",
  "ExpectedAt": "2030-03-01T09:00:00Z",
  "Lines": [
    {
      "ItemId": "SAMPLE-WIDGET",
      "Quantity": 10
    }
  ]
}"""
    assert not result["blocked"]
    assert result["next_counters"] == {"SHP": 42}


def test_values_view_fills_the_environment_and_keeps_the_token_a_variable(sample):
    result = shipment(sample, view="values", variant="urgent", values={"quantity": "3", "customer": "C-9"})
    create = result["requests"][0]
    assert create["url"] == "https://sandbox.example.invalid/receiving/api/shipments"
    assert create["headers"]["Organization"] == "QA"
    assert create["headers"]["Authorization"] == "Bearer {{token}}"
    body = json.loads(create["body"])
    assert body["Priority"] == "HIGH"
    assert body["Lines"] == [{"ItemId": "SAMPLE-WIDGET", "Quantity": 3}]
    assert body["Attributes"] == {"Customer": "C-9"}


def test_a_typed_host_reaches_the_addresses_built_from_it(sample):
    # The sample builds `receiving` from `envurl`, and every path starts at `receiving`.
    result = shipment(sample, view="values", variables={"envurl": "https://qa.example.invalid"})
    assert result["requests"][0]["url"] == "https://qa.example.invalid/receiving/api/shipments"


def test_a_typed_variable_is_sent_as_typed_and_never_expanded(sample):
    # Filled again and again, a value that names itself grows without bound.
    typed = "{{organization}}{{organization}}"
    result = shipment(sample, view="values", variables={"organization": typed})
    assert result["requests"][0]["headers"]["Organization"] == typed


def test_a_folder_variable_that_reads_itself_stays_a_variable(folder_copy):
    change(folder_copy, "environments.yaml", 'value: "{environment}"', 'value: "{{organization}}-{environment}"')
    result = shipment(load(folder_copy), view="values")
    assert result["requests"][0]["headers"]["Organization"] == "{{organization}}-QA"


def test_a_value_only_an_earlier_answer_gives_is_said_to_be_set_by_hand(sample):
    result = shipment(sample, steps={"arrive": True})
    arrive = result["requests"][1]
    assert arrive["url"] == "{{receiving}}/api/shipments/{{shipmentId}}/arrive"
    assert ("Step 2 uses {{shipmentId}}. After you send step 1, set it to data.ShipmentId of its "
            "response.") in texts(result, "check")


def test_a_missing_value_withholds_every_body(sample):
    result = shipment(sample, counters={}, environment="sandbox-UAT")
    assert result["blocked"]
    assert texts(result, "stop") == [
        ("Give the counter SHP for sandbox-UAT, the next free number, or a value for: "
         "Shipment id (shipment_id)."),
        "Give a value for: Item (item_id)."]
    assert [request["body"] for request in result["requests"]] == [None, None]
    assert result["next_counters"] == {}


def test_a_rule_stops_the_body_it_names(sample):
    result = shipment(sample, values={"quantity": 0})
    assert texts(result, "stop") == ["The quantity must be above 0."]
    assert result["requests"][0]["body"] is None


def test_one_row_that_is_not_complete_withholds_every_body_of_the_chain(sample):
    result = build(sample, "cartons", "loose", "live-MAIN", counters={"CTN": 7},
                   values={"cartons": [{"item_id": "A-1"}, {"item_id": "B", "serial": "S1", "quantity": 2},
                                       {}]})
    assert [request["body"] for request in result["requests"]] == [None, None, None]
    assert result["next_counters"] == {}
    assert texts(result, "stop") == [
        "Cartons, row 3: give Item (item_id).",
        "Carton CTN00008: a serial number is one unit, so the quantity must be 1."]


@pytest.mark.parametrize(("environment", "warned"), [("live-MAIN", True), ("sandbox-QA", False)])
def test_production_marks_each_request_that_can_change_data(sample, environment, warned):
    result = shipment(sample, environment=environment, values={"item_id": "A-1"},
                      steps={"list": True})
    create, search, listing = (request["production"] for request in result["requests"])
    assert create == ({"kind": "warning", "text": "This request changes production data."}
                      if warned else None)
    assert search == ({"kind": "note", "text": "This search reads production data."} if warned else None)
    assert listing is None
    assert result["requests"][2]["url"] == "{{receiving}}/api/shipments?shipmentId=SHP000041"


def test_the_proof_level_falls_when_a_value_adds_a_field_nothing_proves(sample):
    proven = shipment(sample)["requests"][0]["proof"]
    assert (proven["level"], proven["label"], proven["unproven"]) == (4, "Proven by a real payload", [])
    added = shipment(sample, values={"note": "fragile"})
    proof = added["requests"][0]["proof"]
    assert (proof["level"], proof["label"]) == (3, "Proven by a real payload, except 1 field")
    assert [(row["path"], row["kind"]) for row in proof["unproven"]] == [("Note", "unaudited")]
    assert "Step 1: No real payload proves Note. Check it in your tenant." in texts(added, "check")


def test_building_opens_no_connection(sample, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a request was sent")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    result = build(read_folder(SAMPLE), "inbound-shipment", "standard", "live-MAIN", view="values",
                   counters={"SHP": 1}, values={"item_id": "A"}, steps={"arrive": True, "list": True})
    assert all(request["body"] or request["method"] == "GET" for request in result["requests"])


def test_describe_says_where_each_value_comes_from(sample):
    described = describe(sample, "inbound-shipment", "standard", "sandbox-UAT", now=NOW)
    fields = {field["id"]: field for field in described["fields"]}
    assert fields["shipment_id"]["counter"] == "SHP" and "default" not in fields["shipment_id"]
    # UAT holds no test item, so the person must give one.
    assert (fields["item_id"]["default"], fields["item_id"]["from"]) == ("", "you give it")
    assert fields["customer"]["setting"] == "customer_id"
    assert fields["expected_at"]["default"] == "2030-03-01T09:00:00Z"
    assert "priority" not in fields


@pytest.mark.parametrize(("options", "words"), [
    ({"values": {"priority": "LOW"}}, "this variant takes no value for priority"),
    ({"steps": {"create": False}}, "no optional step create"),
    ({"environment": "sandbox-PROD"}, "no environment 'sandbox-PROD'"),
    ({"variables": {"token": "abc"}}, "variables cannot set 'token'"),
    ({"view": "curl"}, "view is one of"),
    ({"counters": {"SHP": "next"}}, "the counter SHP is the next free number"),
    ({"values": {"quantity": "many"}}, "'many' is not a number"),
    ({"values": {"quantity": "nan"}}, "'nan' is not a number"),
    ({"values": {"quantity": True}}, "True is not a number"),
    ({"values": {"note": {"a": 1}}}, "is not one text value"),
])
def test_an_input_the_recipe_does_not_take_is_refused(sample, options, words):
    with pytest.raises(RecipeError, match=words):
        shipment(sample, **options)


def test_a_typed_token_is_refused_and_not_repeated(sample):
    token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmaXh0dXJlIn0.c2lnbmF0dXJl"
    with pytest.raises(RecipeError) as refusal:
        shipment(sample, values={"note": f"Bearer {token}"})
    assert "values: note stores a" in str(refusal.value) and "eyJ" not in str(refusal.value)


def test_a_folder_is_read_again_after_a_file_changes(folder_copy):
    assert load(folder_copy).recipes["cartons"]["title"] == "Cartons"
    change(folder_copy, "recipes/cartons.yaml", "title: Cartons", "title: Cartons of stock")
    assert load(folder_copy).recipes["cartons"]["title"] == "Cartons of stock"


def test_a_collection_request_name_that_is_gone_is_reported_and_not_guessed(folder_copy):
    """Intent: the list of request names is private data, refreshed without a code change, and a
    name that no longer exists is reported (the plan for the private request collection)."""
    change(folder_copy, "recipes/inbound-shipment.yaml", "operation: {method: POST, path: /receiving/api/shipments}",
           "operation: {method: POST, path: /receiving/api/shipments}\n    request: Create shipment")
    assert shipment(load(folder_copy))["requests"][0]["request"]["name"] == "Create shipment"
    change(folder_copy, "requests.yaml", "name: Create shipment", "name: Create inbound shipment")
    result = shipment(load(folder_copy))
    assert result["requests"][0]["request"] is None
    assert ('The list of collection requests has no "Create shipment" for POST /receiving/api/shipments. '
            "Do not guess another name.") in texts(result, "check")
    assert result["requests"][0]["body"] is not None


def test_a_variant_may_fix_a_field_of_the_form(folder_copy):
    """Intent: recipes give the bodies the data creator gives, where a variant fixes a form field."""
    change(folder_copy, "recipes/inbound-shipment.yaml", "values: {priority: HIGH}",
           "values: {priority: HIGH, quantity: 50}")
    change(folder_copy, "recipes/inbound-shipment.yaml", '{id: note, label: Note, kind: text, default: ""}',
           "{id: note, label: Note, kind: text, default_expr: \"'for ' ~ quantity\"}")
    folder = load(folder_copy)
    body = json.loads(shipment(folder, variant="urgent")["requests"][0]["body"])
    assert (body["Lines"][0]["Quantity"], body["Note"]) == (50, "for 50")
    described = describe(folder, "inbound-shipment", "urgent", "sandbox-QA", now=NOW)
    assert "quantity" not in [field["id"] for field in described["fields"]]


def test_describe_names_the_counter_of_a_table_column(sample):
    table = describe(sample, "cartons", "loose", now=NOW)["fields"][0]
    assert {column["id"]: column.get("counter") for column in table["columns"]} == {
        "carton_id": "CTN", "item_id": None, "quantity": None, "serial": None}


@pytest.mark.parametrize(("value", "kind"), [(5, "list"), ({"a": 1}, "list")])
def test_a_value_that_is_no_list_is_refused_for_a_list(value, kind):
    with pytest.raises(RecipeError, match="is not a list"):
        coerce(kind, value)


def test_a_computed_default_reads_a_typed_number_as_a_number(folder_copy):
    change(folder_copy, "recipes/inbound-shipment.yaml", '{id: note, label: Note, kind: text, default: ""}',
           '{id: note, label: Note, kind: text, default_expr: "\'next \' ~ (quantity + 1)"}')
    result = shipment(load(folder_copy), values={"quantity": "3"})
    assert json.loads(result["requests"][0]["body"])["Note"] == "next 4"


def test_a_secret_named_variable_is_not_filled(folder_copy):
    change(folder_copy, "environments.yaml", '{key: facility, value: ""}', '{key: apiKey, value: ""}')
    with pytest.raises(RecipeError, match="variables cannot set 'apiKey'"):
        shipment(load(folder_copy), variables={"apiKey": "abc123"})


@pytest.mark.parametrize(("counter", "words"), [
    ("soon", "the counter SHP is the next free number"),
    ("Bearer abcdefgh12345678abcdefgh", "counters: SHP stores a bearer token"),
])
def test_a_counter_no_request_reads_is_still_checked(sample, counter, words):
    with pytest.raises(RecipeError, match=words):
        shipment(sample, counters={"SHP": counter}, values={"shipment_id": "SHP000007"})


def test_a_mapped_payload_proves_the_fields_of_the_item_it_is_compared_with(folder_copy):
    (folder_copy / "examples" / "shipment-standard.yaml").write_text("""\
title: One line of a shipment
source: Made up for this test.
recipe: inbound-shipment
variant: standard
step: create
match: mapped
body_wrapper: Lines
map: {ItemId: item, Quantity: count}
payload: {item: SAMPLE-WIDGET, count: 10}
covers:
  - {variants: [urgent], form: {quantity: ""}, without: [Quantity]}
""")
    folder = load(folder_copy)
    unproven = {variant: [row["path"] for row in
                          shipment(folder, variant=variant)["requests"][0]["proof"]["unproven"]]
                for variant in ("standard", "urgent")}
    assert unproven == {
        "standard": ["ShipmentId", "Priority", "ExpectedAt", "Attributes.Customer"],
        "urgent": ["ShipmentId", "Priority", "ExpectedAt", "Lines[].Quantity", "Attributes.Customer"]}


def test_a_time_with_a_zone_is_shifted_from_utc():
    assert evaluate("'2030-01-01T08:00:00+05:30' | shifted(60)", {}) == {"date": "2030-01-01",
                                                                          "time": "03:30"}


@pytest.mark.parametrize("source", ["'a' is matching('(')", "'2030-01-01T08:00:00' | shifted(10**12)"])
def test_an_expression_that_cannot_run_is_refused_and_named(source):
    with pytest.raises(RecipeError, match="failed"):
        evaluate(source, {})


def test_describe_gives_each_option_with_the_words_to_ask_with(folder_copy):
    """Intent: Claude can ask the person for the values a recipe needs (the captain's tool ask)."""
    change(folder_copy, "recipes/inbound-shipment.yaml", '{id: note, label: Note, kind: text, default: ""}',
           '{id: note, label: Note, kind: select, default: "9", '
           'options: [{value: "9", label: "9 - On hold"}, {value: "0"}]}')
    described = describe(load(folder_copy), "inbound-shipment", "standard", "sandbox-QA", now=NOW)
    note = next(field for field in described["fields"] if field["id"] == "note")
    assert note["options"] == [{"value": "9", "label": "9 - On hold"}, {"value": "0", "label": "0"}]


def test_a_key_the_environment_does_not_hold_is_empty_even_when_a_dict_has_such_a_method(folder_copy):
    """Intent: recipes give the bodies the data creator gives, on environments without test data."""
    change(folder_copy, "recipes/inbound-shipment.yaml", '{id: note, label: Note, kind: text, default: ""}',
           '{id: note, label: Note, kind: text, default_expr: "(env.data[\'items\'] or [])|join(\',\')"}')
    result = shipment(load(folder_copy), environment="sandbox-QA")
    assert "Note" not in json.loads(result["requests"][0]["body"])


def _cartons_with_expiry(folder_copy):
    change(
        folder_copy,
        "recipes/cartons.yaml",
        "      - {id: serial, label: Serial number, kind: text}\n",
        '      - {id: expiry_date, label: Expiry date, kind: date, default: "2031-12-31"}\n'
        '      - {id: packed_at, label: Packed at, kind: text, now: 30}\n'
        '      - {id: note_col, label: Note, kind: text, default_expr: "\'for \' ~ row.item_id"}\n'
        "      - {id: tag_id, label: Tag id, kind: text, new_id: {prefix: TAG, digits: 4}}\n"
        '      - {id: lot, label: Lot, kind: text, default: "LOT-1", required_when: "row.serial"}\n'
        "      - {id: serial, label: Serial number, kind: text}\n",
    )
    change(
        folder_copy,
        "recipes/cartons.yaml",
        "      SerialNumber: ${row.serial}",
        "      ExpiryDate: ${row.expiry_date}\n      PackedAt: ${row.packed_at}\n"
        "      Note: ${row.note_col}\n      TagId: ${row.tag_id}\n"
        "      Lot: ${row.lot}\n      SerialNumber: ${row.serial}",
    )
    return load(folder_copy)


@pytest.mark.parametrize("empty", ["", None])
def test_clearing_an_optional_pre_filled_value_keeps_it_empty(folder_copy, empty):
    """Intent: a deliberately empty optional value stays empty instead of refilling its default."""
    folder = _cartons_with_expiry(folder_copy)
    # Omitting optional pre-filled fields keeps their defaults.
    baseline = build(folder, "cartons", "loose", counters={"CTN": 7, "TAG": 3}, now=NOW)
    assert json.loads(baseline["requests"][0]["body"]) == {
        "CartonId": "CTN00007", "ItemId": "SAMPLE-WIDGET", "Quantity": 1,
        "ExpiryDate": "2031-12-31", "PackedAt": "2030-03-01T08:30:00Z",
        "Note": "for SAMPLE-WIDGET", "TagId": "TAG0003", "Lot": "LOT-1"}
    assert baseline["next_counters"] == {"CTN": 8, "TAG": 4}

    # Clearing optional table columns (default, now, default_expr, new_id) omits them without taking a counter.
    cleared_row = build(
        folder, "cartons", "loose", counters={"CTN": 7, "TAG": 3},
        values={"cartons": [{"expiry_date": empty, "packed_at": empty, "note_col": empty,
                             "tag_id": empty, "lot": empty}]},
        now=NOW,
    )
    assert not cleared_row["blocked"]
    assert json.loads(cleared_row["requests"][0]["body"]) == {
        "CartonId": "CTN00007", "ItemId": "SAMPLE-WIDGET", "Quantity": 1}
    assert cleared_row["next_counters"] == {"CTN": 8}

    # Clearing an optional pre-filled scalar field omits it.
    cleared_scalar = shipment(folder, values={"expected_at": empty})
    assert not cleared_scalar["blocked"]
    assert "ExpectedAt" not in json.loads(cleared_scalar["requests"][0]["body"])

    # Clearing an optional table itself yields zero rows instead of refilling its preset rows.
    for empty_table in (empty, []):
        cleared_table = build(folder, "cartons", "loose", counters={"CTN": 7},
                              values={"cartons": empty_table}, now=NOW)
        assert not cleared_table["blocked"] and cleared_table["requests"] == []


@pytest.mark.parametrize("empty", ["", None])
@pytest.mark.parametrize(("column", "expected_stop"), [
    ("item_id", "Cartons, row 1: give Item (item_id)."),
    ("quantity", "Cartons, row 1: give Quantity (quantity)."),
    ("carton_id", "Cartons, row 1: give Carton id (carton_id)."),
])
def test_clearing_a_required_table_column_stops_the_build_and_names_it(sample, empty, column, expected_stop):
    """Intent: clearing a required pre-filled table column stops the build and names the column."""
    result = build(sample, "cartons", "loose", counters={"CTN": 7},
                   values={"cartons": [{column: empty}]}, now=NOW)
    assert result["blocked"]
    assert texts(result, "stop") == [expected_stop]
    assert [request["body"] for request in result["requests"]] == [None]
    assert result["next_counters"] == {}


def test_clearing_a_conditionally_required_table_column_stops_when_required(folder_copy):
    """Intent: clearing a column with required_when stops the build only when the condition holds."""
    folder = _cartons_with_expiry(folder_copy)
    stopped = build(folder, "cartons", "loose", counters={"CTN": 7, "TAG": 3},
                    values={"cartons": [{"serial": "SN-1", "lot": ""}]}, now=NOW)
    assert stopped["blocked"]
    assert texts(stopped, "stop") == ["Cartons, row 1: give Lot (lot)."]


@pytest.mark.parametrize("empty", ["", None])
def test_clearing_a_required_scalar_setting_or_table_stops_and_names_the_field(folder_copy, empty):
    """Intent: clearing any required field stops the build once and names that field."""
    change(folder_copy, "recipes/inbound-shipment.yaml",
           '  - {id: customer, label: Customer, kind: text, setting: customer_id, default: ""}',
           '  - {id: customer, label: Customer, kind: text, required: true, setting: customer_id, default: ""}')
    change(folder_copy, "recipes/inbound-shipment.yaml",
           '{id: note, label: Note, kind: text, default: ""}',
           '{id: note, label: Note, kind: text, default_expr: "\'exp:\' ~ expected_at"}')
    change(folder_copy, "recipes/cartons.yaml", "    kind: table\n", "    kind: table\n    required: true\n")
    folder = load(folder_copy)

    # Clearing a required setting field emits one stop naming the field, not a duplicate setting stop.
    cleared_setting = shipment(folder, settings={"customer_id": "CUST-9"}, values={"customer": empty})
    assert cleared_setting["blocked"]
    assert texts(cleared_setting, "stop") == ["Give a value for: Customer (customer)."]
    assert [request["body"] for request in cleared_setting["requests"]] == [None, None]

    # Clearing a required scalar sample, default or counter field stops and names it.
    for field_id, label_text in (("item_id", "Item (item_id)"), ("quantity", "Quantity (quantity)"),
                                 ("shipment_id", "Shipment id (shipment_id)")):
        stopped = shipment(folder, settings={"customer_id": "CUST-9"}, values={field_id: empty})
        assert stopped["blocked"]
        assert texts(stopped, "stop") == [f"Give a value for: {label_text}."]
        assert stopped["next_counters"] == {}

    # Clearing an optional field with None or "" feeds "" into another field's default_expr.
    cleared_exp = shipment(folder, settings={"customer_id": "CUST-9"}, values={"expected_at": empty})
    assert not cleared_exp["blocked"]
    body = json.loads(cleared_exp["requests"][0]["body"])
    assert "ExpectedAt" not in body and body["Note"] == "exp:"

    # Clearing a required table stops and names the table field.
    for empty_table in (empty, []):
        cleared_req_table = build(folder, "cartons", "loose", counters={"CTN": 7},
                                  values={"cartons": empty_table}, now=NOW)
        assert cleared_req_table["blocked"]
        assert texts(cleared_req_table, "stop") == ["Give a value for: Cartons (cartons)."]


def test_clearing_a_preset_row_cell_stays_empty_while_omitted_rows_keep_defaults(folder_copy):
    """Intent: recipes without cleared values stay unchanged; cleared cells override defaults."""
    change(folder_copy, "recipes/cartons.yaml", "rows: [{}]", "rows: [{quantity: 5}]")
    folder = _cartons_with_expiry(folder_copy)

    untouched = build(folder, "cartons", "loose", counters={"CTN": 7, "TAG": 3}, now=NOW)
    assert json.loads(untouched["requests"][0]["body"]) == {
        "CartonId": "CTN00007", "ItemId": "SAMPLE-WIDGET", "Quantity": 5,
        "ExpiryDate": "2031-12-31", "PackedAt": "2030-03-01T08:30:00Z",
        "Note": "for SAMPLE-WIDGET", "TagId": "TAG0003", "Lot": "LOT-1"}

    cleared_opt = build(folder, "cartons", "loose", counters={"CTN": 7, "TAG": 3},
                        values={"cartons": [{"quantity": 5, "expiry_date": ""}]}, now=NOW)
    assert not cleared_opt["blocked"]
    assert json.loads(cleared_opt["requests"][0]["body"]) == {
        "CartonId": "CTN00007", "ItemId": "SAMPLE-WIDGET", "Quantity": 5,
        "PackedAt": "2030-03-01T08:30:00Z", "Note": "for SAMPLE-WIDGET",
        "TagId": "TAG0003", "Lot": "LOT-1"}

    cleared_req = build(folder, "cartons", "loose", counters={"CTN": 7, "TAG": 3},
                        values={"cartons": [{"quantity": ""}]}, now=NOW)
    assert cleared_req["blocked"]
    assert texts(cleared_req, "stop") == ["Cartons, row 1: give Quantity (quantity)."]


def test_empty_cells_in_preset_rows_keep_column_defaults(folder_copy):
    """Intent: recipes without cleared values stay byte-for-byte identical, including empty preset cells."""
    change(folder_copy, "recipes/cartons.yaml", "rows: [{}]", 'rows: [{item_id: "", quantity: 5}]')
    folder = load(folder_copy)
    result = build(folder, "cartons", "loose", counters={"CTN": 7}, now=NOW)
    assert not result["blocked"]
    assert json.loads(result["requests"][0]["body"]) == {
        "CartonId": "CTN00007", "ItemId": "SAMPLE-WIDGET", "Quantity": 5}


def test_required_field_with_sample_and_setting_keeps_setting_stop_unless_cleared(folder_copy):
    """Intent: uncleared sample+setting fields keep 0.15.0 stops; clearing stops once naming the field."""
    change(
        folder_copy,
        "recipes/inbound-shipment.yaml",
        "  - {id: item_id, label: Item, kind: text, required: true, sample: item, default: SAMPLE-WIDGET}",
        "  - {id: item_id, label: Item, kind: text, required: true, sample: item, setting: default_item}",
    )
    folder = load(folder_copy)

    uncleared = shipment(folder, environment="sandbox-UAT")
    assert uncleared["blocked"]
    assert texts(uncleared, "stop") == [
        "Give the setting default_item (Item) for sandbox-UAT. Each environment has its own value.",
        "Give a value for: Item (item_id)."]

    cleared = shipment(folder, environment="sandbox-QA", values={"item_id": ""})
    assert cleared["blocked"]
    assert texts(cleared, "stop") == ["Give a value for: Item (item_id)."]


@pytest.mark.parametrize("empty", ["", None])
def test_clearing_a_boolean_field_or_column_omits_optional_and_stops_required(folder_copy, empty):
    """Intent: cleared booleans stay empty instead of becoming false, while omitted or false stay false."""
    change(
        folder_copy,
        "recipes/inbound-shipment.yaml",
        '  - {id: note, label: Note, kind: text, default: ""}',
        "  - {id: rush, label: Rush, kind: boolean, default: true}\n"
        "  - {id: confirm, label: Confirm, kind: boolean, required: true, default: true}\n"
        "  - {id: extra, label: Extra, kind: boolean}\n"
        '  - {id: note, label: Note, kind: text, default: ""}',
    )
    change(
        folder_copy,
        "recipes/inbound-shipment.yaml",
        "      Note: ${note}",
        "      Rush: ${rush}\n      Confirm: ${confirm}\n      Extra: ${extra}\n      Note: ${note}",
    )
    change(
        folder_copy,
        "recipes/cartons.yaml",
        "      - {id: serial, label: Serial number, kind: text}\n",
        "      - {id: fragile, label: Fragile, kind: boolean, default: true}\n"
        "      - {id: sealed, label: Sealed, kind: boolean, required: true, default: true}\n"
        "      - {id: serial, label: Serial number, kind: text}\n",
    )
    change(
        folder_copy,
        "recipes/cartons.yaml",
        "      SerialNumber: ${row.serial}",
        "      Fragile: ${row.fragile}\n      Sealed: ${row.sealed}\n      SerialNumber: ${row.serial}",
    )
    folder = load(folder_copy)

    # Omitted booleans keep 0.15.0 defaults (including None -> false in build, None in describe).
    described = {f["id"]: f for f in describe(folder, "inbound-shipment", "standard", now=NOW)["fields"]}
    assert described["extra"]["default"] is None
    defaulted = json.loads(shipment(folder)["requests"][0]["body"])
    assert (defaulted["Rush"], defaulted["Confirm"], defaulted["Extra"]) == (True, True, False)

    # Explicit false stays false and satisfies required booleans.
    as_false = shipment(folder, values={"rush": False, "confirm": False})
    assert not as_false["blocked"]
    body_false = json.loads(as_false["requests"][0]["body"])
    assert (body_false["Rush"], body_false["Confirm"]) == (False, False)

    # Clearing an optional boolean omits it; clearing a required boolean stops and names it.
    cleared_opt = shipment(folder, values={"rush": empty})
    assert not cleared_opt["blocked"]
    assert "Rush" not in json.loads(cleared_opt["requests"][0]["body"])

    cleared_req = shipment(folder, values={"confirm": empty})
    assert cleared_req["blocked"]
    assert texts(cleared_req, "stop") == ["Give a value for: Confirm (confirm)."]

    # Same behavior for boolean table columns.
    col_false = build(folder, "cartons", "loose", counters={"CTN": 7},
                      values={"cartons": [{"fragile": False, "sealed": False}]}, now=NOW)
    assert not col_false["blocked"]
    assert json.loads(col_false["requests"][0]["body"])["Fragile"] is False
    assert json.loads(col_false["requests"][0]["body"])["Sealed"] is False

    col_opt = build(folder, "cartons", "loose", counters={"CTN": 7},
                    values={"cartons": [{"fragile": empty}]}, now=NOW)
    assert not col_opt["blocked"]
    assert "Fragile" not in json.loads(col_opt["requests"][0]["body"])

    col_req = build(folder, "cartons", "loose", counters={"CTN": 7},
                    values={"cartons": [{"sealed": empty}]}, now=NOW)
    assert col_req["blocked"]
    assert texts(col_req, "stop") == ["Cartons, row 1: give Sealed (sealed)."]


@pytest.mark.parametrize("empty", ["", None])
def test_cleared_cell_and_cleared_list_read_as_empty_string_in_expressions(folder_copy, empty):
    """Intent: cleared cells and cleared lists do not put 'None' into later expressions."""
    change(
        folder_copy,
        "recipes/cartons.yaml",
        "      - {id: serial, label: Serial number, kind: text}\n",
        '      - {id: lot, label: Lot, kind: text, default: "L1"}\n'
        '      - {id: tag, label: Tag, kind: text, default_expr: "\'LOT \' ~ row.lot"}\n'
        "      - {id: serial, label: Serial number, kind: text}\n",
    )
    change(
        folder_copy,
        "recipes/cartons.yaml",
        "      SerialNumber: ${row.serial}",
        "      Lot: ${row.lot}\n      Tag: ${row.tag}\n      SerialNumber: ${row.serial}",
    )
    change(
        folder_copy,
        "recipes/inbound-shipment.yaml",
        '  - {id: note, label: Note, kind: text, default: ""}',
        '  - {id: tags, label: Tags, kind: list, default: ["A"]}\n'
        '  - {id: note, label: Note, kind: text, default_expr: "\'tags:\' ~ tags"}',
    )
    folder = load(folder_copy)

    row_result = build(folder, "cartons", "loose", counters={"CTN": 7},
                       values={"cartons": [{"lot": empty}]}, now=NOW)
    assert not row_result["blocked"]
    row_body = json.loads(row_result["requests"][0]["body"])
    assert "Lot" not in row_body and row_body["Tag"] == "LOT "

    list_result = shipment(folder, values={"tags": [] if empty is None else empty})
    assert not list_result["blocked"]
    assert json.loads(list_result["requests"][0]["body"])["Note"] == "tags:"


def test_cleared_required_value_returns_field_stop_instead_of_expression_error(folder_copy):
    """Intent: clearing a required value used in arithmetic or comparisons stops and names the field."""
    # Column default_expr, step when, required_when, and a step-less global rule all compute with quantity.
    change(
        folder_copy,
        "recipes/cartons.yaml",
        "      - {id: serial, label: Serial number, kind: text}\n",
        '      - {id: next_qty, label: Next qty, kind: number, default_expr: "row.quantity + 1"}\n'
        '      - {id: lot, label: Lot, kind: text, required_when: "row.quantity > 5"}\n'
        "      - {id: serial, label: Serial number, kind: text}\n",
    )
    change(
        folder_copy,
        "recipes/cartons.yaml",
        "    each: cartons\n",
        '    each: cartons\n    when: "row.quantity > 0"\n',
    )
    change(
        folder_copy,
        "checks.yaml",
        "rules:\n",
        "rules:\n  - {id: first-carton-positive, recipe: [cartons], "
        'when: "cartons[0].quantity <= 0", text: First carton must be positive.}\n',
    )
    change(
        folder_copy,
        "recipes/inbound-shipment.yaml",
        '{id: note, label: Note, kind: text, default: ""}',
        '{id: note, label: Note, kind: text, default_expr: "\'next \' ~ (quantity + 1)"}',
    )
    change(
        folder_copy,
        "recipes/inbound-shipment.yaml",
        "    operation: {method: POST, path: /receiving/api/shipments}\n",
        '    operation: {method: POST, path: /receiving/api/shipments}\n    when: "quantity > 5"\n',
    )
    folder = load(folder_copy)

    # Cleared required table column reports its stop instead of ExpressionError.
    stopped_row = build(folder, "cartons", "loose", counters={"CTN": 7},
                        values={"cartons": [{"quantity": ""}]}, now=NOW)
    assert stopped_row["blocked"]
    assert texts(stopped_row, "stop") == ["Cartons, row 1: give Quantity (quantity)."]

    # Cleared required scalar field reports its stop instead of ExpressionError (even when when: quantity > 5).
    stopped_scalar = shipment(folder, values={"quantity": ""})
    assert stopped_scalar["blocked"]
    assert texts(stopped_scalar, "stop") == ["Give a value for: Quantity (quantity)."]

    # A broken expression when NO required value was cleared still raises RecipeError.
    change(folder_copy, "recipes/cartons.yaml", "row.quantity + 1", "row.quantity + 'bad'")
    with pytest.raises(RecipeError, match="failed"):
        build(load(folder_copy), "cartons", "loose", counters={"CTN": 7},
              values={"cartons": [{"serial": ""}]}, now=NOW)


def test_cleared_required_table_or_indirect_field_always_stops(folder_copy):
    """Intent: any cleared required field or table stops and names the field, regardless of how steps read it."""
    change(folder_copy, "recipes/cartons.yaml", "    kind: table\n", "    kind: table\n    required: true\n")
    change(
        folder_copy,
        "recipes/cartons.yaml",
        "    each: cartons\n",
        '    each: cartons\n    when: "row.quantity > 5"\n',
    )
    folder = load(folder_copy)

    # Required table stops even when step when rejects probe row.
    stopped = build(folder, "cartons", "loose", counters={"CTN": 7}, values={"cartons": []}, now=NOW)
    assert stopped["blocked"]
    assert texts(stopped, "stop") == ["Give a value for: Cartons (cartons)."]

    # Required table stops even when its optional step is turned off.
    change(
        folder_copy,
        "recipes/cartons.yaml",
        '    when: "row.quantity > 5"\n',
        '    when: "row.quantity > 5"\n    optional: {label: Create cartons, default: true}\n',
    )
    stopped_off = build(load(folder_copy), "cartons", "loose", counters={"CTN": 7},
                        values={"cartons": []}, steps={"carton": False}, now=NOW)
    assert stopped_off["blocked"]
    assert texts(stopped_off, "stop") == ["Give a value for: Cartons (cartons)."]

    # Required table read only through a step's derived count still stops when cleared.
    change(
        folder_copy,
        "recipes/cartons.yaml",
        '    each: cartons\n    when: "row.quantity > 5"\n'
        "    optional: {label: Create cartons, default: true}\n"
        "    body:\n      CartonId: ${row.carton_id}\n      ItemId: ${row.item_id}\n"
        "      Quantity: ${row.quantity}\n      SerialNumber: ${row.serial}",
        "    derived:\n      n: {count: cartons}\n    body:\n      Count: ${n}",
    )
    stopped_count = build(load(folder_copy), "cartons", "loose", counters={"CTN": 7},
                          values={"cartons": []}, now=NOW)
    assert stopped_count["blocked"]
    assert texts(stopped_count, "stop") == ["Give a value for: Cartons (cartons)."]

    # Required field read only by another field's text default_expr stops instead of sending "Pack of ".
    change(
        folder_copy,
        "recipes/inbound-shipment.yaml",
        '        - {ItemId: "${item_id}", Quantity: "${quantity}"}',
        '        - {ItemId: "${item_id}"}',
    )
    change(
        folder_copy,
        "recipes/inbound-shipment.yaml",
        '  - {id: note, label: Note, kind: text, default: ""}',
        '  - {id: note, label: Note, kind: text, default_expr: "\'Pack of \' ~ quantity"}',
    )
    stopped_text = shipment(load(folder_copy), values={"quantity": ""})
    assert stopped_text["blocked"]
    assert texts(stopped_text, "stop") == ["Give a value for: Quantity (quantity)."]

    # Required field read only by another field's arithmetic default_expr stops instead of raising.
    change(folder_copy, "recipes/inbound-shipment.yaml", "'Pack of ' ~ quantity", "quantity + 1")
    stopped_math = shipment(load(folder_copy), values={"quantity": ""})
    assert stopped_math["blocked"]
    assert texts(stopped_math, "stop") == ["Give a value for: Quantity (quantity)."]
