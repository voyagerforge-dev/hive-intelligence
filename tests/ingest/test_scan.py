import hashlib
import json
import os

import pytest

from hive.ingest.handlers.base import Claim, Handler
from hive.ingest.jobs import JobError, JobStore
from hive.ingest.ledger import LedgerGateError
from hive.ingest.registry import ClaimConflictError, Registry
from hive.ingest.scan import ScanError, scan_folder
from hive.ingest.summary import LIST_LIMIT, coverage
from tests.ingest import builders as b


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "jobs")


@pytest.fixture
def folder(tmp_path):
    root = tmp_path / "folder"
    b.office(root / "Widget Design v1.0.docx", "docx")
    b.office(root / "old" / "Widget Design v0.9.docx", "docx")
    b.office(root / "fields.xlsx", "xlsx")
    b.write(root / ".hidden", "notes")
    b.write(root / "_private" / ".deeper" / "odd.qqq", bytes(range(256)))
    b.write(root / "notes.one", b.ONENOTE)
    b.write(root / "picture.png", b.JPEG)
    b.write(root / "empty.pdf", b"")
    os.symlink("fields.xlsx", root / "link.xlsx")
    os.symlink("old", root / "link-dir")
    os.mkfifo(root / "pipe")
    return root


def entries(store, summary):
    return {e["path"]: e for e in store.load(summary["job"]).entries}


def test_every_file_has_exactly_one_entry(store, folder):
    summary = scan_folder(folder, store)
    ledger = entries(store, summary)
    assert sorted(ledger) == [
        ".hidden", "Widget Design v1.0.docx", "_private/.deeper/odd.qqq", "empty.pdf",
        "fields.xlsx", "link-dir", "link.xlsx", "notes.one", "old/Widget Design v0.9.docx",
        "picture.png", "pipe",
    ]
    assert summary["files"] == 11
    assert sum(summary["states"].values()) == 11
    assert sum(summary["handlers"].values()) == 11


def test_entry_records_hash_size_format_family_and_evidence(store, folder):
    entry = entries(store, scan_folder(folder, store))["Widget Design v1.0.docx"]
    data = (folder / "Widget Design v1.0.docx").read_bytes()
    assert entry["sha256"] == hashlib.sha256(data).hexdigest()
    assert entry["size"] == len(data)
    assert (entry["format"], entry["handler"], entry["state"]) == ("docx", "document", "claimed")
    assert (entry["family"], entry["file_version"]) == ("widget design", "1.0")
    assert entry["evidence"] and entry["claims"][0]["strength"] == "certain"


def test_extension_mismatch_is_recorded(store, folder):
    entry = entries(store, scan_folder(folder, store))["picture.png"]
    assert (entry["format"], entry["handler"]) == ("jpeg", "diagram")
    assert "jpeg" in entry["extension_mismatch"]


def test_links_and_special_files_are_listed_and_never_followed(store, folder):
    ledger = entries(store, scan_folder(folder, store))
    for path, word in (("link.xlsx", "symbolic link"), ("link-dir", "symbolic link"),
                       ("pipe", "not a regular file")):
        assert ledger[path]["state"] == "unhandled"
        assert word in ledger[path]["reason"]
        assert ledger[path]["sha256"] is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
def test_an_unreadable_file_is_listed(store, folder):
    os.chmod(folder / "notes.one", 0)
    entry = entries(store, scan_folder(folder, store))["notes.one"]
    assert entry["state"] == "unhandled" and "unreadable" in entry["reason"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every directory")
def test_an_unreadable_directory_fails_the_run(store, folder):
    os.chmod(folder / "old", 0)
    try:
        with pytest.raises(ScanError, match="old"):
            scan_folder(folder, store)
    finally:
        os.chmod(folder / "old", 0o755)
    assert store.job_ids() == []


def test_a_name_that_is_not_utf8_is_still_listed(store, tmp_path):
    root = tmp_path / "bytes"
    root.mkdir()
    with open(os.path.join(os.fsencode(root), b"caf\xe9.txt"), "wb") as handle:
        handle.write(b"x")
    summary = scan_folder(root, store)
    assert list(entries(store, summary)) == ["caf\udce9.txt"]
    json.dumps(summary, ensure_ascii=False).encode()


@pytest.mark.parametrize("path", ["", "   "])
def test_an_unset_folder_is_refused_by_name(store, path):
    with pytest.raises(ScanError, match="folder path"):
        scan_folder(path, store)


def test_a_missing_folder_and_a_file_are_refused(store, tmp_path):
    with pytest.raises(ScanError, match="does not exist"):
        scan_folder(tmp_path / "nowhere", store)
    with pytest.raises(ScanError, match="not a directory"):
        scan_folder(b.write(tmp_path / "f", "x"), store)


def test_a_job_store_inside_the_folder_is_refused(folder):
    with pytest.raises(ScanError, match="job store"):
        scan_folder(folder, JobStore(folder / ".jobs"))


def test_an_empty_folder_counts_zero(store, tmp_path):
    (tmp_path / "none").mkdir()
    assert scan_folder(tmp_path / "none", store)["files"] == 0


class Toucher(Handler):
    """Changes the folder while it is being scanned, as a sync client or an editor would."""

    name = "toucher"

    def __init__(self, action):
        self.action = action

    def claim(self, file):
        action, self.action = self.action, lambda: None
        action()
        return Claim("probable", "synthetic")


@pytest.mark.parametrize(
    ("action", "word"),
    [
        (lambda root: (root / "late.txt").write_text("x"), "late.txt"),
        (lambda root: (root / "b.txt").unlink(), "b.txt"),
        (lambda root: (root / "a.txt").write_text("longer text"), "a.txt"),
    ],
)
def test_the_run_fails_when_the_counts_do_not_add_up(store, tmp_path, action, word):
    root = tmp_path / "moving"
    b.write(root / "a.txt", "a")
    b.write(root / "b.txt", "b")
    with pytest.raises(LedgerGateError, match=word):
        scan_folder(root, store, registry=Registry([Toucher(lambda: action(root))]))
    assert store.job_ids() == []


class Greedy(Handler):
    name = "greedy"

    def claim(self, file):
        return Claim("certain", "claims everything")


class Needy(Greedy):
    name = "needy"


def test_a_claim_conflict_stops_the_run_and_saves_no_job(store, folder):
    with pytest.raises(ClaimConflictError, match="greedy.*needy"):
        scan_folder(folder, store, registry=Registry([Greedy(), Needy()]))
    assert store.job_ids() == []


def test_summary_lists_unhandled_first_grouped_by_format(store, folder):
    summary = scan_folder(folder, store)
    keys = list(summary)
    assert keys.index("unhandled") < keys.index("ambiguous") < keys.index("handlers")
    groups = {g["format"]: g for g in summary["unhandled"]["groups"]}
    assert {"onenote", "empty", "binary", "symlink", "special"} <= set(groups)
    assert groups["onenote"]["files"] == [
        {"path": "notes.one", "reason": "no handler claims format onenote"}
    ]
    assert summary["unhandled"]["count"] == summary["states"]["unhandled"]
    ambiguous = {g["format"]: g["candidates"] for g in summary["ambiguous"]["groups"]}
    assert ambiguous == {"text": ["document"], "xlsx": ["mapping", "table"]}
    assert summary["extension_mismatches"]["count"] == 1
    assert summary["families"]["with_several_files"] >= 1


def test_summary_lists_stay_short(store, tmp_path):
    root = tmp_path / "many"
    for n in range(LIST_LIMIT + 7):
        b.write(root / f"{n}.one", b.ONENOTE)
    group = scan_folder(root, store)["unhandled"]["groups"][0]
    assert (group["count"], len(group["files"]), group["not_listed"]) == (
        LIST_LIMIT + 7, LIST_LIMIT, 7)


def test_coverage_reads_the_stored_job(store, folder):
    job = scan_folder(folder, store)["job"]
    report = coverage(store, job)
    assert (report["job"], report["files"]) == (job, 11)
    assert report["states"] == {"claimed": 3, "ambiguous": 2, "unhandled": 6, "excluded": 0}


def tamper(store, job, change):
    path = store.directory / job / "ledger.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    change(rows)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


@pytest.mark.parametrize(
    ("change", "word"),
    [
        (lambda rows: rows[0].update(state=None), "state"),
        (lambda rows: rows[0].update(state="claimed", handler=None), "handler"),
        (lambda rows: rows[0].update(state="excluded", handler=None, reason=None), "reason"),
        (lambda rows: rows.pop(), "count"),
        (lambda rows: rows.__setitem__(1, dict(rows[0])), "twice"),
    ],
)
def test_coverage_fails_when_the_ledger_does_not_add_up(store, folder, change, word):
    job = scan_folder(folder, store)["job"]
    tamper(store, job, change)
    with pytest.raises(LedgerGateError, match=word):
        coverage(store, job)


@pytest.mark.parametrize("job", ["", "../x", "nope", "20260101T000000Z-deadbeef"])
def test_an_unknown_job_is_refused(store, job):
    with pytest.raises(JobError):
        coverage(store, job)


def test_job_ids_are_distinct(store, folder):
    assert scan_folder(folder, store)["job"] != scan_folder(folder, store)["job"]
    assert len(store.job_ids()) == 2


def test_an_unset_job_store_is_refused():
    with pytest.raises(JobError, match="--jobs-dir"):
        JobStore("")
