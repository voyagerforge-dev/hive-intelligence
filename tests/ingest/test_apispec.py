"""The api handler claims specification files and hands them to hive-apispec."""
import json

import pytest

from hive.apispec.run import RunError
from hive.ingest.apispec import ApiSpecError, run_apispec
from hive.ingest.cli import main
from hive.ingest.handlers.api import ApiHandler
from hive.ingest.jobs import JobStore
from hive.ingest.queues import answer, pending, person_queue, settle
from hive.ingest.registry import Registry
from hive.ingest.routing import decide
from hive.ingest.scan import scan_folder
from tests.ingest import builders as b

OPENAPI = {"openapi": "3.0.3", "info": {"title": "Widgets", "version": "1"}, "paths": {
    "/widgets": {"get": {"responses": {"200": {"description": "ok", "content": {
        "application/json": {"schema": {"$ref": "#/components/schemas/Widget"}}}}}}}},
    "components": {"schemas": {"Widget": {"type": "object"}}}}
POSTMAN = {"info": {"name": "calls", "schema":
                    "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"},
           "item": [{"name": "ping", "request": "https://example.invalid/ping"}]}
JSON_SCHEMA = {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}
ENVIRONMENT = {"_postman_variable_scope": "environment", "values": []}
XSD = ('<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
       '<xs:element name="Order" type="xs:string"/></xs:schema>')
WSDL = ('<definitions xmlns="http://schemas.xmlsoap.org/wsdl/" targetNamespace="urn:x">'
        '<portType name="P"><operation name="Ping"/></portType></definitions>')


@pytest.fixture
def folder(tmp_path):
    root = tmp_path / "in"
    b.write(root / "api.json", json.dumps(OPENAPI))
    b.write(root / "requests" / "calls.json", json.dumps(POSTMAN))
    b.write(root / "parcel.json", json.dumps(JSON_SCHEMA))
    b.write(root / "orders.xsd", XSD)
    b.write(root / "service.wsdl", WSDL)
    b.write(root / "environment.json", json.dumps(ENVIRONMENT))
    b.write(root / "globals", json.dumps({**ENVIRONMENT, "_postman_variable_scope": "globals"}))
    b.write(root / "old.json", json.dumps({"swagger": "2.0"}))
    b.write(root / "sample.xml", "<order><id>1</id></order>")
    b.write(root / "notes.md", "# Notes")
    return root


def entries(store, job):
    return {e["path"]: e for e in store.load(job).entries}


def test_proven_specifications_are_certainly_the_api_handlers(folder, tmp_path):
    store = JobStore(tmp_path / "jobs")
    job = scan_folder(folder, store)["job"]
    found = entries(store, job)
    for name in ("api.json", "requests/calls.json", "parcel.json", "orders.xsd",
                 "service.wsdl", "environment.json"):
        assert (found[name]["state"], found[name]["handler"]) == ("claimed", "api"), name
    assert (found["old.json"]["state"], found["old.json"]["handler"]) == ("unhandled", "catch-all")
    assert found["sample.xml"]["candidates"] == ["xml-schema"]


def test_run_apispec_builds_the_claimed_files_and_nothing_else(folder, tmp_path):
    store = JobStore(tmp_path / "jobs")
    job = scan_folder(folder, store)["job"]
    summary = run_apispec(store, job, tmp_path / "out", "widgets")
    assert (summary["job"], summary["files"], summary["round_trip"]) == (job, 7, "passed")
    assert (summary["operations"], summary["schemas"]) == (3, 3)
    assert summary["skipped_files"] == 0
    environments = sorted(p.name for p in (tmp_path / "out" / "db" / "specs").glob("*.md"))
    assert {"environment.md", "globals.md"} <= set(environments)
    assert summary["candidates_not_built"] == 0
    run = json.loads((tmp_path / "out" / "db" / ".hive-api.run.json").read_text())
    assert sorted(name for name, _ in run["input"]["files"]) == [
        "api.json", "environment.json", "globals", "orders.xsd", "parcel.json",
        "requests/calls.json", "service.wsdl"]


def test_a_file_that_changed_since_the_scan_is_refused(folder, tmp_path):
    store = JobStore(tmp_path / "jobs")
    job = scan_folder(folder, store)["job"]
    b.write(folder / "orders.xsd", XSD.replace("Order", "Other"))
    with pytest.raises(ApiSpecError, match="changed since the scan"):
        run_apispec(store, job, tmp_path / "out", "widgets")
    assert not (tmp_path / "out").exists()


BAD_OPERATION = {"openapi": "3.0.3", "paths": {"/a": {"get": "soon"}}}
BAD_REFERENCE = {"openapi": "3.0.3", "paths": {}, "components": {
    "parameters": {"P": {"$ref": "#/components/parameters/No"}}}}
USES_FRAGMENT = {"openapi": "3.1.0", "paths": {"/b": {"get": {"responses": {"200": {
    "description": "ok", "content": {"application/json": {
        "schema": {"$ref": "common.json#/Thing"}}}}}}}}}


@pytest.mark.parametrize(
    ("files", "failed", "word"),
    [
        ({"bad.json": BAD_OPERATION}, ["bad.json"], "not an object"),
        # `a.json` is also the start of `a.json: b.json`, which is the file at fault
        ({"a.json": OPENAPI, "a.json: b.json": BAD_OPERATION}, ["a.json: b.json"],
         "not an object"),
        ({"one.json": BAD_REFERENCE, "two.json": BAD_REFERENCE}, ["one.json", "two.json"],
         "does not resolve"),
        ({"uses.json": USES_FRAGMENT, "common.json": {"Thing": "text"}}, ["common.json"],
         "must be an object"),
    ],
)
def test_a_file_that_the_run_fails_on_becomes_unhandled(tmp_path, capsys, files, failed, word):
    root = tmp_path / "in"
    for name, content in {"good.json": JSON_SCHEMA, **files}.items():
        b.write(root / name, json.dumps(content))
    if "common.json" in files:
        b.write(root / "hive-ingest-routing.toml",
                '[[pin]]\npath = "common.json"\nhandler = "api"\n')
    store = JobStore(tmp_path / "jobs")
    job = scan_folder(root, store)["job"]
    out = tmp_path / "out"
    command = ["--jobs-dir", str(tmp_path / "jobs"), "apispec", job, "--out", str(out),
               "--product", "widgets"]
    assert main(command) == 1
    assert word in capsys.readouterr().err
    found = entries(store, job)
    for name, entry in found.items():
        if name in failed:
            assert (entry["state"], entry["handler"]) == ("unhandled", "catch-all"), name
            assert entry["decided_by"] == "code", name
            assert entry["reason"].startswith("api extraction failed: ") and word in entry["reason"]
        elif name != "hive-ingest-routing.toml":
            assert (entry["state"], entry["handler"]) == ("claimed", "api"), name
    assert main(["--jobs-dir", str(tmp_path / "jobs"), "coverage", job]) == 0
    assert json.loads(capsys.readouterr().out)["states"]["unhandled"] == len(failed)
    assert main(command) == 1
    assert "scan the folder again" in capsys.readouterr().err
    assert not list(out.rglob("*.md"))


@pytest.mark.parametrize(
    ("name", "content"),
    [("old.json", json.dumps({"swagger": "2.0", "paths": {}})),
     ("old.yaml", "swagger: '2.0'\npaths: {}\n")],
)
def test_a_swagger_file_is_unhandled_at_the_scan_and_holds_nothing_back(tmp_path, name, content):
    root = tmp_path / "in"
    b.write(root / "good.json", json.dumps(JSON_SCHEMA))
    b.write(root / name, content)
    store = JobStore(tmp_path / "jobs")
    job = scan_folder(root, store)["job"]
    old = entries(store, job)[name]
    assert (old["state"], old["handler"], old["candidates"]) == ("unhandled", "catch-all", [])
    assert old["reason"] == "Swagger 2.0: hive-apispec reads OpenAPI 3 only"
    decide(store, job, b.no_jev)
    assert pending(store, job)["count"] == 0
    (item,) = person_queue(store, job)["items"]
    assert (item["kind"], item["files"]) == ("unhandled-file", [name])
    assert "hive-apispec reads OpenAPI 3 only" in item["why"]
    assert run_apispec(store, job, tmp_path / "out", "widgets")["files"] == 1


class UnsureOfOpenApi(ApiHandler):
    """No handler of the package is unsure of a specification, so this one stands in."""

    certain = ApiHandler.certain - {"openapi"}
    probable = frozenset({"openapi"})


def test_a_failure_stands_over_the_ladder_decision_that_chose_the_api_handler(tmp_path):
    root = tmp_path / "in"
    b.write(root / "good.json", json.dumps(JSON_SCHEMA))
    b.write(root / "bad.json", json.dumps(BAD_OPERATION))
    store = JobStore(tmp_path / "jobs")
    job = scan_folder(root, store, registry=Registry([UnsureOfOpenApi()]))["job"]
    decide(store, job, b.no_jev)
    (waiting,) = pending(store, job)["decisions"]
    assert run_apispec(store, job, tmp_path / "early", "widgets")["candidates_not_built"] == 1
    answer(store, job, [{"id": waiting["id"], "choice": "api", "reason": "it describes an API"}])
    with pytest.raises(RunError, match="not an object"):
        run_apispec(store, job, tmp_path / "out", "widgets")
    failed = entries(store, job)["bad.json"]
    assert (failed["state"], failed["handler"]) == ("unhandled", "catch-all")
    assert failed["decided_by"] == "code" and failed["reason"].startswith("api extraction failed: ")
    decide(store, job, b.no_jev)
    (item,) = person_queue(store, job)["items"]
    assert (item["kind"], item["files"]) == ("unhandled-file", ["bad.json"])
    with pytest.raises(ApiSpecError, match="scan the folder again"):
        run_apispec(store, job, tmp_path / "out", "widgets")
    settle(store, job, item["id"], "exclude", "an old version")
    decide(store, job, b.no_jev)
    assert person_queue(store, job)["count"] == 0
    assert entries(store, job)["bad.json"]["state"] == "excluded"
    assert run_apispec(store, job, tmp_path / "out", "widgets")["files"] == 1


def test_a_key_where_nothing_removes_it_makes_its_file_unhandled(tmp_path, capsys):
    key = "AKIA" + "IOSFODNN7EXAMPLE"  # the access key id that AWS publishes as an example
    root = tmp_path / "in"
    b.write(root / "good.json", json.dumps(JSON_SCHEMA))
    b.write(root / "orders.xsd",
            '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">\n'
            '<xs:complexType name="Order"><xs:sequence>\n'
            f"<!-- {key} -->\n"
            "</xs:sequence></xs:complexType></xs:schema>\n")
    store = JobStore(tmp_path / "jobs")
    job = scan_folder(root, store)["job"]
    command = ["--jobs-dir", str(tmp_path / "jobs"), "apispec", job, "--out",
               str(tmp_path / "out"), "--product", "widgets"]
    assert main(command) == 1
    assert key not in capsys.readouterr().err
    found = entries(store, job)
    assert (found["good.json"]["state"], found["good.json"]["handler"]) == ("claimed", "api")
    failed = found["orders.xsd"]
    assert (failed["state"], failed["handler"]) == ("unhandled", "catch-all")
    assert failed["reason"].startswith("api extraction failed: ")
    assert "stands where nothing removes it, at line 3" in failed["reason"]
    assert key not in failed["reason"]


def test_a_referenced_fragment_is_pinned_to_the_api_handler(tmp_path):
    root = tmp_path / "in"
    spec = {"openapi": "3.1.0", "paths": {"/a": {"get": {"responses": {"200": {
        "description": "ok", "content": {"application/json": {
            "schema": {"$ref": "common.json#/Thing"}}}}}}}}}
    b.write(root / "api.json", json.dumps(spec))
    b.write(root / "common.json", json.dumps({"Thing": {"type": "object"}}))
    store = JobStore(tmp_path / "jobs")
    job = scan_folder(root, store)["job"]
    with pytest.raises(Exception, match="no file 'common.json'"):
        run_apispec(store, job, tmp_path / "out", "widgets")
    b.write(root / "hive-ingest-routing.toml",
            '[[pin]]\npath = "common.json"\nhandler = "api"\n')
    job = scan_folder(root, store)["job"]
    assert run_apispec(store, job, tmp_path / "out", "widgets")["schemas"] == 1


def test_a_job_without_a_specification_is_refused(tmp_path):
    b.write(tmp_path / "in" / "notes.md", "# Notes")
    store = JobStore(tmp_path / "jobs")
    job = scan_folder(tmp_path / "in", store)["job"]
    with pytest.raises(ApiSpecError, match="claimed by the api handler"):
        run_apispec(store, job, tmp_path / "out", "widgets")


def test_the_command_line_builds_a_job(folder, tmp_path, capsys):
    jobs = str(tmp_path / "jobs")
    assert main(["--jobs-dir", jobs, "scan", str(folder)]) == 0
    job = json.loads(capsys.readouterr().out)["job"]
    out = str(tmp_path / "out")
    assert main(["--jobs-dir", jobs, "apispec", job, "--out", out, "--product", "widgets"]) == 0
    assert json.loads(capsys.readouterr().out)["operations"] == 3
    b.write(folder / "orders.xsd", XSD.replace("Order", "Other"))
    assert main(["--jobs-dir", jobs, "apispec", job, "--out", out, "--product", "widgets"]) == 1
    assert "changed since the scan" in capsys.readouterr().err


# Intent, from the request for a corpus store: database cards and manifests go into it.
def test_with_a_store_the_records_are_filed_where_their_ids_resolve(folder, tmp_path, monkeypatch):
    (tmp_path / "store").mkdir()
    monkeypatch.setenv("CORPUS_STORE_DIR", str(tmp_path / "store"))
    store = JobStore(tmp_path / "jobs")
    job = scan_folder(folder, store)["job"]
    run_apispec(store, job, None, "widgets")
    concepts = tmp_path / "store/data/concepts"
    first = json.loads((concepts / "widgets/db/manifest.jsonl").read_text().splitlines()[0])
    assert (concepts / f"{first['id']}.md").is_file()


def test_without_a_store_an_out_folder_is_required(folder, tmp_path):
    store = JobStore(tmp_path / "jobs")
    job = scan_folder(folder, store)["job"]
    with pytest.raises(ApiSpecError, match="--out is required"):
        run_apispec(store, job, None, "widgets")
