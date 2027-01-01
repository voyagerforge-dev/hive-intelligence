import json

import pytest
import yaml

from hive.apispec.cli import main
from hive.apispec.run import FAILURE_RECORD, RUN_RECORD, RunError, build, check

from . import builders as b


def manifest(out):
    return [json.loads(line) for line in (out / "db" / "manifest.jsonl").read_text().splitlines()]


def gaps(out):
    return [json.loads(line) for line in (out / "db" / "gaps.jsonl").read_text().splitlines()]


LEFT_OUT = "<left out: possible credential>"


def published(out):
    """Every record, manifest row and gap row, as the text that a reader gets."""
    return "".join(p.read_text(encoding="utf-8") for p in sorted((out / "db").rglob("*"))
                   if p.is_file())


def record(out, rid, prefix="widgets/api"):
    return (out / rid.removeprefix(f"{prefix}/")).with_name(rid.rsplit("/", 1)[-1] + ".md") \
        .read_text(encoding="utf-8")


@pytest.fixture
def built(tmp_path):
    source = b.folder(tmp_path / "specs")
    out = tmp_path / "api"
    return source, out, build(source, out, "widgets")


def test_every_format_gives_records_and_the_counts_add_up(built):
    _, out, report = built
    rows = manifest(out)
    endpoints = sorted((r["method"], r["path"]) for r in rows if r["kind"] == "endpoint")
    assert endpoints == [
        ("GET", "/health"), ("GET", "/widgets/{id}"), ("GET", "https://widgets.example.invalid/ping"),
        ("GET", "{{baseUrl}}/widgets/:id"), ("POST", "{{baseUrl}}/token"),
        ("PUT", "/widgets/{id}"), ("SOAP", "StockPort/Count"),
    ]
    # OpenAPI 2, JSON Schema 2, XSD 3, WSDL types 3
    assert report.counts["schemas"] == 10
    assert report.counts["callouts"] == 2
    assert report.counts["operations"] == len(endpoints) == 7
    assert report.files == 7 and report.skipped == 2
    assert {r["file"] for r in gaps(out) if r["kind"] == "file"} == {"README.md", "settings.json"}
    assert sum(1 for r in gaps(out) if r["kind"] == "operation") == 7


def test_records_are_dbobject_cards_in_the_db_tier(built):
    _, out, _ = built
    rows = manifest(out)
    assert not list(out.glob("*.md"))
    for row in rows:
        assert row["id"].startswith("widgets/api/db/")
        text = record(out, row["id"])
        head = yaml.safe_load(text.split("---\n")[1])
        assert head["type"] == "dbobject" and head["product"] == "widgets"
    run = json.loads((out / "db" / RUN_RECORD).read_text())
    assert (run["job"], run["outcome"], run["input"]["id_prefix"]) == (
        "api_specifications", "ok", "widgets/api")


def test_an_operation_record_holds_parameters_links_and_the_whole_source(built):
    _, out, _ = built
    row = next(r for r in manifest(out) if r.get("operation_id") == "getWidget")
    text = record(out, row["id"])
    assert "| id | path | yes | string |" in text
    assert "(/card/widgets/api/db/schemas/widgets/Widget)" in text
    assert '"operationId": "getWidget"' in text


def test_an_operation_without_an_id_shows_no_empty_code_span(built):
    _, out, _ = built
    text = (out / "db" / "modules" / "widgets" / "untagged.md").read_text()
    assert "- operationId: (none)" in text
    assert "``" not in text.split("## Operations")[0]  # the endpoint table
    assert "| GET | `/health` |  |  | none |" in text
    row = next(r for r in manifest(out) if r["kind"] == "endpoint" and r["path"] == "/health")
    assert row["operation_id"] == ""


def test_schema_records_hold_fields_cardinality_and_source(built):
    _, out, _ = built
    order = record(out, "widgets/api/db/schemas/orders/OrderType")
    assert "| Line.Quantity | xs:int | yes | 1..1 |" in order
    assert "| Line | complex type | no | 0..unbounded |" in order
    assert "| Pickup | xs:string | no | 1..1 | one of a choice |" in order
    assert '<xs:element name="Number" type="t:Code"/>' in order
    widget = record(out, "widgets/api/db/schemas/widgets/Widget")
    assert "| owner.name | string | no |" in widget


EXAMPLES_PLUGIN = """
from hive.apispec.plugins import Plugin


class Examples(Plugin):
    example_bodies = True


plugin = Examples()
"""


def example_body(path):
    return json.loads(path.read_text().split("## Example body\n\n```json\n")[1].split("\n```")[0])


def test_a_schema_record_has_an_example_body_only_when_a_plug_in_asks(built, tmp_path):
    source, out, _ = built
    widget = out / "db" / "schemas" / "widgets" / "Widget.md"
    assert not any("## Example body" in p.read_text() for p in (out / "db").rglob("*.md"))
    plugin = b.write(tmp_path / "plugin.py", EXAMPLES_PLUGIN)
    build(source, out, "widgets", plugin_path=plugin)
    assert set(example_body(widget)) == {"id", "parts", "default", "owner"}
    assert check(source, out, plugin_path=plugin).counts["operations"] == 7


def test_an_example_body_is_built_when_a_combinator_is_no_list(tmp_path):
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "odd.json", {
        "$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object",
        "properties": {"a": {"oneOf": {"x": 1}}, "b": {"anyOf": "text"}}})
    plugin = b.write(tmp_path / "plugin.py", EXAMPLES_PLUGIN)
    build(source, out, "widgets", plugin_path=plugin)
    assert set(example_body(out / "db" / "schemas" / "odd" / "odd.md")) == {"a", "b"}


def test_the_auth_values_of_a_collection_are_left_out_and_listed(built):
    _, out, report = built
    removed = [r for r in gaps(out) if r["kind"] == "left-out"]
    assert [(r["file"], r["location"], r["reason"]) for r in removed] == [
        ("postman/calls.json", location, "possible credential")
        for location in ("$.auth.bearer[0].value", "$.item[0].item[0].request.header[0].value")]
    assert report.values_left_out == 2
    everything = published(out)
    assert f"Bearer {b.LIVE_TOKEN}" not in everything and "{{trace}}" in everything
    # a collection variable and a body field keep their values, whatever their names
    assert b.LIVE_PASSWORD in everything and b.LIVE_TOKEN in everything


def test_a_secret_of_an_environment_file_is_left_out(tmp_path):
    collection = b.postman()
    collection["item"].append({"name": "Echo", "description": f"Answers {b.VAULT_VALUE}.",
                               "request": "https://widgets.example.invalid/echo"})
    source = tmp_path / "specs"
    b.write(source / "calls.json", collection)
    b.write(source / "test.json", b.environment())
    out = tmp_path / "out"
    report = build(source, out, "widgets")
    assert report.skipped == 0
    everything = published(out)
    assert b.VAULT_VALUE not in everything and f"Answers {LEFT_OUT}." in everything
    environment = (out / "db" / "specs" / "test.md").read_text(encoding="utf-8")
    assert f"Variable `station`, type `secret`, value `{LEFT_OUT}`" in environment
    assert ("Variable `baseUrl`, type `not stated`, "
            "value `https://widgets.example.invalid`") in environment
    assert check(source, out).counts["operations"] == 4
    path = next(p for p in (out / "db" / "modules").rglob("*.md"))
    path.write_text(path.read_text() + f"\n{b.VAULT_VALUE}\n")
    with pytest.raises(RunError, match="holds a key or token of a known format") as failed:
        check(source, out)
    assert b.VAULT_VALUE not in str(failed.value)


def fake(label):
    """An invented credential, built so that no scanner takes this file for one."""
    return f"{label}-" + "F4ke" + "0nlyV4lue"


def plain(label):
    """A documentation value that only the name of its field could make look like a secret."""
    return f"{label}-Password@123"


FILLER = "F4ke0nly" * 8
# Invented keys, each in the format that its issuer publishes.
KNOWN_KEYS = {
    "aws": "AKIA" + "F4KE0NLY" * 2,
    "google": "AIza" + FILLER[:35],
    "github": "ghp_" + FILLER[:36],
    "gitlab": "glpat-" + FILLER[:20],
    "slack": "xoxb-" + "1234567890-" + FILLER[:12],
    "stripe": "sk_live_" + FILLER[:24],
    "jwt": ".".join(["eyJ" + FILLER[:12], FILLER[:12], FILLER[:12]]),
    "private-key": "-----BEGIN " + f"PRIVATE KEY-----\n{FILLER}\n-----END PRIVATE KEY-----",
}


# What each file must lose, and what each must keep.
SECRETS = {
    "environment.json": ("envtype", "envpass", "envtoken", "envclient", "envapikey", "envauth"),
    "calls.json": ("bearer", "basicpass", "apikey", "oauth", "headerauth", "cookie", "keyheader",
                   "textheader", "textcookie", "respcookie", "jar"),
    "login.json": ("paramauth", "paramdefault", "keyparam", "paramcookie", "referred",
                   "refschema", "prose", "codesample", "examplehdr", "setcookie"),
}
KEPT = ("envstation", "variable", "modeheader", "query", "form", "xml", "json", "response",
        "described", "queryparam", "bodypass", "bodyauth", "propdefault", "propexample", "enum",
        "const")
ENVIRONMENT_BASE = "https://envhost.example.invalid:8443/v2"


def secret_environment():
    marked = [("password", "envpass"), ("access_token", "envtoken"),
              ("client_secret", "envclient"), ("apiKey", "envapikey"), ("basicAuth", "envauth")]
    return {"name": "Fake", "_postman_variable_scope": "environment", "values": [
        {"key": "vault", "value": fake("envtype"), "type": "secret"},
        *({"key": key, "value": fake(label)} for key, label in marked),
        {"key": "station", "value": plain("envstation")},
        {"key": "baseUrl", "value": ENVIRONMENT_BASE},
        {"key": "tenant", "value": "acme-prod"}]}


def secret_collection():
    def request(name, **more):
        return {"name": name, "request": {"method": "POST", "url": "{{host}}/" + name, **more}}

    return {
        "info": {"name": "Fake calls", "schema": "https://schema.postman.com/x"},
        "auth": {"type": "bearer", "bearer": [{"key": "token", "value": fake("bearer")}]},
        "variable": [{"key": "client_secret", "value": plain("variable")}],
        "item": [
            request("basic", auth={"type": "basic", "basic": [
                {"key": "password", "value": fake("basicpass")}]}),
            request("key", auth={"type": "apikey", "apikey": [
                {"key": "key", "value": "X-Widget-Key"},
                {"key": "value", "value": fake("apikey")}]}),
            request("oauth", auth={"type": "oauth2", "oauth2": {
                "clientSecret": fake("oauth"), "scope": "read:widgets"}}),
            request("headers", header=[
                {"key": "Authorization", "value": fake("headerauth")},
                {"key": "Cookie", "value": f"sid={fake('cookie')}"},
                {"key": "X-API-Key", "value": fake("keyheader")},
                {"key": "X-Password-Mode", "value": plain("modeheader")}]),
            request("text", header=f"Authorization: Bearer {fake('textheader')}\n"
                                   f"Cookie: sid={fake('textcookie')}"),
            request("fields", url={"raw": "{{host}}/fields?password=" + plain("query"),
                                   "query": [{"key": "password", "value": plain("query")}]},
                    body={"mode": "urlencoded", "urlencoded": [
                        {"key": "password", "value": plain("form")}]}),
            request("raw", body={"mode": "raw", "raw": (
                f"<a><Password>{plain('xml')}</Password></a>\n"
                f'{{"client_secret": "{plain("json")}"}}')}),
            {**request("jar"), "response": [{
                "name": "ok", "code": 200, "body": json.dumps({"access_token": plain("response")}),
                "header": [{"key": "Set-Cookie", "value": f"sid={fake('respcookie')}"}],
                "cookie": [{"name": "sid", "value": fake("jar")}]}]},
        ],
    }


def secret_openapi():
    def parameter(name, place, **more):
        return {"name": name, "in": place, **more}

    return {
        "openapi": "3.1.0",
        "info": {"title": "Fake", "version": "1",
                 "description": f"Send `Authorization: Bearer {fake('prose')}`. "
                                f"A password such as {plain('described')} works.",
                 "x-code-samples": [f"curl -H 'X-API-Key: {fake('codesample')}'"]},
        "paths": {"/login": {"post": {
            "operationId": "login",
            "parameters": [
                parameter("Authorization", "header", example=fake("paramauth"),
                          schema={"type": "string", "default": fake("paramdefault")}),
                parameter("X-Widget-Auth", "header",
                          schema={"type": "string", "examples": [fake("keyparam")]}),
                parameter("flavour", "cookie", example=fake("paramcookie")),
                parameter("X-Api-Key", "header",
                          examples={"one": {"$ref": "#/components/examples/One"}},
                          schema={"$ref": "#/components/schemas/Opaque"}),
                parameter("api_key", "query", example=plain("queryparam"),
                          schema={"type": "string"}),
            ],
            "requestBody": {"content": {"application/json": {
                "schema": {"$ref": "#/components/schemas/Login"},
                "example": {"password": plain("bodypass"), "token": "string",
                            "auth": {"user": plain("bodyauth")},
                            "headers": {"Authorization": fake("examplehdr")}}}}},
            "responses": {"200": {"description": "ok", "headers": {
                "Set-Cookie": {"schema": {"type": "string"}, "example": fake("setcookie")}}}},
        }}},
        "components": {
            "securitySchemes": {"key": {"type": "apiKey", "in": "header",
                                        "name": "X-Widget-Auth"}},
            "examples": {"One": {"summary": "One key", "value": fake("referred")}},
            "schemas": {
                "Opaque": {"type": "string", "example": fake("refschema")},
                "Login": {"type": "object", "properties": {
                    "password": {"type": "string", "default": plain("propdefault"),
                                 "example": plain("propexample"), "enum": [plain("enum")]},
                    "secret": {"type": "string", "const": plain("const")},
                    "PasswordResetDateTime": {"type": "string", "format": "date-time",
                                              "example": "2024-03-01T10:15:00Z"}}},
            },
        },
    }


@pytest.fixture
def secretive(tmp_path):
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "environment.json", secret_environment())
    b.write(source / "calls.json", secret_collection())
    b.write(source / "login.json", secret_openapi())
    return source, out, build(source, out, "widgets")


def test_each_kind_of_secret_is_left_out_and_listed(secretive):
    source, out, report = secretive
    everything = published(out)
    assert [s for labels in SECRETS.values() for s in labels if fake(s) in everything] == []
    left = [r for r in gaps(out) if r["kind"] == "left-out"]
    assert {name: sum(r["file"] == name for r in left) for name in SECRETS} \
        == {name: len(labels) for name, labels in SECRETS.items()}
    assert report.values_left_out == len(left)
    assert check(source, out).counts["operations"] == 9


def test_each_kind_of_plain_or_documentation_value_stays(secretive):
    _, out, _ = secretive
    everything = published(out)
    assert [label for label in KEPT if plain(label) not in everything] == []
    for kept in (ENVIRONMENT_BASE, "acme-prod", "2024-03-01T10:15:00Z", '"token": "string"',
                 '"type": "bearer"', "X-Widget-Key", "read:widgets", "| Authorization | header",
                 "| X-Widget-Auth | header", "| flavour | cookie", "One key"):
        assert kept in everything, kept
    environment = (out / "db" / "specs" / "environment.md").read_text(encoding="utf-8")
    assert f"Variable `station`, type `not stated`, value `{plain('envstation')}`" in environment
    assert f"Variable `vault`, type `secret`, value `{LEFT_OUT}`" in environment


@pytest.mark.parametrize("folder", ["modules", "schemas", "specs"])
def test_check_fails_when_a_value_stands_where_one_was_left_out(secretive, folder):
    source, out, _ = secretive
    marker = f'"{LEFT_OUT}"'
    path = next(p for p in sorted((out / "db" / folder).rglob("*.md")) if marker in p.read_text())
    path.write_text(path.read_text().replace(marker, f'"{fake("restored")}"', 1))
    with pytest.raises(RunError):
        check(source, out)


PLAIN_BASE, PLAIN_TENANT = "https://widgets.example.invalid", "acme-prod"


def plain_environment():
    return {"name": "Plain", "_postman_variable_scope": "environment", "values": [
        {"key": "baseUrl", "value": PLAIN_BASE}, {"key": "tenant", "value": PLAIN_TENANT}]}


def test_a_plain_environment_value_stays_everywhere(tmp_path):
    described = f"Call {PLAIN_BASE} as {PLAIN_TENANT}."
    spec = b.openapi()
    spec["info"]["description"] = described
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "plain.json", plain_environment())
    b.write(source / "widgets.json", spec)
    b.write(source / "calls.json", {
        "info": {"name": "Calls", "schema": "https://schema.postman.com/x",
                 "description": described},
        "item": [{"name": "users", "request": {"url": {"raw": f"{PLAIN_BASE}/users"}}}]})
    report = build(source, out, "widgets")
    assert [r["path"] for r in manifest(out) if r.get("operation_id") == "users"] \
        == [f"{PLAIN_BASE}/users"]
    everything = published(out)
    assert f"Servers: {PLAIN_BASE}" in everything and everything.count(described) >= 2
    environment = (out / "db" / "specs" / "plain.md").read_text(encoding="utf-8")
    assert PLAIN_BASE in environment and PLAIN_TENANT in environment
    assert report.values_left_out == 0
    assert check(source, out).counts["operations"] == report.counts["operations"] == 4


def test_a_service_address_that_an_environment_also_holds_builds(tmp_path):
    address = f"{PLAIN_BASE}/soap"
    service = ('<wsdl:service name="StockService"><wsdl:port name="p" binding="s:StockSoap">'
               f'<soap:address location="{address}"/></wsdl:port></wsdl:service>')
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "plain.json", plain_environment())
    b.write(source / "stock.wsdl",
            b.WSDL.replace('<wsdl:service name="StockService"/>', service))
    build(source, out, "widgets")
    assert f'location="{address}"' in published(out)
    assert check(source, out).counts["operations"] == 1


@pytest.mark.parametrize("kind", sorted(KNOWN_KEYS))
def test_a_key_of_a_known_format_is_left_out_wherever_it_stands(tmp_path, kind):
    key = KNOWN_KEYS[kind]
    spec = b.openapi()
    spec["info"]["description"] = f"Say {key} twice."
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "widgets.json", spec)
    b.write(source / "calls.json", {
        "info": {"name": "Calls", "schema": "https://schema.postman.com/x"},
        "item": [{"name": "geocode", "request": {"url": {
            "raw": f"https://maps.example.invalid/geocode?address=x&key={key}",
            "query": [{"key": "key", "value": key}]}}}]})
    b.write(source / "plain.json", {
        "name": "Plain", "_postman_variable_scope": "environment",
        "values": [{"key": "station", "value": key}]})
    report = build(source, out, "widgets")
    everything = published(out)
    assert key not in everything and json.dumps(key)[1:-1] not in everything
    assert f"Say {LEFT_OUT} twice." in everything
    left = [r for r in gaps(out) if r["kind"] == "left-out"]
    assert {r["file"] for r in left} == {"calls.json", "plain.json", "widgets.json"}
    assert report.values_left_out == len(left) == 4
    assert check(source, out).counts["operations"] == 4


def test_a_key_that_only_its_format_marks_is_left_out_of_a_collection(tmp_path):
    key = KNOWN_KEYS["google"]
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "calls.json", {
        "info": {"name": "Calls", "schema": "https://schema.postman.com/x"},
        "item": [{"name": "geocode", "request": {"url": {
            "raw": f"https://maps.example.invalid/geocode?address=x&key={key}",
            "query": [{"key": "key", "value": key}]}}}]})
    report = build(source, out, "widgets")
    assert key not in published(out) and report.values_left_out == 2


# The access key id that AWS publishes as an example in its documentation.
AWS_EXAMPLE = "AKIA" + "IOSFODNN7EXAMPLE"
ESCAPED_LEFT_OUT = "&lt;left out: possible credential&gt;"


def test_a_published_example_key_in_xsd_documentation_is_left_out_in_place(tmp_path):
    xsd = b.XSD.replace("One order.", f"Sign with {AWS_EXAMPLE}, then send.")
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "orders.xsd", xsd)
    report = build(source, out, "widgets")
    everything = published(out)
    assert AWS_EXAMPLE not in everything
    assert f"Sign with {LEFT_OUT}, then send." in everything
    order = record(out, "widgets/api/db/schemas/orders/OrderType")
    written = xsd[xsd.index("<xs:complexType name"):xsd.index("<xs:simpleType")].rstrip()
    assert written.replace(AWS_EXAMPLE, ESCAPED_LEFT_OUT) in order
    line = next(n for n, text in enumerate(xsd.split("\n"), 1) if AWS_EXAMPLE in text)
    assert [(r["file"], r["location"]) for r in gaps(out) if r["kind"] == "left-out"] \
        == [("orders.xsd", f"line {line}")]
    assert report.values_left_out == 1
    assert check(source, out).counts["operations"] == 0


@pytest.mark.parametrize("kind", sorted(KNOWN_KEYS))
def test_a_known_key_in_xml_documentation_and_values_is_left_out(tmp_path, kind):
    key = KNOWN_KEYS[kind]
    xsd = b.XSD.replace("One order.", f"Use {key} here.") \
        .replace("Orders of widgets.", f"<![CDATA[Sign <all> with {key}]]>") \
        .replace('name="Pickup" type="xs:string"', f'name="Pickup" type="xs:string" default="{key}"') \
        .replace('name="Delivery" type="xs:string"', f"name='Delivery' type='xs:string' fixed='{key}'") \
        .replace('<xs:maxLength value="10"/>', f'<xs:enumeration value="{key}"/>')
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "orders.xsd", xsd)
    b.write(source / "stock.wsdl", b.WSDL.replace("Count one item.", f"Count with {key}."))
    report = build(source, out, "widgets")
    everything = published(out)
    assert key not in everything
    for kept in (f"Use {LEFT_OUT} here.", f"Count with {LEFT_OUT}.",
                 f"> Sign <all> with {LEFT_OUT}", f"<![CDATA[Sign <all> with {LEFT_OUT}]]>",
                 f'default="{ESCAPED_LEFT_OUT}"', f"fixed='{ESCAPED_LEFT_OUT}'",
                 f'<xs:enumeration value="{ESCAPED_LEFT_OUT}"/>', f"default: {LEFT_OUT}",
                 f"fixed: {LEFT_OUT}", f"enumeration: {LEFT_OUT}"):
        assert kept in everything, kept
    left = [r["file"] for r in gaps(out) if r["kind"] == "left-out"]
    assert sorted(left) == ["orders.xsd"] * 5 + ["stock.wsdl"]
    assert report.values_left_out == 6
    assert check(source, out).counts["operations"] == 1


@pytest.mark.parametrize("encoding", ["iso-8859-1", "utf-16"])
def test_an_xml_file_keeps_its_characters_when_a_key_is_left_out(tmp_path, encoding):
    xsd = b.XSD.replace('encoding="UTF-8"', f'encoding="{encoding}"') \
        .replace("One order.", f"Bestellung für Müller: {AWS_EXAMPLE}")
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "orders.xsd", xsd.encode(encoding))
    build(source, out, "widgets")
    assert f"Bestellung für Müller: {LEFT_OUT}" in published(out)
    assert check(source, out).counts["operations"] == 0


def test_known_keys_in_the_text_of_a_plug_in_are_left_out(tmp_path):
    source, out = b.folder(tmp_path / "specs"), tmp_path / "out"
    plugin = b.write(tmp_path / "plugin.py", f"""
from hive.apispec.plugins import ExtraRecord, OperationExtra, Plugin

KEY = "AKIA" + "{AWS_EXAMPLE[4:]}"


class HowTo(Plugin):
    def operation(self, operation, parsed):
        if operation.path == "/health":
            return OperationExtra(lines=["Try it with " + KEY + " first."])

    def records(self, parsed, ids):
        return [ExtraRecord("howto/sign", "howto", "widgets", "Signing with " + KEY,
                            "Use " + KEY + ".", "# Signing\\n\\nSend " + KEY + " along.",
                            tags=["howto"])]


plugin = HowTo()
""")
    report = build(source, out, "widgets", plugin_path=plugin)
    everything = published(out)
    assert AWS_EXAMPLE not in everything
    for kept in (f"Try it with {LEFT_OUT} first.", f"Signing with {LEFT_OUT}",
                 f"Send {LEFT_OUT} along."):
        assert kept in everything, kept
    left = [(r["file"], r["location"]) for r in gaps(out) if r["kind"] == "left-out"
            and r["file"] != "postman/calls.json"]
    assert sorted(left) == [("howto/sign", "body"), ("howto/sign", "description"),
                            ("howto/sign", "title"),
                            ("widgets.yaml", "plug-in lines of GET /health")]
    assert report.values_left_out == len(left) + 2  # and the two of the collection
    assert check(source, out, plugin_path=plugin).counts["operations"] == 7


SERVICE = ('<wsdl:service name="StockService"><wsdl:port name="p" binding="s:StockSoap">'
           f'<soap:address location="https://stock.example.invalid/?key={KNOWN_KEYS["google"]}"/>'
           '</wsdl:port></wsdl:service>')


def line_of(text, word):
    return next(f"line {n}" for n, line in enumerate(text.split("\n"), 1) if word in line)


LONG_KEY = "\n".join(["-----BEGIN PRIVATE KEY-----", *["F4ke0nly" * 8] * 20,
                      "-----END PRIVATE KEY-----"])


@pytest.mark.parametrize("name, content, key, place", [
    ("orders.xsd", b.XSD.replace("Orders of widgets.", LONG_KEY)
     .replace("<xs:sequence>", f"<xs:sequence><!-- {AWS_EXAMPLE} -->", 1),
     AWS_EXAMPLE, "<!-- "),
    ("orders.xsd", b.XSD.replace('name="rush"', f'name="{KNOWN_KEYS["github"]}"'),
     KNOWN_KEYS["github"], 'name="ghp_'),
    ("orders.xsd", b.XSD.replace("<xs:sequence>", f"<xs:sequence><!-- {AWS_EXAMPLE} -->", 1),
     AWS_EXAMPLE, "<!-- "),
    ("stock.wsdl", b.WSDL.replace('<wsdl:service name="StockService"/>', SERVICE),
     KNOWN_KEYS["google"], "soap:address"),
    ("parcel.json", {"$schema": "https://json-schema.org/draft/2020-12/schema",
                     "type": "object", "properties": {AWS_EXAMPLE: {"type": "string"}}},
     AWS_EXAMPLE, f"$.properties.{LEFT_OUT}"),
])
def test_a_known_key_where_nothing_removes_it_fails_the_run_and_names_the_file(
        tmp_path, name, content, key, place):
    source = tmp_path / "specs"
    b.write(source / name, content)
    b.write(source / "widgets.json", b.openapi())
    with pytest.raises(RunError, match="stands where nothing removes it") as failed:
        build(source, tmp_path / "out", "widgets")
    if isinstance(content, str):
        place = line_of(content, place)
    named = failed.value.by_file([name, "widgets.json"])
    assert list(named) == [name] and named[name] == failed.value.problems
    assert all(problem.endswith(f", at {place}") for problem in named[name])
    assert key not in str(failed.value)
    assert not list((tmp_path / "out" / "db").rglob("*.md"))


def test_the_text_after_a_cut_private_key_stays(tmp_path):
    key = "-----BEGIN " + f"PRIVATE KEY-----\n{FILLER}\n{FILLER}"
    spec = b.openapi()
    spec["info"]["description"] = f"{key}\nThen send the order"
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "widgets.json", spec)
    build(source, out, "widgets")
    everything = published(out)
    assert FILLER not in everything and "Then send the order" in everything


def test_text_that_names_a_private_key_block_without_a_key_stays(tmp_path):
    described = "A key file starts with -----BEGIN PRIVATE KEY----- and is sent once."
    spec = b.openapi()
    spec["info"]["description"] = described
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "widgets.json", spec)
    b.write(source / "orders.xsd", b.XSD.replace("One order.", described))
    report = build(source, out, "widgets")
    assert published(out).count(described) >= 2 and report.values_left_out == 0
    assert check(source, out).counts["operations"] == 3


# An invented token with no known format, and an invented password.
BARE_TOKEN = "q7ZxVj2KwPm9" + "LrNtBcYhGfDsA4"
BARE_PASSWORD = "Wq7#" + "vTn4pLz"


def test_a_copy_of_a_value_left_out_of_an_auth_block_is_masked_everywhere(tmp_path):
    spec = b.openapi()
    spec["info"]["description"] = f"Say {BARE_TOKEN} twice."
    spec["components"]["schemas"]["Widget"]["properties"]["id"]["example"] = BARE_TOKEN
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "widgets.json", spec)
    b.write(source / "calls.json", {
        "info": {"name": "Calls", "schema": "https://schema.postman.com/x"},
        "auth": {"type": "basic", "basic": [{"key": "username", "value": "sandbox.robot7"},
                                            {"key": "password", "value": BARE_TOKEN}]},
        "variable": [{"key": "station", "value": BARE_TOKEN}],
        "item": [{"name": "ping", "description": "Ask sandbox.robot7.",
                  "request": "https://widgets.example.invalid/ping"}]})
    report = build(source, out, "widgets")
    everything = published(out)
    assert BARE_TOKEN not in everything and "Say [masked] twice." in everything
    # A user name is left out of its auth block, and stays where text names it.
    assert "Ask sandbox.robot7." in everything
    copies = [r for r in gaps(out) if r.get("detector") == "copy of a secret value"]
    assert {(r["file"], r["location"]) for r in copies} == {
        ("widgets.json", "$.info.description"),
        ("widgets.json", "$.components.schemas.Widget.properties.id.example"),
        ("calls.json", "$.variable[0].value")}
    assert report.left_out_by_detector["copy of a secret value"] == len(copies)
    assert check(source, out).counts["operations"] == 4


def secret_text():
    """A specification, a collection and an XSD file that hold secrets inside their text, beside
    documentation that only looks like it."""
    spec = b.openapi()
    spec["info"]["description"] = (
        f"Sandbox login: robot / {BARE_PASSWORD}\n\nA password such as Password@123 works.")
    properties = spec["components"]["schemas"]["Widget"]["properties"]
    properties["id"] = {"type": "string", "description": "The api token of the caller.",
                        "example": "k9" + BARE_TOKEN, "default": BARE_PASSWORD + "-default"}
    collection = {
        "info": {"name": "Calls", "schema": "https://schema.postman.com/x"},
        "variable": [{"key": "client_secret", "value": "m4" + BARE_TOKEN}],
        "item": [{"name": "ping", "request": {
            "method": "POST",
            "url": {"raw": "https://robot:Zk8#mQ2wRt@widgets.example.invalid/ping?pin=4"},
            "header": [{"key": "X-Auth-Token", "value": "n5" + BARE_TOKEN},
                       {"key": "X-Password-Mode", "value": "Password@123"}],
            "body": {"mode": "raw", "raw": '{"password": "Password@123", "note": "kept"}'}},
            "event": [{"listen": "test", "script": {"exec": [
                "var password = 'Hj3!pLq9Zx';", "pm.test('ok');"]}}]}]}
    xsd = b.XSD.replace("One order.", f"The admin password is {BARE_PASSWORD}1.")
    return spec, collection, xsd


def test_a_secret_inside_the_text_of_an_api_source_is_masked_and_listed(tmp_path):
    spec, collection, xsd = secret_text()
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "widgets.json", spec)
    b.write(source / "calls.json", collection)
    b.write(source / "orders.xsd", xsd)
    report = build(source, out, "widgets")
    everything = published(out)
    for gone in (f"robot / {BARE_PASSWORD}\n", "m4" + BARE_TOKEN, "n5" + BARE_TOKEN, "Zk8#mQ2wRt",
                 "Hj3!pLq9Zx", BARE_PASSWORD + "1"):
        assert gone not in everything, gone
    for kept in ("Sandbox login: robot / [masked]", "https://robot:[masked]@widgets.example.invalid",
                 "The admin password is [masked].", "var password = '[masked]';",
                 "Password@123", "k9" + BARE_TOKEN, BARE_PASSWORD + "-default",
                 "X-Auth-Token", "client_secret"):
        assert kept in everything, kept
    masked = [r for r in gaps(out) if r["kind"] == "left-out"]
    assert masked
    for row in masked:
        assert set(row) == {"kind", "file", "location", "gap", "reason", "state", "actor",
                            "label", "detector"}
        assert row["state"] == "left out" and row["actor"] == "code"
        assert row["label"] and row["detector"] and row["location"]
    listed = (out / "db" / "gaps.jsonl").read_text(encoding="utf-8")
    for value in (BARE_PASSWORD, BARE_TOKEN, "Zk8#mQ2wRt", "Hj3!pLq9Zx"):
        assert value not in listed
    assert report.values_left_out == len(masked) == sum(report.left_out_by_detector.values())
    assert check(source, out).counts["operations"] == report.counts["operations"]


def test_the_text_of_a_plug_in_is_masked(tmp_path):
    source, out = b.folder(tmp_path / "specs"), tmp_path / "out"
    plugin = b.write(tmp_path / "plugin.py", f"""
from hive.apispec.plugins import ExtraRecord, Plugin


class HowTo(Plugin):
    def records(self, parsed, ids):
        return [ExtraRecord("howto/sign", "howto", "widgets", "Signing", "Sign in.",
                            "# Signing\\n\\nLogin: robot / {BARE_PASSWORD}")]


plugin = HowTo()
""")
    build(source, out, "widgets", plugin_path=plugin)
    everything = published(out)
    assert BARE_PASSWORD not in everything and "Login: robot / [masked]" in everything
    assert [(r["location"], r["detector"]) for r in gaps(out) if r.get("file") == "howto/sign"] \
        == [("body", "login note")]


def test_a_setting_that_only_describes_an_auth_method_is_not_a_credential(tmp_path):
    described = "Every call is signed with HMAC-SHA256 and sent to https://example.invalid/back."
    public = {
        "oauth1": {"signatureMethod": "HMAC-SHA256", "version": "1.0-rev2",
                   "callback": "https://example.invalid/back", "realm": "widgets-realm-1"},
        "edgegrid": {"baseURL": "https://edge-1.example.invalid", "headersToSign": "x-trace-1"},
        "ntlm": {"domain": "corp-domain-1", "workstation": "desk-ws-01"},
        "jwt": {"queryParamKey": "jwt-param-1"},
    }
    items = []
    for method, settings in public.items():
        listed = [{"key": k, "value": v, "type": "string"} for k, v in settings.items()]
        listed.append({"key": "password", "value": fake(method), "type": "string"})
        keyed = {**settings, "password": fake(method + "-keyed")}
        for form, written in (("listed", listed), ("keyed", keyed)):
            items.append({"name": f"{method} {form}", "request": {
                "method": "GET", "url": "{{host}}/" + method,
                "auth": {"type": method, method: written}}})
    spec = b.openapi()
    spec["info"]["description"] = described
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "widgets.json", spec)
    b.write(source / "calls.json", {
        "info": {"name": "Calls", "schema": "https://schema.postman.com/x"}, "item": items})
    b.write(source / "orders.xsd", b.XSD.replace(
        '<xs:maxLength value="10"/>', '<xs:enumeration value="HMAC-SHA256"/>'))
    report = build(source, out, "widgets")
    everything = published(out)
    assert described in everything and '<xs:enumeration value="HMAC-SHA256"/>' in everything
    for settings in public.values():
        for value in settings.values():
            assert f'"{value}"' in everything, value
    assert not any(fake(m) in everything or fake(m + "-keyed") in everything for m in public)
    assert report.values_left_out == len(items)
    assert check(source, out).counts["operations"] == 11


def test_a_broken_yaml_file_is_reported_without_its_text(tmp_path):
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "broken.yaml", f"openapi: 3.1.0\npassword: '{fake('bodypass')}\n")
    with pytest.raises(RunError, match="invalid YAML: .* at line") as failed:
        build(source, out, "widgets")
    assert fake("bodypass") not in str(failed.value)
    assert fake("bodypass") not in published(out)


def test_a_code_block_line_that_looks_like_an_anchor_starts_no_operation(tmp_path):
    page = '<div>\n<a id="top"></a>\n</div>\n' + "words and more words\n" * 60
    items = [{"name": f"page {n}", "request": {
        "method": "POST", "url": f"https://widgets.example.invalid/{n}",
        "body": {"mode": "raw", "raw": page}}} for n in range(60)]
    source = tmp_path / "specs"
    for name, count in (("small", 1), ("large", 60)):
        b.write(source / f"{name}.json", {
            "info": {"name": name, "schema": "https://schema.postman.com/x"},
            "item": items[:count]})
    out = tmp_path / "out"
    assert build(source, out, "widgets").counts["operations"] == 61
    rows = [r for r in manifest(out) if r["kind"] == "endpoint"]
    assert len({r["id"] for r in rows if r["module"] == "large"}) > 1  # the module was split
    for row in rows:
        assert f'<a id="{row["anchor"]}"></a>\n### POST {row["path"]}\n' in record(out, row["id"])
    assert check(source, out).counts["operations"] == 61


def soap_methods(out):
    return {r["file"]: r["method"] for r in manifest(out) if r["kind"] == "endpoint"}


def test_two_copies_of_a_wsdl_in_one_folder_are_both_read(tmp_path):
    source, out = tmp_path / "specs", tmp_path / "out"
    unbound = b.WSDL[:b.WSDL.index("  <wsdl:binding")] + "</wsdl:definitions>\n"
    b.write(source / "v1" / "stock.wsdl", b.WSDL)
    b.write(source / "v2" / "stock.wsdl", b.WSDL)
    b.write(source / "v3" / "stock.wsdl", unbound)
    assert build(source, out, "widgets").counts["operations"] == 3
    assert soap_methods(out) == {
        "v1/stock.wsdl": "SOAP", "v2/stock.wsdl": "SOAP", "v3/stock.wsdl": "WSDL"}
    assert check(source, out).counts["operations"] == 3


def definitions(body):
    return ('<w:definitions xmlns:w="http://schemas.xmlsoap.org/wsdl/" '
            'xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/" '
            'xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:s="urn:example:stock" '
            f'targetNamespace="urn:example:stock">{body}</w:definitions>')


def imports(location):
    return f'<w:import namespace="urn:example:stock" location="{location}"/>'


def test_wsdl_names_resolve_through_the_imports_of_their_own_version(tmp_path):
    source, out = tmp_path / "specs", tmp_path / "out"
    for version, kind in (("v1", "xs:string"), ("v2", "xs:int")):
        b.write(source / version / "messages.wsdl", definitions(
            f'<w:message name="In"><w:part name="body" type="{kind}"/></w:message>'))
        b.write(source / version / "port.wsdl", definitions(
            imports("messages.wsdl") + '<w:portType name="StockPort"><w:operation name="Count">'
            '<w:input message="s:In"/></w:operation></w:portType>'))
    b.write(source / "v1" / "service.wsdl", definitions(
        imports("port.wsdl") + '<w:binding name="StockSoap" type="s:StockPort">'
        '<w:operation name="Count"><soap:operation soapAction="urn:Count"/></w:operation>'
        '</w:binding>'))
    assert build(source, out, "widgets").counts["operations"] == 2
    assert soap_methods(out) == {"v1/port.wsdl": "SOAP", "v2/port.wsdl": "WSDL"}
    kinds = {r["file"]: record(out, r["id"]) for r in manifest(out) if r["kind"] == "endpoint"}
    assert "xs:string" in kinds["v1/port.wsdl"] and "xs:int" not in kinds["v1/port.wsdl"]
    assert "xs:int" in kinds["v2/port.wsdl"] and "xs:string" not in kinds["v2/port.wsdl"]
    assert check(source, out).counts["operations"] == 2


def schema_text(body):
    return ('<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
            f'{body}<xs:complexType name="Own"/></xs:schema>')


@pytest.mark.parametrize(
    ("name", "content", "location"),
    [
        ("main.xsd", schema_text('<xs:include schemaLocation="common-types.xsd"/>'),
         "common-types.xsd"),
        ("main.xsd", schema_text('<xs:include schemaLocation="../../outside.xsd"/>'),
         "../../outside.xsd"),
        ("main.xsd", schema_text('<xs:import namespace="urn:example:other" '
                                 'schemaLocation="http://other.example.invalid/a.xsd"/>'),
         "http://other.example.invalid/a.xsd"),
        ("main.xsd", schema_text('<xs:redefine schemaLocation="base.xsd"/>'), "base.xsd"),
        ("service.wsdl", definitions(imports("interface.wsdl")), "interface.wsdl"),
        ("service.wsdl", definitions(
            '<w:types><xs:schema><xs:include schemaLocation="types.xsd"/></xs:schema></w:types>'),
         "types.xsd"),
    ],
)
def test_an_include_or_import_that_leaves_the_input_fails_the_run(tmp_path, name, content,
                                                                  location):
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "health.json", {"openapi": "3.0.3", "paths": {"/health": {"get": {}}}})
    b.write(source / name, content)
    with pytest.raises(RunError) as failed:
        build(source, out, "widgets")
    assert failed.value.reason == "unparsed"
    [problem] = failed.value.by_file([name])[name]
    assert repr(location) in problem
    assert not (out / "db" / "manifest.jsonl").exists()


def test_includes_inside_the_input_and_built_in_namespaces_are_read(tmp_path):
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "main" / "main.xsd", schema_text(
        '<xs:include schemaLocation="../shared/common%20types.xsd"/>'
        '<xs:import namespace="http://www.w3.org/XML/1998/namespace" '
        'schemaLocation="http://www.w3.org/2001/xml.xsd"/>'
        '<xs:import namespace="urn:example:elsewhere"/>'))
    b.write(source / "shared" / "common types.xsd", schema_text("").replace("Own", "Common"))
    assert build(source, out, "widgets").counts["schemas"] == 2


def test_a_second_run_replaces_the_records_and_check_passes(built):
    source, out, first = built
    (source / "orders.xsd").unlink()
    second = build(source, out, "widgets")
    assert second.counts["schemas"] == first.counts["schemas"] - 3
    assert not (out / "db" / "schemas" / "orders").exists()
    assert check(source, out).counts["operations"] == 7
    assert [p.name for p in out.iterdir()] == ["db"]


@pytest.mark.parametrize(
    ("name", "content", "word"),
    [
        ("broken.json", '{"openapi": "3.0.0",', "invalid JSON"),
        ("broken.yaml", "openapi: [", "invalid YAML"),
        ("old.json", {"swagger": "2.0", "paths": {}}, "Swagger"),
        ("odd.json", {"openapi": "3.0.0", "paths": {"/a": {"GET": {}}}}, "unknown path item key"),
        ("op.json", {"openapi": "3.0.0", "paths": {"/a": {"get": "soon"}}}, "not an object"),
        ("ref.json", {"openapi": "3.0.0", "paths": {"/a": {"get": {"responses": {"200": {
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/No"}}}}}}}}},
         "does not resolve"),
        ("schema.json", {"openapi": "3.0.0", "components": {"schemas": {"A": "text"}}},
         "must be an object"),
        ("twice.json", '{"openapi": "3.0.0", "paths": {"/a": {}, "/a": {}}}', "occurs twice"),
        ("bad.xsd", ('<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
                     '<xs:element name="A" type="Missing"/></xs:schema>'), "not declared"),
        ("dtd.xsd", '<!DOCTYPE s [<!ENTITY a "b">]><s/>', "DOCTYPE"),
        ("item.json", {"info": {"schema": "https://schema.postman.com/x"},
                       "item": [{"name": "nothing"}]}, "neither a request nor a folder"),
    ],
)
def test_an_unparsed_item_fails_the_run_and_keeps_the_previous_records(built, name, content, word):
    source, out, _ = built
    before = (out / "db" / "manifest.jsonl").read_bytes()
    published = (out / "db" / RUN_RECORD).read_bytes()
    b.write(source / name, content)
    with pytest.raises(RunError, match=word) as failed:
        build(source, out, "widgets")
    assert failed.value.reason == "unparsed"
    assert (out / "db" / "manifest.jsonl").read_bytes() == before
    run = json.loads((out / "db" / FAILURE_RECORD).read_text())
    assert run["outcome"] == "failed" and run["failures"] == {"unparsed": 1}
    assert (out / "db" / RUN_RECORD).read_bytes() == published
    assert [p.name for p in out.iterdir()] == ["db"]


def uses(ref):
    return {"openapi": "3.1.0", "paths": {"/b": {"get": {"responses": {"200": {
        "description": "ok",
        "content": {"application/json": {"schema": {"$ref": ref}}}}}}}}}


def calls(item):
    return {"info": {"name": "calls", "schema": "https://schema.postman.com/x"}, "item": item}


def names(folder):
    return [p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()]


XS = '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">{}</xs:schema>'
UNUSED_REF = {"openapi": "3.0.0",
              "components": {"parameters": {"P": {"$ref": "#/components/parameters/No"}}}}
DIALECT = "https://json-schema.org/draft/2020-12/schema"


@pytest.mark.parametrize(
    ("files", "at_fault"),
    [
        ({"broken.yaml": "openapi: ["}, {"broken.yaml"}),
        ({"op.json": {"openapi": "3.0.0", "paths": {"/a": {"get": "soon"}}}}, {"op.json"}),
        ({"shape.json": {"openapi": "3.0.0", "paths": "none"}}, {"shape.json"}),
        ({"set.json": {"openapi": "3.0.0", "components": {"schemas": "none"}}}, {"set.json"}),
        ({"one.json": UNUSED_REF, "two.json": UNUSED_REF}, {"one.json", "two.json"}),
        ({"uses.json": uses("parts/common.json#/Thing"),
          "parts/common.json": {"Thing": "text"}}, {"parts/common.json"}),
        ({"nested/type.xsd": XS.format('<xs:element name="A" type="Missing"/>')},
         {"nested/type.xsd"}),
        ({"nameless.xsd": XS.format("<xs:element/>")}, {"nameless.xsd"}),
        ({"message.wsdl": b.WSDL.replace('message="s:No"', 'message="s:Gone"')},
         {"message.wsdl"}),
        ({"types.wsdl": b.WSDL.replace('<xs:element name="Answer"', "<xs:element")},
         {"types.wsdl"}),
        ({"request.json": calls([{"name": "x", "request": 5}])}, {"request.json"}),
        ({"entry.json": calls([{"name": "nothing"}])}, {"entry.json"}),
        ({"items.json": calls("none")}, {"items.json"}),
        ({"listed.json": {"$schema": DIALECT, "definitions": [{"type": "string"}]}},
         {"listed.json"}),
        ({"number.json": {"$schema": DIALECT, "$defs": 5}}, {"number.json"}),
        ({"member.json": {"$schema": DIALECT, "allOf": True}}, {"member.json"}),
        ({"uses.json": uses("parts/common.json#/Thing"),
          "parts/common.json": {"Thing": {"required": [["a"]]}}}, {"parts/common.json"}),
        ({"refers.json": {"$schema": DIALECT, "$ref": "failed.json#/components/schemas/0"},
          "failed.json": {"openapi": "3.0.0", "components": {"schemas": [{"type": "string"}]}}},
         {"failed.json"}),
        ({"link.json": {"$schema": DIALECT, "properties": {"x": {"$ref": "http://[#/a"}}}},
         {"link.json"}),
        ({"base.json": {"$schema": DIALECT, "$id": "https://x.example.invalid/s",
                        "properties": {"a": {"$id": "//[x"}}}}, {"base.json"}),
    ],
)
def test_a_failed_build_names_the_files_at_fault(tmp_path, files, at_fault):
    source = tmp_path / "specs"
    for name, content in {"good.yaml": b.openapi(), **files}.items():
        b.write(source / name, content)
    with pytest.raises(RunError) as failed:
        build(source, tmp_path / "out", "widgets")
    assert set(failed.value.by_file(names(source))) == at_fault


NO_URI = [
    ({"$schema": DIALECT, "properties": {"x": {"$ref": "http://[#/a"}}}, "$ref 'http://[#/a'"),
    (uses("http://[#/a"), "$ref 'http://[#/a'"),
    ({"$schema": DIALECT, "$id": "https://x.example.invalid/s",
      "properties": {"a": {"$id": "//[x"}}}, "$id '//[x'"),
]


@pytest.mark.parametrize(("content", "named"), NO_URI)
def test_a_value_that_is_no_uri_is_reported_once_and_by_name(tmp_path, content, named):
    source = tmp_path / "specs"
    b.write(source / "link.json", content)
    with pytest.raises(RunError) as failed:
        build(source, tmp_path / "out", "widgets")
    assert len(failed.value.problems) == 1
    assert failed.value.problems[0].startswith("link.json") and named in failed.value.problems[0]


@pytest.mark.parametrize(("content", "named"), NO_URI)
def test_check_reports_a_source_that_gained_a_value_that_is_no_uri(tmp_path, content, named):
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "link.json", b.json_schema())
    build(source, out, "widgets")
    b.write(source / "link.json", content)
    with pytest.raises(RunError) as failed:
        check(source, out)
    assert any(named in problem for problem in failed.value.problems)


INNER = {"$id": "a.json", "$defs": {"B": {"type": "string"}},
         "properties": {"b": {"$ref": "#/$defs/B"}}}


@pytest.mark.parametrize(
    ("files", "at_fault"),
    [
        ({"root.json": {"$schema": DIALECT, "$defs": {"A": INNER, "B": {"type": "integer"}}}},
         "root.json"),
        ({"name.json": {"$schema": DIALECT, "$defs": {"B": {"type": "integer"}},
                        "properties": {"default": INNER}}}, "name.json"),
        ({"api.json": {"openapi": "3.1.0", "components": {"schemas": {
            "A": INNER, "B": {"type": "integer"}}}}}, "api.json"),
        ({"uses.json": uses("common.json#/A/T"), "common.json": {
            "A": {"$id": "a.json", "T": {"properties": {"b": {"$ref": "#/X"}}}},
            "X": {"type": "integer"}}}, "common.json"),
    ],
)
def test_a_relative_reference_in_an_embedded_resource_is_unparsed(tmp_path, files, at_fault):
    source = tmp_path / "specs"
    for name, content in files.items():
        b.write(source / name, content)
    with pytest.raises(RunError, match="embedded") as failed:
        build(source, tmp_path / "out", "widgets")
    assert failed.value.reason == "unparsed"
    assert at_fault in failed.value.by_file(names(source))


def test_an_anchor_and_an_absolute_uri_name_their_own_resource(tmp_path):
    base = "https://example.invalid/"
    b.write(tmp_path / "specs" / "thing.json", {
        "$schema": DIALECT, "$id": f"{base}thing",
        "properties": {"p": {"$ref": "#found"}},
        "$defs": {
            "A": {"$id": f"{base}a", "$defs": {"x": {"$anchor": "found", "type": "string"}},
                  "properties": {"c": {"$ref": f"{base}c"}}},
            "C": {"$id": f"{base}c", "type": "object"},
            "Y": {"$anchor": "found", "type": "integer"}}})
    out = tmp_path / "out"
    build(tmp_path / "specs", out, "widgets")
    folder = out / "db" / "schemas" / "thing"
    link = "(/card/widgets/api/db/schemas/thing/{})"
    assert f"| p | [Y]{link.format('Y')} |" in (folder / "thing.md").read_text()
    assert f"| c | [C]{link.format('C')} |" in (folder / "A.md").read_text()


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("uses.json", {"openapi": "3.1.0", "paths": {
            **uses("common.json#/Thing")["paths"], "/new": {"get": {"responses": {}}}}}),
        ("common.json", {"Thing": {"type": "string"}}),
    ],
)
def test_a_failed_check_names_the_file_that_changed(tmp_path, name, content):
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "uses.json", uses("common.json#/Thing"))
    b.write(source / "common.json", {"Thing": {"type": "object"}})
    build(source, out, "widgets")
    b.write(source / name, content)
    with pytest.raises(RunError) as failed:
        check(source, out)
    assert set(failed.value.by_file(names(source))) == {name}


def test_a_failed_run_leaves_the_published_records_checkable(tmp_path):
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "calls.json", b.postman())
    good = [("calls.json", None)]
    broken = [*good, ("broken.json", None)]
    b.write(source / "broken.json", '{"openapi": "3.0.0",')
    with pytest.raises(RunError, match="invalid JSON"):
        build(source, out, "widgets", files=broken)
    with pytest.raises(RunError, match="build it first"):
        check(source, out)
    build(source, out, "widgets", files=good)
    assert not (out / "db" / FAILURE_RECORD).exists()
    with pytest.raises(RunError, match="invalid JSON"):
        build(source, out, "widgets", id_prefix="other", files=broken)
    assert check(source, out).counts["operations"] == 3


# Two attributes and two elements whose dotted names end alike. A dot is a legal part of an
# XML name: the Maven POM schema declares such attributes.
DOTTED = XS.format(
    '<xs:complexType name="Link"><xs:sequence>'
    '<xs:element name="old.host" type="xs:string"/>'
    '<xs:element name="new.host"><xs:complexType>'
    '<xs:attribute name="proxy.url" type="xs:string"/>'
    '</xs:complexType></xs:element></xs:sequence>'
    '<xs:attribute name="primary.url" type="xs:string"/>'
    '<xs:attribute name="backup.url" type="xs:string"/></xs:complexType>')


def test_dotted_xml_names_that_end_alike_build_and_check(tmp_path):
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "links.xsd", DOTTED)
    build(source, out, "widgets")
    assert check(source, out).counts["schemas"] == 1
    text = (out / "db" / "schemas" / "links" / "Link.md").read_text()
    for field in ("old.host", "new.host", "new.host.@proxy.url", "@primary.url", "@backup.url"):
        assert f"| {field} |" in text


@pytest.mark.parametrize(
    ("field", "shown"),
    [
        ("@primary.url", "@other.url"),
        ("@backup.url", "@primary.url"),
        ("old.host", "older.host"),
        ("new.host.@proxy.url", "@proxy.url"),
    ],
)
def test_check_finds_a_wrong_dotted_field_and_names_its_file(tmp_path, field, shown):
    source, out = tmp_path / "specs", tmp_path / "out"
    b.write(source / "links.xsd", DOTTED)
    build(source, out, "widgets")
    path = out / "db" / "schemas" / "links" / "Link.md"
    path.write_text(path.read_text().replace(f"| {field} |", f"| {shown} |"))
    with pytest.raises(RunError, match="field table differs") as failed:
        check(source, out)
    assert set(failed.value.by_file(names(source))) == {"links.xsd"}


@pytest.mark.parametrize(
    ("record", "old", "new", "at_fault"),
    [
        ("schemas/widgets/Widget.md", "| id | string", "| ident | string", "widgets.yaml"),
        ("schemas/widgets/Widget.md", '"maxLength": 12', '"maxLength": 13', "widgets.yaml"),
        ("schemas/orders/OrderType.md", "| @rush |", "| @slow |", "orders.xsd"),
        ("schemas/orders/OrderType.md", 'name="rush"', 'name="slow"', "orders.xsd"),
        ("modules/widgets/Widgets.md", "| id | path | yes", "| key | path | yes",
         "widgets.yaml"),
        ("callouts/widgets/widgetRetired.md", '"A widget is retired"', '"A widget is gone"',
         "widgets.yaml"),
    ],
)
def test_check_names_the_file_of_a_record_that_differs(built, record, old, new, at_fault):
    source, out, _ = built
    path = out / "db" / record
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))
    with pytest.raises(RunError) as failed:
        check(source, out)
    assert set(failed.value.by_file(names(source))) == {at_fault}


def test_a_folder_with_no_specification_fails(tmp_path):
    b.write(tmp_path / "specs" / "notes.txt", "nothing here")
    with pytest.raises(RunError, match="no operation, schema or callout"):
        build(tmp_path / "specs", tmp_path / "out", "widgets")


@pytest.mark.parametrize(
    ("change", "word"),
    [
        (lambda s: s.replace('"maxLength": 12', '"maxLength": 13'), "holds its source"),
        (lambda s: s.replace("| id | string", "| ident | string"), "field table lacks"),
    ],
)
def test_check_finds_a_record_that_differs_from_its_source(built, change, word):
    source, out, _ = built
    path = out / "db" / "schemas" / "widgets" / "Widget.md"
    path.write_text(change(path.read_text()))
    with pytest.raises(RunError, match=word):
        check(source, out)


def test_check_finds_a_missing_operation_and_a_changed_source(built):
    source, out, _ = built
    spec = b.openapi()
    spec["paths"]["/new"] = {"get": {"responses": {}}}
    b.write(source / "widgets.yaml", spec)
    with pytest.raises(RunError, match="operation without a record"):
        check(source, out)


def test_the_tool_never_replaces_a_db_directory_it_did_not_write(tmp_path):
    source = b.folder(tmp_path / "specs")
    b.write(tmp_path / "out" / "db" / "tables" / "T.md", "a card of another tool")
    with pytest.raises(RunError, match="did not write"):
        build(source, tmp_path / "out", "widgets")
    assert (tmp_path / "out" / "db" / "tables" / "T.md").exists()


def test_a_db_directory_that_another_tool_fills_during_a_run_is_not_marked_as_ours(tmp_path):
    source = b.folder(tmp_path / "specs")
    card = tmp_path / "out" / "db" / "tables" / "T.md"
    plugin = b.write(tmp_path / "plugin.py", f"""
from pathlib import Path
from hive.apispec.plugins import Plugin


class Late(Plugin):
    def records(self, parsed, ids):
        card = Path({str(card)!r})
        card.parent.mkdir(parents=True, exist_ok=True)
        card.write_text("a card of another tool")
        return []


plugin = Late()
""")
    for _ in range(2):
        with pytest.raises(RunError, match="did not write"):
            build(source, tmp_path / "out", "widgets", plugin_path=plugin)
        assert card.exists() and not (tmp_path / "out" / "db" / RUN_RECORD).exists()


@pytest.mark.parametrize(
    ("src", "out", "word"),
    [("", "out", "--src is empty"), ("specs", "  ", "--out is empty"),
     ("nowhere", "out", "existing folder"), ("specs", "specs/out", "inside each other")],
)
def test_unset_or_wrong_paths_are_refused(tmp_path, monkeypatch, src, out, word):
    b.folder(tmp_path / "specs")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(RunError, match=word):
        build(src, out, "widgets")


def test_the_command_line_builds_and_checks(tmp_path, capsys):
    source = b.folder(tmp_path / "specs")
    out = tmp_path / "out"
    assert main(["build", "--src", str(source), "--out", str(out), "--product", "widgets"]) == 0
    assert json.loads(capsys.readouterr().out)["round_trip"] == "passed"
    assert main(["check", "--src", str(source), "--out", str(out)]) == 0
    capsys.readouterr()
    b.write(source / "broken.json", "{")
    assert main(["build", "--src", str(source), "--out", str(out), "--product", "widgets"]) == 1
    assert "broken.json" in capsys.readouterr().err


# Intent, from the request for a corpus store: database cards and manifests go into it.
def test_with_a_store_build_needs_no_out_folder(tmp_path, monkeypatch, capsys):
    (tmp_path / "store").mkdir()
    monkeypatch.setenv("CORPUS_STORE_DIR", str(tmp_path / "store"))
    source = b.folder(tmp_path / "specs")
    assert main(["build", "--src", str(source), "--product", "widgets"]) == 0
    concepts = tmp_path / "store/data/concepts"
    first = manifest(concepts / "widgets")[0]
    assert (concepts / f"{first['id']}.md").is_file()
    assert main(["build", "--src", str(source), "--product", "widgets",
                 "--out", str(tmp_path / "corpus")]) == 1
    assert "CORPUS_STORE_DIR" in capsys.readouterr().err
    assert not (tmp_path / "corpus").exists()
