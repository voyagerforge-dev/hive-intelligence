import hashlib
import os

import pytest

from hiveingest.jobs import JobStore
from hiveingest.pins import ROUTING_FILE, RoutingError
from hiveingest.registry import Registry
from hiveingest.scan import scan_folder
from hiveingest.summary import coverage
from tests import builders as b
from tests.test_registry import Broken
from tests.test_scan import Greedy, Needy


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "jobs")


@pytest.fixture
def folder(tmp_path):
    root = tmp_path / "folder"
    b.office(root / "maps" / "item.xlsx", "xlsx")
    b.office(root / "tests.xlsx", "xlsx")
    b.write(root / "notes.one", b.ONENOTE)
    return root


def ledger(store, summary):
    return {e["path"]: e for e in store.load(summary["job"]).entries}


def test_a_routing_file_in_the_folder_pins_by_path_and_by_hash(store, folder):
    payload = b'{"service": "export", "retries": 3}\n'
    b.write(folder / "service-config.json", payload)
    digest = hashlib.sha256(payload).hexdigest()
    b.write(folder / ROUTING_FILE,
            f'[[pin]]\npath = "maps/*"\nhandler = "mapping"\n'
            f'[[pin]]\nsha256 = "{digest.upper()}"\nhandler = "document"\n')
    entries = ledger(store, scan_folder(folder, store))
    assert (entries["maps/item.xlsx"]["state"], entries["maps/item.xlsx"]["handler"]) == (
        "claimed", "mapping")
    source = str(folder.resolve() / ROUTING_FILE)
    assert entries["maps/item.xlsx"]["pin"] == {
        "path": "maps/*", "handler": "mapping", "source": source}
    assert entries["service-config.json"]["handler"] == "document"
    assert entries["service-config.json"]["pin"] == {
        "sha256": digest, "handler": "document", "source": source}
    assert entries["tests.xlsx"]["state"] == "ambiguous"
    assert entries["tests.xlsx"]["pin"] is None


def test_a_pinned_encrypted_file_stays_in_the_catch_all(store, folder):
    b.compound_file(folder / "maps" / "locked.xlsx", ["EncryptedPackage", "EncryptionInfo"])
    b.write(folder / ROUTING_FILE, '[[pin]]\npath = "maps/*"\nhandler = "mapping"\n')
    entry = ledger(store, scan_folder(folder, store))["maps/locked.xlsx"]
    assert (entry["state"], entry["handler"]) == ("unhandled", "catch-all")
    assert "encrypted" in entry["reason"]
    assert entry["decided_by"] == "code"
    assert entry["pin"] == {
        "path": "maps/*", "handler": "mapping",
        "source": str(folder.resolve() / ROUTING_FILE)}


def test_a_pinned_file_whose_handler_crashes_stays_in_the_catch_all(store, folder):
    b.write(folder / ROUTING_FILE, '[[pin]]\npath = "tests.xlsx"\nhandler = "broken"\n')
    summary = scan_folder(folder, store, registry=Registry([Broken()]))
    entry = ledger(store, summary)["tests.xlsx"]
    assert (entry["state"], entry["handler"]) == ("unhandled", "catch-all")
    assert "cannot read it" in entry["reason"]
    assert summary["pinned"] == 0


def test_the_routing_file_is_listed_as_excluded(store, folder):
    b.write(folder / ROUTING_FILE, "")
    summary = scan_folder(folder, store)
    entry = ledger(store, summary)[ROUTING_FILE]
    assert (entry["state"], entry["handler"], entry["reason"]) == (
        "excluded", None, "hive-ingest routing file")
    assert summary["states"]["excluded"] == 1
    assert sum(summary["states"].values()) == summary["files"] == 4
    assert sum(summary["handlers"].values()) == 4
    assert ROUTING_FILE not in str(summary["unhandled"])
    assert coverage(store, summary["job"])["states"]["excluded"] == 1


def test_a_job_routing_file_inside_the_folder_is_excluded_too(store, folder):
    b.write(folder / ROUTING_FILE, "")
    job = b.write(folder / "config" / "job.toml", "")
    entries = ledger(store, scan_folder(folder, store, routing_file=job))
    assert {p for p, e in entries.items() if e["state"] == "excluded"} == {
        ROUTING_FILE, "config/job.toml"}


def test_a_catch_everything_pin_does_not_take_the_routing_file(store, tmp_path):
    root = tmp_path / "docs"
    b.write(root / "notes.txt", "Dispatch workflow notes.\n")
    b.write(root / "config.json", '{"mode": "batch"}\n')
    b.write(root / ROUTING_FILE, '[[pin]]\npath = "*"\nhandler = "document"\n')
    entry = ledger(store, scan_folder(root, store))[ROUTING_FILE]
    assert (entry["state"], entry["pin"]) == ("excluded", None)


@pytest.mark.parametrize(
    ("filename", "content", "handler", "fmt"),
    [
        ("notes.one", b.ONENOTE, "document", "onenote"),
        ("saved.mht", "MIME-Version: 1.0\nContent-Type: multipart/related\n\nx\n", "document", "mhtml"),
        ("clip.mp4", b.MP4, "document", "mp4"),
        ("notes.txt", "Plain notes.\n", "table", "text"),
        ("notes.one", b.ONENOTE, "api", "onenote"),
    ],
)
def test_an_explicit_pin_to_an_unsupported_format_fails_loudly_at_scan(
        store, tmp_path, filename, content, handler, fmt):
    root = tmp_path / "bad-pin"
    b.write(root / filename, content)
    b.write(root / ROUTING_FILE, f'[[pin]]\npath = "{filename}"\nhandler = "{handler}"\n')
    with pytest.raises(RoutingError, match=fmt) as stop:
        scan_folder(root, store)
    assert filename in str(stop.value)
    assert handler in str(stop.value)
    assert store.job_ids() == []


def test_an_explicit_pin_of_xlsx_to_document_fails_loudly_at_scan(store, folder):
    b.write(folder / ROUTING_FILE, '[[pin]]\npath = "maps/*"\nhandler = "document"\n')
    with pytest.raises(RoutingError, match="xlsx"):
        scan_folder(folder, store)
    assert store.job_ids() == []


def test_a_refusal_about_a_name_that_is_not_utf8_is_valid_text(store, tmp_path):
    root = tmp_path / "bytes"
    root.mkdir()
    with open(os.path.join(os.fsencode(root), b"caf\xe9.txt"), "wb") as handle:
        handle.write(b"x")
    b.write(root / ROUTING_FILE, '[[pin]]\npath = "caf*"\nhandler = "table"\n'
                                 '[[pin]]\npath = "*.txt"\nhandler = "media"\n')
    with pytest.raises(RoutingError) as stop:
        scan_folder(root, store)
    assert "caf\\xe9.txt" in str(stop.value).encode().decode()


def test_a_job_routing_file_replaces_the_folder_one(store, folder, tmp_path):
    b.write(folder / ROUTING_FILE, '[[pin]]\npath = "*"\nhandler = "media"\n')
    job = b.write(tmp_path / "job.toml", '[[pin]]\npath = "tests.xlsx"\nhandler = "table"\n')
    summary = scan_folder(folder, store, routing_file=job)
    assert summary["routing_file"] == str(job)
    entries = ledger(store, summary)
    assert entries["tests.xlsx"]["handler"] == "table"
    assert entries["maps/item.xlsx"]["state"] == "ambiguous"


@pytest.mark.parametrize("named_by_the_job", [False, True])
def test_a_pinned_file_names_the_pin_and_its_source_not_a_person(
        store, folder, tmp_path, monkeypatch, named_by_the_job):
    source = tmp_path / "job.toml" if named_by_the_job else folder.resolve() / ROUTING_FILE
    b.write(source, '[[pin]]\npath = "tests.xlsx"\nhandler = "table"\n')
    monkeypatch.chdir(tmp_path)
    summary = scan_folder(folder, store, routing_file="job.toml" if named_by_the_job else None)
    entry = ledger(store, summary)["tests.xlsx"]
    assert entry["decided_by"] == "pin"
    assert entry["pin"] == {"path": "tests.xlsx", "handler": "table", "source": str(source)}
    covered = coverage(store, summary["job"])["decided_by"]
    assert (covered["pin"], covered["person"]) == (1, 0)


def test_a_pin_wins_over_a_claim_conflict(store, folder, tmp_path):
    job = b.write(tmp_path / "job.toml", '[[pin]]\npath = "*"\nhandler = "needy"\n')
    entries = ledger(store, scan_folder(folder, store, routing_file=job,
                                        registry=Registry([Greedy(), Needy()])))
    assert {e["handler"] for e in entries.values()} == {"needy"}


def test_a_pin_that_matches_nothing_is_reported(store, folder):
    b.write(folder / ROUTING_FILE, '[[pin]]\npath = "gone/*"\nhandler = "table"\n')
    assert scan_folder(folder, store)["unused_pins"] == [{"path": "gone/*", "handler": "table"}]


@pytest.mark.parametrize(
    ("text", "word"),
    [
        ("[[pin]\n", "TOML"),
        ('[[pin]]\npath = "*"\nhandler = "wizard"\n', "wizard"),
        ('[[pin]]\nhandler = "table"\n', "exactly one"),
        ('[[pin]]\npath = "*"\nsha256 = "ab"\nhandler = "table"\n', "exactly one"),
        ('[[pin]]\nsha256 = "abc"\nhandler = "table"\n', "64"),
        ('[[pin]]\npath = ""\nhandler = "table"\n', "path"),
        ('[[pin]]\npath = "*"\n', "handler"),
        ('[[pin]]\npath = "*"\nhandler = "table"\nwhy = "x"\n', "why"),
        ('[[pins]]\npath = "*"\nhandler = "table"\n', "pins"),
        (('[[pin]]\npath = "*.xlsx"\nhandler = "table"\n'
          '[[pin]]\npath = "tests*"\nhandler = "mapping"\n'), "disagree"),
    ],
)
def test_a_bad_routing_file_stops_the_run(store, folder, text, word):
    b.write(folder / ROUTING_FILE, text)
    with pytest.raises(RoutingError, match=word):
        scan_folder(folder, store)
    assert store.job_ids() == []


@pytest.mark.parametrize("path", ["", "nowhere.toml"])
def test_a_job_routing_file_that_is_not_there_is_refused(store, folder, path):
    with pytest.raises(RoutingError, match="routing file"):
        scan_folder(folder, store, routing_file=path)
