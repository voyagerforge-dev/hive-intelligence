"""Extraction over a scanned job, against a docling-serve stand-in that answers as 1.41.0 does."""
import json
import shutil
from pathlib import Path

import pytest
import yaml

from hive.ingest import queues
from hive.ingest.docling import ConverterUnavailable, DoclingReader, DoclingServe, LocalDocling
from hive.ingest.document.extract import extract_documents
from hive.ingest.extraction import ExtractError, list_elements
from hive.ingest.jobs import JobStore
from hive.ingest.ledger import LedgerGateError
from hive.ingest.routing import decide
from hive.ingest.scan import scan_folder
from hive.ingest.summary import coverage
from tests.ingest import builders as b
from tests.ingest import secrets as s
from tests.ingest.fake_docling import FakeServe, serving

FIXTURES = Path(__file__).parent / "fixtures"
DOCUMENT = json.loads((FIXTURES / "widgets.docling.json").read_text(encoding="utf-8"))
SOURCE = (FIXTURES / "widgets.docx").read_bytes()
NAME = "Widget Design v1.2.docx"
ID = "acme/doc/widget-design@v1.2"
NO_CHANGES = {"inserted": 0, "deleted": 0, "moved from": 0, "moved to": 0}


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "jobs")


@pytest.fixture
def folder(tmp_path):
    root = tmp_path / "folder"
    b.write(root / NAME, SOURCE)
    b.write(root / "robot.json", s.service_account())
    b.write(root / "fields.csv", "a,b\n1,2\n")
    b.write(root / "saved.mht", "MIME-Version: 1.0\nContent-Type: multipart/related\n\nx\n")
    return root


@pytest.fixture
def fake():
    with serving(FakeServe(DOCUMENT, pending_polls=0)) as server:
        yield server


def reader(server) -> DoclingReader:
    return DoclingReader(DoclingServe(server.url), LocalDocling(version=lambda: None))


def scanned(store, folder) -> str:
    return scan_folder(folder, store)["job"]


def entries(store, job):
    return {e["path"]: e for e in store.load(job).entries}


def directory(store, job, summary_row) -> Path:
    return store.directory / job / summary_row["directory"]


def test_a_document_becomes_a_record_that_cites_its_file_and_version(store, folder, fake):
    job = scanned(store, folder)
    summary = extract_documents(store, job, reader(fake), namespace="acme")
    assert (summary["extracted"], summary["failed"]["count"]) == (1, 0)
    (row,) = summary["documents"]["listed"]
    assert row == {
        "document": ID, "path": NAME, "sections": 4, "tables": 1, "table_rows": 2, "figures": 1,
        "tracked_changes": NO_CHANGES, "left_out": 3, "gaps": 1, "via": "docling-serve",
        "directory": row["directory"]}
    assert summary["elements"]["left out"] == 3 and summary["elements"]["gap"] == 1
    out = directory(store, job, row)
    assert sorted(p.name for p in out.iterdir()) == [
        "blocks.jsonl", "docling.json", "ledger.jsonl", "record.yaml", "rows.jsonl", "text.md"]
    record = yaml.safe_load((out / "record.yaml").read_text())
    assert (record["id"], record["version"]) == ("acme/doc/widget-design", "v1.2")
    assert record["source"]["files"] == [NAME]
    assert record["source"]["sha256"] == entries(store, job)[NAME]["sha256"]
    assert record["source"]["file_version"] == "1.2"
    assert record["converter"]["via"] == "docling-serve"
    assert record["checked"]["sections"] == [4, 4]
    assert record["sections"][0]["cite"] == f"{ID}#introduction"
    assert isinstance(record["text_bytes"], int) and record["text_bytes"] > 0
    assert isinstance(record["anchors"], list) and "WID_ORD_GEAR_Q" in record["anchors"]
    assert len(record["anchors"]) <= 8
    assert json.loads((out / "docling.json").read_text()) == DOCUMENT
    rows = [json.loads(line) for line in (out / "rows.jsonl").read_text().splitlines()]
    assert rows[0]["id"] == f"{ID}#t1.r1"
    assert rows[0]["fields"]["Topic"] == "WID_ORD_GEAR_Q"
    text = (out / "text.md").read_text()
    assert NAME in text and "sha256:" in text and "{#introduction}" in text
    assert out.stat().st_mode & 0o077 == 0 or out.parent.parent.stat().st_mode & 0o077 == 0


def test_the_run_summary_shows_what_was_left_out_and_lost_first(store, folder, fake):
    long = json.loads(json.dumps(DOCUMENT))
    for text in long["texts"]:
        if text["content_layer"] == "furniture":
            text["text"] = "stale line " * 100
    fake.document, fake.status = long, "partial_success"
    fake.errors = ("page 3 broke",)
    for number in range(4):
        b.write(folder / f"Part {number}.docx", SOURCE + bytes(number + 1))
    job = scanned(store, folder)
    summary = extract_documents(store, job, reader(fake))
    assert list(summary)[:3] == ["job", "left_out", "gaps"]
    left_out, gaps = summary["left_out"], summary["gaps"]
    assert (left_out["count"], len(left_out["listed"]), left_out["not_listed"]) == (15, 10, 5)
    assert (gaps["count"], len(gaps["listed"]), gaps["not_listed"]) == (20, 10, 10)
    assert all(e["state"] == "left out" and e["actor"] == "code" for e in left_out["listed"])
    assert all(len(e.get("text", "")) <= 203 for e in left_out["listed"])
    assert any(e.get("text") == "page 3 broke" for e in gaps["listed"])
    assert "list_elements" in left_out["all_of_them"] and "'gap'" in gaps["all_of_them"]


@pytest.mark.parametrize(("name", "written", "sent"), [
    ("notes.md", "\ufeff# Caf\u00e9\n", "# Caf\u00e9\n"),
    ("notes.txt", "# no heading, WID_ORD_Q *as is*\n",
     "```\n# no heading, WID_ORD_Q *as is*\n\n```"),
    ("fences.txt", "````\nx", "`````\n````\nx\n`````"),
])
def test_markdown_and_text_reach_docling_as_markdown_with_text_kept_literal(
        store, tmp_path, fake, name, written, sent):
    b.write(tmp_path / "texts" / name, written)
    job = scanned(store, tmp_path / "texts")
    assert extract_documents(store, job, reader(fake))["extracted"] == 1
    (upload,) = fake.received
    assert upload["filename"] == "source.markdown"
    assert upload["data"].decode("utf-8").rstrip("\n") == sent.rstrip("\n")


def test_a_secret_settings_file_never_reaches_docling(store, tmp_path, fake):
    secret = {"settings.txt": s.env_file(), "db-login.txt": s.DATABASE_INI,
              "client.txt": s.CLIENT_INI, "hash.txt": s.HASH_VALUE}
    for name, content in secret.items():
        b.write(tmp_path / "texts" / name, content)
    b.write(tmp_path / "texts" / "access.md", s.PROSE)
    job = scanned(store, tmp_path / "texts")
    summary = extract_documents(store, job, reader(fake))
    assert [u["data"] for u in fake.received] == [s.PROSE.encode()]
    assert s.SECRET[:32] not in json.dumps(summary)
    assert {name: entries(store, job)[name]["state"] for name in secret} == dict.fromkeys(
        secret, "excluded")
    assert entries(store, job)["access.md"]["state"] == "claimed"


def test_a_failed_deck_names_the_handler_that_had_it(store, tmp_path, fake):
    b.office(tmp_path / "decks" / "broken.pptx", "pptx")
    fake.task_status = "failure"
    job = scanned(store, tmp_path / "decks")
    (failed,) = extract_documents(store, job, reader(fake))["failed"]["files"]
    assert entries(store, job)["broken.pptx"]["reason"].startswith("diagram extraction failed: ")
    assert failed["path"] == "broken.pptx"


def test_a_summary_never_carries_the_document(store, folder, fake):
    job = scanned(store, folder)
    summary = json.dumps(extract_documents(store, job, reader(fake)))
    assert "Send to" not in summary and "SaveGear" not in summary


def test_a_credential_file_never_reaches_docling(store, folder, fake):
    job = scanned(store, folder)
    extract_documents(store, job, reader(fake))
    assert [u["data"] for u in fake.received] == [SOURCE]
    with pytest.raises(ExtractError, match="excluded: credential: service account key"):
        extract_documents(store, job, reader(fake), paths=["robot.json"])
    assert len(fake.received) == 1


def test_a_job_scanned_without_the_check_is_checked_before_anything_is_sent(
        store, folder, fake, monkeypatch):
    monkeypatch.setattr("hive.ingest.scan.credential_in", lambda path: None)
    b.write(folder / "key.html", "<!doctype html><pre>" + s.pem() + "</pre>")
    job = scanned(store, folder)
    assert entries(store, job)["key.html"]["state"] == "claimed"
    summary = extract_documents(store, job, reader(fake), paths=["key.html"])
    assert fake.received == [] and summary["extracted"] == 0
    entry = entries(store, job)["key.html"]
    assert (entry["state"], entry["handler"], entry["reason"]) == (
        "excluded", None, "credential: private key block")
    assert coverage(store, job)["credentials"]["count"] == 1


def test_a_file_that_changed_after_the_scan_is_not_sent(store, folder, fake):
    job = scanned(store, folder)
    (folder / NAME).write_bytes(SOURCE + b"edited")
    summary = extract_documents(store, job, reader(fake))
    assert fake.received == []
    assert "changed since the scan" in summary["failed"]["files"][0]["reason"]


def test_a_file_that_became_a_credential_is_excluded_and_not_sent(store, folder, fake):
    job = scanned(store, folder)
    (folder / NAME).write_bytes(s.pkcs12())
    summary = extract_documents(store, job, reader(fake))
    assert fake.received == []
    assert summary["credentials"]["files"] == [{"path": NAME, "kind": "PKCS#12 keystore"}]
    assert entries(store, job)[NAME]["state"] == "excluded"


def test_a_file_that_fails_is_unhandled_until_it_succeeds(store, folder, fake):
    b.office(folder / "broken.docx", "docx")
    job = scanned(store, folder)
    summary = extract_documents(store, job, reader(fake))
    assert (summary["extracted"], summary["failed"]["count"]) == (1, 1)
    entry = entries(store, job)["broken.docx"]
    assert (entry["state"], entry["handler"]) == ("unhandled", "catch-all")
    assert entry["reason"].startswith("document extraction failed: ")
    report = coverage(store, job)
    assert report["states"]["unhandled"] == 1
    assert report["unhandled"]["groups"][0]["files"][0]["path"] == "broken.docx"


def test_a_failed_conversion_can_be_run_again(store, folder, fake):
    job = scanned(store, folder)
    fake.task_status = "failure"
    assert extract_documents(store, job, reader(fake))["failed"]["count"] == 1
    assert entries(store, job)[NAME]["state"] == "unhandled"
    fake.task_status = "success"
    assert extract_documents(store, job, reader(fake))["extracted"] == 1
    entry = entries(store, job)[NAME]
    assert (entry["state"], entry["handler"], entry["reason"]) == ("claimed", "document", None)
    assert "failed_handler" not in entry


def ladder_claimed(store, tmp_path) -> str:
    """A job whose one file the scan left open, and Jev then gave to the document handler."""
    b.write(tmp_path / "open" / "notes.log", "Widget notes\nThe widget turns.\n")
    job = scanned(store, tmp_path / "open")
    assert entries(store, job)["notes.log"]["state"] == "ambiguous"
    decide(store, job, b.FakeJev(lambda state: ("document", 0.99)))
    return job


def scan_claimed(store, tmp_path) -> str:
    b.write(tmp_path / "claimed" / NAME, SOURCE)
    return scanned(store, tmp_path / "claimed")


def test_a_ladder_claim_does_not_hide_a_failed_extraction(store, tmp_path, fake):
    job = ladder_claimed(store, tmp_path)
    fake.task_status = "failure"
    assert extract_documents(store, job, reader(fake))["failed"]["count"] == 1
    entry = entries(store, job)["notes.log"]
    assert (entry["state"], entry["handler"], entry["decided_by"]) == (
        "unhandled", "catch-all", "code")
    assert coverage(store, job)["unhandled"]["groups"][0]["files"][0]["path"] == "notes.log"
    for _ in range(2):
        decide(store, job, b.no_jev)
        (item,) = queues.person_queue(store, job)["items"]
        assert (item["kind"], item["files"]) == ("unhandled-file", ["notes.log"])
    fake.task_status = "success"
    assert extract_documents(store, job, reader(fake))["extracted"] == 1
    entry = entries(store, job)["notes.log"]
    assert (entry["state"], entry["handler"], entry["decided_by"]) == (
        "claimed", "document", "jev")


@pytest.mark.parametrize("claimed", [scan_claimed, ladder_claimed])
@pytest.mark.parametrize(("choice", "state"), [
    ("exclude", "excluded"), ("needs-handler", "unhandled")])
def test_the_answer_of_a_person_on_a_failed_file_ends_its_retries(
        store, tmp_path, fake, claimed, choice, state):
    job = claimed(store, tmp_path)
    fake.task_status = "failure"
    extract_documents(store, job, reader(fake))
    decide(store, job, b.no_jev)
    (item,) = queues.person_queue(store, job)["items"]
    queues.settle(store, job, item["id"], choice, "not this one")
    fake.task_status, sent = "success", len(fake.received)
    assert extract_documents(store, job, reader(fake))["extracted"] == 0
    assert len(fake.received) == sent
    (entry,) = entries(store, job).values()
    assert (entry["state"], entry["decided_by"]) == (state, "person")


def excluding_during(server, store, job, item, conversion: int) -> DoclingReader:
    """A reader during whose n-th conversion a person answers `exclude` to `item`."""
    running, done = reader(server), []

    def convert(data, fmt):
        result = DoclingReader.convert(running, data, fmt)
        done.append(fmt)
        if len(done) == conversion:
            queues.settle(store, job, item["id"], "exclude", "not this one")
        return result

    running.convert = convert
    return running


@pytest.mark.parametrize(("conversion", "uploads"), [(1, 1), (2, 2)],
                         ids=["before the file is reached", "during its own conversion"])
def test_a_file_that_a_person_excludes_during_a_run_gets_no_record(
        store, tmp_path, fake, conversion, uploads):
    b.write(tmp_path / "late" / "a Design.docx", SOURCE)
    b.write(tmp_path / "late" / "b Plan.docx", SOURCE + b"\0")
    job = scanned(store, tmp_path / "late")
    fake.task_status = "failure"
    extract_documents(store, job, reader(fake), paths=["b Plan.docx"])
    decide(store, job, b.no_jev)
    (item,) = queues.person_queue(store, job)["items"]
    fake.task_status, sent = "success", len(fake.received)
    summary = extract_documents(store, job, excluding_during(fake, store, job, item, conversion))
    assert (summary["extracted"], [r["path"] for r in summary["documents"]["listed"]]) == (
        1, ["a Design.docx"])
    assert len(fake.received) == sent + uploads
    assert coverage(store, job)["documents"]["records"] == 1
    entry = entries(store, job)["b Plan.docx"]
    assert (entry["state"], entry["decided_by"]) == ("excluded", "person")


def test_a_copy_that_a_person_excludes_during_its_conversion_is_not_cited(store, tmp_path, fake):
    for copy in ("first", "second"):
        b.write(tmp_path / "twice" / copy / NAME, SOURCE)
    job = scanned(store, tmp_path / "twice")
    fake.task_status = "failure"
    extract_documents(store, job, reader(fake))
    decide(store, job, b.no_jev)
    item = next(i for i in queues.person_queue(store, job)["items"]
                if i["files"] == [f"first/{NAME}"])
    fake.task_status = "success"
    summary = extract_documents(store, job, excluding_during(fake, store, job, item, 1))
    (row,) = summary["documents"]["listed"]
    record = yaml.safe_load((directory(store, job, row) / "record.yaml").read_text())
    assert record["source"]["files"] == [f"second/{NAME}"]
    assert {path: e["state"] for path, e in entries(store, job).items()} == {
        f"first/{NAME}": "excluded", f"second/{NAME}": "claimed"}


def test_a_ladder_claim_does_not_bring_back_a_file_that_became_a_credential(
        store, tmp_path, fake):
    job = ladder_claimed(store, tmp_path)
    b.write(tmp_path / "open" / "notes.log", s.service_account())
    extract_documents(store, job, reader(fake))
    assert fake.received == []
    entry = entries(store, job)["notes.log"]
    assert (entry["state"], entry["handler"], entry["reason"], entry["decided_by"]) == (
        "excluded", None, "credential: service account key", "code")
    assert coverage(store, job)["credentials"]["count"] == 1


def test_a_pinned_file_is_the_pin_s_again_after_a_failure(store, tmp_path, fake):
    b.write(tmp_path / "pinned" / NAME, SOURCE)
    b.write(tmp_path / "pinned" / "hive-ingest-routing.toml",
            '[[pin]]\npath = "*.docx"\nhandler = "document"\n')
    job = scanned(store, tmp_path / "pinned")
    fake.task_status = "failure"
    extract_documents(store, job, reader(fake))
    assert entries(store, job)[NAME]["decided_by"] == "code"
    fake.task_status = "success"
    extract_documents(store, job, reader(fake))
    assert entries(store, job)[NAME]["decided_by"] == "pin"


def test_a_partial_conversion_is_a_gap(store, folder, fake):
    fake.status, fake.errors = "partial_success", ("page 3 broke",)
    job = scanned(store, folder)
    (row,) = extract_documents(store, job, reader(fake))["documents"]["listed"]
    assert row["gaps"] == 2
    found = list_elements(store, job, row["document"], state="gap")
    assert any("page 3 broke" in e.get("text", "") for e in found["elements"])


def test_copies_share_one_record_and_clashing_names_stay_apart(store, folder, fake):
    b.write(folder / "copy" / NAME, SOURCE)
    b.write(folder / "other" / NAME, (FIXTURES / "widgets.docx").read_bytes() + b"\0")
    job = scanned(store, folder)
    summary = extract_documents(store, job, reader(fake), namespace="acme")
    names = sorted(r["document"] for r in summary["documents"]["listed"])
    assert len(names) == 2 and all(n.startswith(f"{ID}~") for n in names)
    shared = [yaml.safe_load((directory(store, job, r) / "record.yaml").read_text())
              for r in summary["documents"]["listed"]]
    assert sorted(len(r["source"]["files"]) for r in shared) == [1, 2]
    assert len(fake.received) == 2


def test_a_file_without_a_version_is_cited_by_its_content(store, folder, fake):
    shutil.move(folder / NAME, folder / "Widget Design.docx")
    job = scanned(store, folder)
    (row,) = extract_documents(store, job, reader(fake))["documents"]["listed"]
    digest = entries(store, job)["Widget Design.docx"]["sha256"]
    assert row["document"] == f"doc/widget-design@sha-{digest[:8]}"


def test_a_second_run_does_only_what_is_left_and_keeps_the_namespace(store, folder, fake):
    job = scanned(store, folder)
    extract_documents(store, job, reader(fake), namespace="acme")
    again = extract_documents(store, job, reader(fake))
    assert (again["extracted"], again["already_extracted"], again["namespace"]) == (0, 1, "acme")
    assert len(fake.received) == 1
    with pytest.raises(ExtractError, match="acme"):
        extract_documents(store, job, reader(fake), namespace="other")


@pytest.mark.parametrize("namespace", ["../x", "A b", "x/", "/x"])
def test_a_namespace_that_is_not_an_id_is_refused(store, folder, fake, namespace):
    with pytest.raises(ExtractError, match="namespace"):
        extract_documents(store, scanned(store, folder), reader(fake), namespace=namespace)


def test_pptx_text_is_extracted_and_other_document_formats_are_named(store, folder, fake):
    from tests.ingest import docxbuild as w

    w.pptx(folder / "deck.pptx", [])
    job = scanned(store, folder)
    assert entries(store, job)["deck.pptx"]["handler"] == "diagram"
    summary = extract_documents(store, job, reader(fake))
    assert sorted(r["path"] for r in summary["documents"]["listed"]) == [NAME, "deck.pptx"]
    assert summary["not_extracted_yet"]["files"] == [
        {"path": "saved.mht", "reason": "format mhtml is not extracted yet"}]


@pytest.mark.parametrize(("path", "reason"), [
    ("nothing.docx", "not a file of job"),
    ("fields.csv", "the document handler does not extract it"),
    ("saved.mht", "format mhtml is not extracted yet"),
])
def test_asking_for_a_file_that_cannot_be_extracted_says_why(store, folder, fake, path, reason):
    job = scanned(store, folder)
    with pytest.raises(ExtractError, match=reason):
        extract_documents(store, job, reader(fake), paths=[NAME, path])
    assert fake.received == []


def test_with_no_converter_nothing_is_touched(store, folder):
    job = scanned(store, folder)
    before = store.load(job).entries
    with pytest.raises(ConverterUnavailable):
        extract_documents(store, job, DoclingReader(None, LocalDocling(version=lambda: None)))
    assert store.load(job).entries == before


def test_a_converter_that_goes_away_stops_the_run_and_blames_no_file(store, folder):
    job = scanned(store, folder)
    with serving(FakeServe(DOCUMENT, pending_polls=0)) as server:
        gone = reader(server)
        checks = []

        def convert(data, fmt):
            checks.append(fmt)
            gone.serve = DoclingServe("http://127.0.0.1:9")
            return DoclingReader.convert(gone, data, fmt)

        gone.convert = convert
        with pytest.raises(ConverterUnavailable):
            extract_documents(store, job, gone)
    assert entries(store, job)[NAME]["state"] == "claimed"


def test_coverage_counts_the_records_and_holds_them_to_the_gate(store, folder, fake):
    job = scanned(store, folder)
    assert coverage(store, job)["documents"] == {
        "records": 0, "files_waiting": 1, "elements": {"recorded": 0, "left out": 0, "gap": 0},
        "masked": {}, "tracked_changes": NO_CHANGES}
    (row,) = extract_documents(store, job, reader(fake))["documents"]["listed"]
    report = coverage(store, job)["documents"]
    assert (report["records"], report["files_waiting"], report["elements"]["gap"]) == (1, 0, 1)
    book = directory(store, job, row) / "ledger.jsonl"
    book.write_text(book.read_text().replace('"state": "gap"', '"state": "?"'))
    with pytest.raises(LedgerGateError, match="no known state"):
        coverage(store, job)


def test_the_left_out_list_is_readable_a_page_at_a_time(store, folder, fake):
    job = scanned(store, folder)
    extract_documents(store, job, reader(fake), namespace="acme")
    first = list_elements(store, job, ID, state="left out", limit=2)
    assert (first["count"], len(first["elements"]), first["not_listed"]) == (3, 2, 1)
    rest = list_elements(store, job, ID, state="left out", offset=2)
    assert rest["elements"][0]["text"] == "Last changed: 01/02/2030"
    assert rest["elements"][0]["actor"] == "code"
    assert list_elements(store, job, ID)["count"] > 10
    with pytest.raises(ExtractError, match="no record"):
        list_elements(store, job, "acme/doc/nothing@v1")
    with pytest.raises(ExtractError, match="state"):
        list_elements(store, job, ID, state="lost")


def test_a_long_text_in_a_list_is_cut_short(store, folder, fake):
    long = json.loads(json.dumps(DOCUMENT))
    for text in long["texts"]:
        if text["content_layer"] == "furniture":
            text["text"] = "stale line " * 100
    fake.document = long
    job = scanned(store, folder)
    (row,) = extract_documents(store, job, reader(fake))["documents"]["listed"]
    found = list_elements(store, job, row["document"], state="left out")
    assert all(len(e.get("text", "")) <= 203 for e in found["elements"])


def test_a_text_that_is_not_valid_unicode_does_not_stop_the_run(store, folder, fake):
    odd = json.loads(json.dumps(DOCUMENT))
    for text in odd["texts"]:
        if text["content_layer"] == "furniture":
            text["text"] = "broken \ud800 mark"
    fake.document = odd
    job = scanned(store, folder)
    (row,) = extract_documents(store, job, reader(fake))["documents"]["listed"]
    found = list_elements(store, job, row["document"], state="left out")
    json.dumps(found, ensure_ascii=False).encode("utf-8")
    assert coverage(store, job)["documents"]["records"] == 1


def test_a_pinned_json_file_extracts_into_a_masked_document_record_without_docling(
        store, tmp_path):
    root = tmp_path / "json-doc"
    payload = {
        "service": "SVC_EXPORT_PRINT",
        "code": "APP::1010",
        "settings": {
            "depth": 4,
            "authorization": f"Bearer {s.SECRET}",
        },
    }
    b.write(root / "export-config.json", json.dumps(payload))
    b.write(root / "hive-ingest-routing.toml",
            '[[pin]]\npath = "export-config.json"\nhandler = "document"\n')

    job = scanned(store, root)
    entry = entries(store, job)["export-config.json"]
    assert (entry["state"], entry["handler"], entry["format"], entry["decided_by"]) == (
        "claimed", "document", "json", "pin")

    # Native JSON extraction does not require Docling to be available.
    no_reader = DoclingReader(None, LocalDocling(version=lambda: None))
    summary = extract_documents(store, job, no_reader, namespace="acme")

    assert (summary["extracted"], summary["failed"]["count"]) == (1, 0)
    assert summary["elements"]["gap"] == 0
    assert summary["masked"]
    (row,) = summary["documents"]["listed"]
    assert row["path"] == "export-config.json"
    assert row["via"] == "json-native"
    assert row["sections"] == 1

    out = directory(store, job, row)
    text = (out / "text.md").read_text(encoding="utf-8")
    assert "```\n" in text
    assert "SVC_EXPORT_PRINT" in text
    assert "APP::1010" in text
    assert "{#export-config}" in text
    assert s.SECRET not in text
    assert s.SECRET not in (out / "docling.json").read_text(encoding="utf-8")
    assert s.SECRET not in json.dumps(summary)
    assert coverage(store, job)["documents"]["records"] == 1


def test_a_pinned_json_record_keeps_the_source_text(store, tmp_path):
    root = tmp_path / "json-verbatim"
    source = '{"a": 1, "a": 2, "price": 10.50, "rate": 1.10}'
    b.write(root / "prices.json", source)
    b.write(root / "hive-ingest-routing.toml",
            '[[pin]]\npath = "*.json"\nhandler = "document"\n')

    job = scanned(store, root)
    no_reader = DoclingReader(None, LocalDocling(version=lambda: None))
    summary = extract_documents(store, job, no_reader, namespace="acme")

    assert (summary["extracted"], summary["failed"]["count"]) == (1, 0)
    (row,) = summary["documents"]["listed"]
    text = (directory(store, job, row) / "text.md").read_text(encoding="utf-8")
    assert source in text


def test_a_pinned_json_record_with_windows_line_endings_has_clean_fences(store, tmp_path):
    root = tmp_path / "json-crlf"
    b.write(root / "crlf.json", '{\r\n  "a": 1,\r\n  "b": "x"\r\n}\r\n')
    b.write(root / "hive-ingest-routing.toml",
            '[[pin]]\npath = "crlf.json"\nhandler = "document"\n')

    job = scanned(store, root)
    no_reader = DoclingReader(None, LocalDocling(version=lambda: None))
    summary = extract_documents(store, job, no_reader, namespace="acme")

    assert (summary["extracted"], summary["failed"]["count"]) == (1, 0)
    (row,) = summary["documents"]["listed"]
    text = (directory(store, job, row) / "text.md").read_bytes().decode("utf-8")
    assert "\r" not in text
    assert '```\n{\n  "a": 1,\n  "b": "x"\n}\n```' in text
