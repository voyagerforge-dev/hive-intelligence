"""From the spreadsheets of a job to mapping records and table records, and what the tools say.
All content is invented."""
import io
import json
from pathlib import Path

import pytest
import yaml
from msoffcrypto.format.ooxml import OOXMLFile

from hive.gen.memory import memory_to_record
from hive.gen.systemone import SystemOnePermanent
from hive.ingest import queues
from hive.ingest.cli import main
from hive.ingest.docling import DoclingReader, DoclingServe, LocalDocling
from hive.ingest.document.extract import extract_documents
from hive.ingest.extraction import ExtractError, list_elements
from hive.ingest.jobs import JobStore
from hive.ingest.ladder import LadderStopped
from hive.ingest.routing import decide
from hive.ingest.scan import scan_folder
from hive.ingest.sheets.extract import extract_sheets
from hive.ingest.summary import coverage
from tests.ingest import builders as b
from tests.ingest import secrets as s
from tests.ingest import xlsxbuild as x
from tests.ingest.doclingjson import Doc
from tests.ingest.fake_docling import FakeServe, serving
from tests.ingest.test_bloat import SIGN_OFF, Nouls
from tests.ingest.test_server import drive

MAPPING = "Part Mapping v1.2.xlsx"
SCRIPT = "Run Log.xlsx"
ID = "acme/mapping/part-mapping@v1.2"
PASSWORD = "Wq7!zelPhurb"


def mapping_book(extra: str = "") -> bytes:
    rows = [["Source Field", "Target Field", "Rule"], ["partId", "PartKey", "copy\nas it is"],
            ["weight", "NA", extra or "keep"]]
    return x.package({"Fields": x.worksheet(x.data(rows))})


SCRIPT_BOOK = x.package({"Steps": x.worksheet(x.data(
    [["Step", "Action", "Expected Result"], [1, "Open the widget", "It opens"]]))})


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "jobs")


@pytest.fixture
def folder(tmp_path):
    root = tmp_path / "folder"
    b.write(root / MAPPING, mapping_book())
    b.write(root / SCRIPT, SCRIPT_BOOK)
    b.write(root / "notes.md", "# Notes\n")
    return root


def settled(store, folder) -> str:
    job = scan_folder(folder, store)["job"]
    decide(store, job, b.FakeJev(lambda state: ("table", 0.99)))
    return job


def entries(store, job):
    return {e["path"]: e for e in store.load(job).entries}


def directory(store, job, row) -> Path:
    return store.directory / job / row["directory"]


def by_path(summary):
    return {row["path"]: row for row in summary["records"]["listed"]}


def read_lines(path: Path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line]


def test_a_mapping_file_and_a_table_file_become_records(store, folder):
    job = settled(store, folder)
    summary = extract_sheets(store, job, namespace="acme")
    assert (summary["extracted"], summary["failed"]["count"], summary["namespace"]) == (2, 0, "acme")
    assert summary["record_kinds"] == {"mapping": 1, "table": 1}
    assert summary["counts"] == {"sheets": 2, "rows": 5, "cells": 15, "field_rows": 2,
                                 "pairs": 4, "pairs_not_applicable": 1, "title_rows": 0,
                                 "open_questions": 0}
    assert summary["checked"] == {"sheets": [2, 2], "cells": [15, 15], "pairs": [4, 4]}
    assert summary["elements"] == {"recorded": 7, "left out": 0, "gap": 0}
    row = by_path(summary)[MAPPING]
    assert row == {
        "record": ID, "kind": "mapping", "path": MAPPING, "sheets": 1, "rows": 3, "cells": 9,
        "field_rows": 2, "pairs": 4, "pairs_not_applicable": 1, "title_rows": 0,
        "open_questions": 0, "checked": {"sheets": [1, 1], "cells": [9, 9], "pairs": [4, 4]},
        "left_out": 0, "gaps": 0, "directory": "mappings/part-mapping/v1.2"}
    out = directory(store, job, row)
    assert sorted(p.name for p in out.iterdir()) == ["ledger.jsonl", "record.yaml", "rows.jsonl"]
    record = yaml.safe_load((out / "record.yaml").read_text(encoding="utf-8"))
    assert (record["type"], record["id"], record["version"], record["cite"]) == (
        "mapping-record", "acme/mapping/part-mapping", "v1.2", ID)
    assert record["source"]["files"] == [MAPPING]
    assert record["source"]["sha256"] == entries(store, job)[MAPPING]["sha256"]
    assert record["sheets"][0]["headers"][0]["mapping"] == ["Target Field", "Rule"]
    rows = read_lines(out / "rows.jsonl")
    assert rows[1]["id"] == f"{ID}#fields.r2"
    assert rows[1]["fields"] == {"Source Field": "partId", "Target Field": "PartKey",
                                 "Rule": "copy\nas it is"}
    table = by_path(summary)[SCRIPT]
    assert (table["kind"], table["directory"].split("/")[0]) == ("table", "tables")
    assert table["record"].startswith("acme/table/run-log@sha-")
    assert entries(store, job)[MAPPING]["state"] == "claimed"


def test_no_reply_holds_a_whole_sheet(store, folder):
    job = settled(store, folder)
    reply = json.dumps(extract_sheets(store, job))
    assert "Open the widget" not in reply and "PartKey" not in reply


def test_a_spreadsheet_that_no_handler_took_yet_is_counted(store, folder):
    job = scan_folder(folder, store)["job"]
    summary = extract_sheets(store, job)
    assert summary["extracted"] == 0
    assert summary["waiting_for_a_decision"]["count"] == 2


def test_a_second_run_does_only_what_is_left_and_shares_the_namespace(store, folder):
    job = settled(store, folder)
    first = extract_sheets(store, job, namespace="acme", paths=[SCRIPT])
    assert (first["extracted"], by_path(first)[SCRIPT]["kind"]) == (1, "table")
    second = extract_sheets(store, job)
    assert (second["extracted"], second["already_extracted"], second["namespace"]) == (1, 1, "acme")
    with pytest.raises(ExtractError, match="namespace"):
        extract_sheets(store, job, namespace="other")


def test_paths_that_are_not_spreadsheets_of_a_handler_are_refused(store, folder):
    job = settled(store, folder)
    with pytest.raises(ExtractError, match="notes.md"):
        extract_sheets(store, job, paths=["notes.md"])
    with pytest.raises(ExtractError, match="not a file of job"):
        extract_sheets(store, job, paths=["nowhere.xlsx"])


def test_copies_share_one_record_and_clashing_names_stay_apart(store, tmp_path):
    root = tmp_path / "folder"
    b.write(root / "a" / "Parts.xlsx", mapping_book())
    b.write(root / "b" / "Parts.xlsx", mapping_book())
    b.write(root / "c" / "Parts.xlsx", mapping_book("changed"))
    job = settled(store, root)
    summary = extract_sheets(store, job)
    assert summary["extracted"] == 2
    headers = [yaml.safe_load((directory(store, job, r) / "record.yaml").read_text())
               for r in summary["records"]["listed"]]
    assert sorted(h["source"]["files"] for h in headers) == [
        ["a/Parts.xlsx", "b/Parts.xlsx"], ["c/Parts.xlsx"]]
    assert len({h["cite"] for h in headers}) == 2
    assert all(h["cite"].startswith("mapping/parts@sha-") for h in headers)


def test_a_file_that_cannot_be_read_goes_to_the_catch_all_with_the_reason(store, tmp_path):
    root = tmp_path / "folder"
    broken = x.package({"S": x.worksheet(x.data([[x.cell("A1", 7, kind="s")]]))}, shared=["a"])
    b.write(root / "broken.xlsx", broken)
    b.write(root / "changes.xlsx", mapping_book())
    # Pinned, because the ladder cannot read an excerpt of it.
    b.write(root / "hive-ingest-routing.toml", '[[pin]]\npath = "broken.xlsx"\nhandler = "table"\n')
    job = settled(store, root)
    b.write(root / "changes.xlsx", mapping_book("later"))
    summary = extract_sheets(store, job)
    reasons = {f["path"]: f["reason"] for f in summary["failed"]["files"]}
    assert "cannot be read" in reasons["broken.xlsx"]
    assert "changed since the scan" in reasons["changes.xlsx"]
    entry = entries(store, job)["changes.xlsx"]
    assert (entry["state"], entry["handler"]) == ("unhandled", "catch-all")
    assert entry["reason"].startswith(("mapping extraction failed:", "table extraction failed:"))
    # Put back, the file is read again and claimed again.
    b.write(root / "changes.xlsx", mapping_book())
    again = extract_sheets(store, job)
    assert again["extracted"] == 1
    assert entries(store, job)["changes.xlsx"]["state"] == "claimed"


def test_a_legacy_spreadsheet_is_listed_as_not_extracted(store, tmp_path):
    root = tmp_path / "folder"
    b.excel(root / "old.xls", None)
    b.write(root / "hive-ingest-routing.toml", '[[pin]]\npath = "old.xls"\nhandler = "table"\n')
    job = scan_folder(root, store)["job"]
    summary = extract_sheets(store, job)
    assert summary["extracted"] == 0
    assert summary["not_extracted_yet"]["files"] == [
        {"path": "old.xls", "reason": "format xls is not extracted yet"}]


def protected(data: bytes) -> bytes:
    """A workbook that opens with Excel's default password, as Excel writes one."""
    out = io.BytesIO()
    OOXMLFile(io.BytesIO(data)).encrypt("VelvetSweatshop", out)
    return out.getvalue()


def large(extra: dict | None = None) -> bytes:
    """msoffcrypto writes a package under 4096 bytes wrongly, so this one is padded past that."""
    rows = [["Source Field", "Target Field"], ["partId", "PartKey" * 900]]
    return x.package({"Fields": x.worksheet(x.data(rows))},
                     parts={"customXml/item1.xml": "<a>" + "p" * 9000 + "</a>", **(extra or {})})


def test_a_workbook_that_excel_opens_unasked_is_read(store, tmp_path):
    root = tmp_path / "folder"
    b.write(root / "locked.xlsx", protected(large()))
    job = settled(store, root)
    summary = extract_sheets(store, job)
    assert (summary["extracted"], summary["checked"]["pairs"]) == (1, [1, 1])


def test_a_credential_inside_such_a_workbook_excludes_it(store, tmp_path):
    root = tmp_path / "folder"
    b.write(root / "locked.xlsx", protected(large({"xl/embeddings/key.pem": s.pem()})))
    job = scan_folder(root, store)["job"]
    # Pinned to the handler, so that no decision about its content comes first.
    b.write(root / "hive-ingest-routing.toml", '[[pin]]\npath = "*.xlsx"\nhandler = "table"\n')
    job = scan_folder(root, store)["job"]
    summary = extract_sheets(store, job)
    assert summary["extracted"] == 0
    assert summary["credentials"]["files"] == [
        {"path": "locked.xlsx", "kind": "private key block", "member": "xl/embeddings/key.pem"}]
    entry = entries(store, job)["locked.xlsx"]
    assert (entry["state"], entry["handler"], entry["format"]) == ("excluded", None, "credential")
    assert not (store.directory / job / "tables").exists()


def test_no_secret_reaches_a_record_or_a_reply(store, tmp_path, capsys):
    root = tmp_path / "folder"
    rows = [["Host", "User", "Password"], ["widgets.invalid", "robot", PASSWORD],
            ["note", f"the password is {PASSWORD}", "x"]]
    x.save(root / "setup.xlsx", {"Setup": x.worksheet(x.data(rows))})
    b.write(root / "fields.csv", f"Source Field,Target Field\nlogin,password: {PASSWORD}\n")
    b.write(root / "hive-ingest-routing.toml", '[[pin]]\npath = "setup.xlsx"\nhandler = "table"\n')
    job = settled(store, root)
    summary = extract_sheets(store, job)
    assert summary["extracted"] == 2 and summary["masked"]
    replies = [summary, coverage(store, job), queues.person_queue(store, job)]
    for row in summary["records"]["listed"]:
        replies.append(list_elements(store, job, row["record"], limit=100))
    assert PASSWORD not in json.dumps(replies)
    written = [p for p in (store.directory / job).rglob("*") if p.is_file()]
    assert all(PASSWORD.encode() not in p.read_bytes() for p in written)


def test_the_elements_of_a_record_can_be_listed_and_coverage_counts_them(store, folder):
    job = settled(store, folder)
    extract_sheets(store, job, namespace="acme")
    page = list_elements(store, job, ID, limit=2)
    assert (page["count"], page["not_listed"]) == (4, 2)
    assert [e["id"] for e in page["elements"]] == [f"{ID}#fields", f"{ID}#fields.r1"]
    with pytest.raises(ExtractError, match="no record"):
        list_elements(store, job, "acme/table/part-mapping@v1.2")
    sheets = coverage(store, job)["sheets"]
    assert sheets == {
        "records": {"mapping": 1, "table": 1}, "files_waiting": 0,
        "elements": {"recorded": 7, "left out": 0, "gap": 0}, "masked": {},
        "counts": {"sheets": 2, "rows": 5, "cells": 15, "field_rows": 2, "pairs": 4,
                   "pairs_not_applicable": 1, "title_rows": 0, "open_questions": 0},
        "checked": {"sheets": [2, 2], "cells": [15, 15], "pairs": [4, 4]}}


def doubtful(store, root) -> str:
    """A job whose mapping workbook holds a row with only a field name, which code settles as a
    mapping file."""
    rows = [["Field", "Type", "JSON Mapping"], ["partId", "string", "a"], ["weight"],
            ["colour", "string", "b"]]
    b.write(root / "fields.xlsx", x.package({"Fields": x.worksheet(x.data(rows))}))
    job = scan_folder(root, store)["job"]
    decide(store, job, b.no_jev)
    return job


def test_a_row_that_reads_like_a_credential_goes_to_a_person_and_no_model(store, tmp_path):
    root = tmp_path / "folder"
    rows = [["Field", "Type", "JSON Mapping"], ["partId", "string", "a"], ["Zeta password"],
            ["colour", "string", "b"]]
    b.write(root / "fields.xlsx", x.package({"Zeta Fields": x.worksheet(x.data(rows))}))
    job = scan_folder(root, store)["job"]
    decide(store, job, b.no_jev)
    first = extract_sheets(store, job)
    assert (first["counts"]["field_rows"], first["counts"]["open_questions"]) == (2, 1)
    decided = decide(store, job, b.no_jev)
    assert decided["ladder"]["person_queue"]["kinds"]["unhandled-file"] == 1
    assert queues.pending(store, job)["count"] == 0
    queue = queues.person_queue(store, job)
    (item,) = queue["items"]
    assert (item["kind"], item["files"], item["options"]) == (
        "unhandled-file", ["fields.xlsx"], ["title", "field"])
    assert "sheet 1, row 3" in item["why"]
    draft = Path(item["draft"]).read_text(encoding="utf-8")
    note = memory_to_record(draft)
    assert "fields.xlsx" in note["title"] and "handler" not in note["title"]
    (held,) = [d for d in store.load(job).decisions if d.id == item["id"]]
    assert held.excerpt is None
    # The question carries neither the text of the cell nor the name of the sheet.
    assert "Zeta" not in json.dumps([queue, held.record()]) + draft
    assert extract_sheets(store, job)["already_extracted"] == 1
    queues.settle(store, job, item["id"], "field", "it is a field")
    done = extract_sheets(store, job)
    assert (done["counts"]["field_rows"], done["gaps"]["count"]) == (3, 0)


def test_a_doubted_row_climbs_the_ladder_and_the_record_follows_the_answer(store, tmp_path):
    job = doubtful(store, tmp_path / "folder")
    first = extract_sheets(store, job)
    assert (first["counts"]["field_rows"], first["counts"]["open_questions"]) == (2, 1)
    (asked,) = [d for d in store.load(job).decisions if d.kind == "title-row"]
    assert first["gaps"]["listed"][0]["decision"] == asked.id
    assert coverage(store, job)["ladder"]["waiting_for_jev"] == 1
    # Nothing is asked twice, and an unanswered question builds nothing again.
    assert extract_sheets(store, job)["already_extracted"] == 1
    jev = b.FakeJev(lambda state: ("field", 0.99))
    assert decide(store, job, jev)["run"]["jev_asked"] == 1
    ((state, question),) = jev.asked
    assert (state["path"], state["sheet"]) == ("fields.xlsx", "Fields")
    assert state["row"] == {"row": 3, "cells": {"A": "weight"}}
    assert set(question["criteria"]) == {"title", "field"}
    second = extract_sheets(store, job)
    assert (second["extracted"], second["counts"]["field_rows"], second["gaps"]["count"]) == (
        1, 3, 0)
    assert extract_sheets(store, job)["already_extracted"] == 1
    assert coverage(store, job)["sheets"]["counts"]["field_rows"] == 3


def test_a_doubted_row_goes_from_jev_to_claude_to_a_person(store, tmp_path):
    job = doubtful(store, tmp_path / "folder")
    extract_sheets(store, job)
    decide(store, job, b.FakeJev(lambda state: ("title", 0.85)))
    (waiting,) = queues.pending(store, job)["decisions"]
    assert (waiting["kind"], waiting["files"]) == ("title-row", ["fields.xlsx"])
    assert waiting["excerpt"]["row"]["cells"] == {"A": "weight"}
    answered = queues.answer(
        store, job, [{"id": waiting["id"], "choice": "field", "reason": "it names a value"}])
    assert answered["sent_to_person"] == 1
    # A question that waits for a person is still a gap of the record.
    assert extract_sheets(store, job)["already_extracted"] == 1
    (item,) = queues.person_queue(store, job)["items"]
    assert (item["kind"], item["options"]) == ("disagreement", ["title", "field"])
    queues.settle(store, job, item["id"], "field", "it is a field")
    done = extract_sheets(store, job)
    assert (done["counts"]["field_rows"], done["gaps"]["count"]) == (3, 0)


def test_a_sheet_question_never_replaces_a_decision_of_a_stopped_run(store, tmp_path):
    root = tmp_path / "folder"
    root.mkdir()
    doc = Doc()
    doc.text(SIGN_OFF)
    doc.text("Confidential: the token is -----BEGIN PRIVATE KEY----- here")
    b.titled_pdf(root / "Broker Notes.pdf", "Broker Notes")
    job = doubtful(store, root)
    with serving(FakeServe(lambda _: doc.json(), pending_polls=0)) as server:
        extract_documents(store, job, DoclingReader(
            DoclingServe(server.url), LocalDocling(version=lambda: None)), namespace="acme")
    # The run stops at Jev. The passage that code kept is stored, with a gap in the numbers below.
    with pytest.raises(LadderStopped):
        decide(store, job, Nouls(lambda _: SystemOnePermanent("401")))
    (kept,) = [d for d in store.load(job).decisions if d.kind == "bloat"]
    extract_sheets(store, job)
    decisions = store.load(job).decisions
    assert any(d.kind == "title-row" for d in decisions)
    assert next(d for d in decisions if d.id == kept.id).record() == kept.record()


def test_coverage_fails_when_an_element_of_a_record_has_no_state(store, folder):
    job = settled(store, folder)
    summary = extract_sheets(store, job)
    ledger = directory(store, job, by_path(summary)[SCRIPT]) / "ledger.jsonl"
    ledger.write_text('{"id": "x", "kind": "row"}\n', encoding="utf-8")
    with pytest.raises(Exception, match="element ledger"):
        coverage(store, job)


def test_the_command_line_extracts_sheets(store, folder, capsys):
    jobs = ["--jobs-dir", str(store.directory)]

    def run(*args):
        assert main([*jobs, *args]) == 0
        return json.loads(capsys.readouterr().out)

    job = settled(store, folder)
    done = run("extract-sheets", job, MAPPING, "--namespace", "acme")
    assert (done["extracted"], done["counts"]["pairs"]) == (1, 4)
    assert run("elements", job, ID)["count"] == 4


def test_extraction_of_sheets_over_stdio(tmp_path, folder):
    b.write(folder / "hive-ingest-routing.toml",
            f'[[pin]]\npath = "{MAPPING}"\nhandler = "mapping"\n')
    tools, (_, done, listed) = drive(tmp_path / "jobs", [
        ("scan_folder", {"path": str(folder)}),
        ("extract_sheets", lambda out: {"job": out[0]["job"], "namespace": "acme"}),
        ("list_elements", lambda out: {"job": out[0]["job"], "document": ID}),
    ])
    assert "extract_sheets" in tools
    assert (done["extracted"], done["counts"]["pairs"]) == (1, 4)
    assert listed["count"] == 4
