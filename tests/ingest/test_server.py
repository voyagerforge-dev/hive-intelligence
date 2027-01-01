"""The MCP server, driven the way a Claude Code session drives it: a stdio subprocess."""
import json
import sys
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from hive.ingest.cli import main
from tests.ingest import builders as b
from tests.ingest import pictures as p
from tests.ingest import visiobuild as v
from tests.ingest.doclingjson import Doc
from tests.ingest.fake_docling import FakeServe, serving


def drive(jobs, calls, *options):
    async def run():
        server = StdioServerParameters(
            command=sys.executable,
            args=["-m", "hive.ingest.cli", "--jobs-dir", str(jobs), *options, "serve"])
        async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            tools = sorted(t.name for t in (await session.list_tools()).tools)
            results = []
            for name, arguments in calls:
                if callable(arguments):
                    arguments = arguments(results)
                result = await session.call_tool(name, arguments)
                text = result.content[0].text
                results.append(text if result.is_error else json.loads(text))
            return tools, results

    return anyio.run(run)


def test_scan_folder_and_coverage_over_stdio(tmp_path):
    b.office(tmp_path / "in" / "a.docx", "docx")
    b.write(tmp_path / "in" / "b.one", b.ONENOTE)
    tools, (scanned, covered) = drive(tmp_path / "jobs", [
        ("scan_folder", {"path": str(tmp_path / "in")}),
        ("coverage", lambda done: {"job": done[0]["job"]}),
    ])
    assert {"coverage", "run_apispec", "scan_folder"} <= set(tools)
    assert scanned["files"] == 2
    assert scanned["states"] == {"claimed": 1, "ambiguous": 0, "unhandled": 1, "excluded": 0}
    assert covered == scanned


def test_runtime_refusals_reach_the_caller_as_tool_errors():
    """A RuntimeError-based refusal, LadderStopped here, keeps its words for an MCP caller."""
    from functools import partial

    from mcp import Client
    from mcp.server.mcpserver import MCPServer

    from hive.ingest.ladder import LadderStopped
    from hive.ingest.server import _refusals_as_tool_errors

    server = MCPServer("refusals")

    @partial(_refusals_as_tool_errors, server)()
    async def stop() -> dict:
        raise LadderStopped("the ladder stopped at the person queue")

    async def call():
        async with Client(server) as client:
            return await client.call_tool("stop", {})

    result = anyio.run(call)
    assert result.is_error and "stopped at the person queue" in result.content[0].text


def test_refusals_come_back_as_tool_errors(tmp_path):
    _, (relative, empty, unknown) = drive(tmp_path / "jobs", [
        ("scan_folder", {"path": "relative/folder"}),
        ("scan_folder", {"path": ""}),
        ("coverage", {"job": "nope"}),
    ])
    assert "absolute" in relative
    assert "folder path" in empty
    assert "nope" in unknown


def test_the_ladder_over_stdio_without_jev(tmp_path):
    """Code, Claude and the person queue. Nothing here needs Jev, so nothing reaches a network."""
    folder = tmp_path / "in"
    b.write(folder / "fields.csv", "Source Field,Target Field\na,b\n")
    b.excel(folder / "old.xls", None)
    b.write(folder / "setup.csv", "Setting,Value\nPassword,invented-value\n")
    b.write(folder / "c.one", b.ONENOTE)
    job = lambda done: {"job": done[0]["job"]}
    tools, results = drive(tmp_path / "jobs", [
        ("scan_folder", {"path": str(folder)}),
        ("decide", job),
        ("pending_decisions", job),
        ("answer_decisions", lambda done: {"job": done[0]["job"], "answers": [
            {"id": done[2]["decisions"][0]["id"], "choice": "table", "reason": "by its name"}]}),
        ("person_queue", job),
        ("coverage", job),
    ])
    assert tools == [
        "answer_decisions", "coverage", "decide", "extract_diagrams", "extract_documents",
        "extract_sheets", "find_gaps", "list_diagram_elements", "list_elements",
        "pending_changes", "pending_decisions", "pending_pictures", "person_queue",
        "place_record", "plan_splits", "run_apispec", "scan_folder", "transcribe_pictures",
        "verify_cards", "write_changes"]
    _, decided, waiting, answered, queue, covered = results
    assert decided["ladder"]["waiting_for_claude"] == 1
    assert [d["files"] for d in waiting["decisions"]] == [["old.xls"]]
    assert answered["decided"] == 1
    assert queue["kinds"]["unhandled-file"] == 2 and queue["count"] == 2
    assert ["setup.csv"] in [item["files"] for item in queue["items"]]
    assert "invented-value" not in json.dumps(results)
    assert covered["decided_by"] == {
        "code": 3, "pin": 0, "jev": 0, "claude": 1, "person": 0, "nobody": 0}


def test_extraction_over_stdio_uses_the_configured_server(tmp_path):
    fixtures = Path(__file__).parent / "fixtures"
    document = json.loads((fixtures / "widgets.docling.json").read_text(encoding="utf-8"))
    b.write(tmp_path / "in" / "widgets.docx", (fixtures / "widgets.docx").read_bytes())
    with serving(FakeServe(document, pending_polls=0)) as fake:
        tools, (_, extracted, listed) = drive(tmp_path / "jobs", [
            ("scan_folder", {"path": str(tmp_path / "in")}),
            ("extract_documents", lambda done: {"job": done[0]["job"], "namespace": "acme"}),
            ("list_elements", lambda done: {
                "job": done[0]["job"], "state": "left out",
                "document": done[1]["documents"]["listed"][0]["document"]}),
        ], "--docling-url", fake.url)
    assert {"extract_documents", "list_elements"} <= set(tools)
    assert extracted["extracted"] == 1
    assert listed["count"] == 3
    assert len(fake.received) == 1


def drawings(folder):
    """A drawing with an exact edge, and a picture that only the session can read."""
    v.vsdx(folder / "Add Widget.vsdx", [v.page(
        v.shape(1, v.at(1, 5), "Receive widget") + v.shape(2, v.at(4, 5), "Check widget")
        + v.shape(3, v.line((1.5, 5), (3.5, 5))),
        v.glue(3, "Begin", 1) + v.glue(3, "End", 2))])
    b.write(folder / "flow.png", p.image((250, 250, 250), (600, 300)))


def ocr() -> dict:
    doc = Doc()
    for text in ("Order Planner", "Warehouse Broker"):
        doc.text(text)
    return doc.json()


def transcription(picture: str) -> dict:
    return {"id": picture, "kind": "diagram", "reason": "two boxes and an arrow",
            "nodes": [{"id": "a", "label": "Order Planner"},
                      {"id": "b", "label": "Warehouse Broker"}],
            "edges": [{"from": "a", "to": "b"}]}


def test_diagrams_over_stdio(tmp_path):
    drawings(tmp_path / "in")
    job = lambda done: {"job": done[0]["job"]}
    with serving(FakeServe(ocr(), pending_polls=0)) as fake:
        _, results = drive(tmp_path / "jobs", [
            ("scan_folder", {"path": str(tmp_path / "in")}),
            ("extract_diagrams", lambda done: {"job": done[0]["job"], "namespace": "acme"}),
            ("pending_pictures", job),
            ("transcribe_pictures", lambda done: {
                "job": done[0]["job"],
                "pictures": [transcription(done[2]["pictures"][0]["id"])]}),
            ("list_diagram_elements", lambda done: {"job": done[0]["job"], "state": "gap"}),
            ("coverage", job),
        ], "--docling-url", fake.url)
    _, run, waiting, taken, gaps, covered = results
    assert (run["read"], run["pictures"]["waiting"]["transcription"]) == (2, 1)
    assert Path(waiting["pictures"][0]["view"]).is_file()
    assert taken["pictures"][0]["state"] == "waiting for decide"
    assert gaps["count"] == 1
    assert covered["diagrams"]["edges"] == {
        "exact": 1, "geometric": 0, "labels-only": 0, "transcribed": 0}
    assert "base64" not in json.dumps(results)


def test_the_command_line_reads_and_transcribes_diagrams(tmp_path, capsys):
    drawings(tmp_path / "in")
    jobs = ["--jobs-dir", str(tmp_path / "jobs")]

    def run(*args):
        assert main([*jobs, *args]) == 0
        return json.loads(capsys.readouterr().out)

    job = run("scan", str(tmp_path / "in"))["job"]
    assert run("diagrams", job, "--namespace", "acme")["read"] == 2
    (picture,) = run("pictures", job)["pictures"]
    given = b.write(tmp_path / "given.json", json.dumps([transcription(picture["id"])]))
    with serving(FakeServe(ocr(), pending_polls=0)) as fake:
        assert run("--docling-url", fake.url, "transcribe", job, str(given))["transcribed"] == 1
    assert run("diagram-elements", job, "--state", "recorded")["count"] == 3
    given.write_text("not json")
    assert main([*jobs, "transcribe", job, str(given)]) == 1
    assert "given.json" in capsys.readouterr().err


def test_the_command_line_extracts_and_lists(tmp_path, capsys):
    fixtures = Path(__file__).parent / "fixtures"
    document = json.loads((fixtures / "widgets.docling.json").read_text(encoding="utf-8"))
    b.write(tmp_path / "in" / "widgets.docx", (fixtures / "widgets.docx").read_bytes())
    key = b.write(tmp_path / "key", "widget-key\n")
    jobs = ["--jobs-dir", str(tmp_path / "jobs")]

    def run(*args):
        assert main([*jobs, *args]) == 0
        return json.loads(capsys.readouterr().out)

    job = run("scan", str(tmp_path / "in"))["job"]
    with serving(FakeServe(document, pending_polls=0)) as fake:
        server = ["--docling-url", fake.url, "--docling-api-key-file", str(key)]
        done = run(*server, "extract", job, "widgets.docx", "--namespace", "acme")
    assert set(fake.keys) == {"widget-key"}
    name = done["documents"]["listed"][0]["document"]
    assert run("elements", job, name, "--state", "gap")["count"] == 1


@pytest.mark.parametrize(("options", "message"), [
    (["--docling-url", "docling.invalid"], "--docling-url"),
    (["--docling-api-key-file", "/no/such/key"], "--docling-api-key-file"),
])
def test_a_bad_docling_setting_is_refused_by_name(tmp_path, capsys, options, message):
    assert main(["--jobs-dir", str(tmp_path), *options, "extract", "20300101T000000Z-00000000"]) == 1
    assert message in capsys.readouterr().err


def test_run_apispec_over_stdio(tmp_path):
    b.write(tmp_path / "in" / "api.json", '{"openapi": "3.0.0", "paths": {"/a": {"get": {}}}}')
    out = str(tmp_path / "out")
    _, (_, built, relative) = drive(tmp_path / "jobs", [
        ("scan_folder", {"path": str(tmp_path / "in")}),
        ("run_apispec", lambda done: {"job": done[0]["job"], "out": out, "product": "widgets"}),
        ("run_apispec", lambda done: {"job": done[0]["job"], "out": "out", "product": "widgets"}),
    ])
    assert (built["operations"], built["round_trip"]) == (1, "passed")
    assert "absolute" in relative
