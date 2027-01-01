"""`hive store`, the snapshots of a corpus store.

Intent, from the request for a corpus store: build, verify, compare and restore a dated snapshot of
plain files with a SHA-256 hash for each file, and refuse an unset, empty or missing store path
naming the setting. Every file here is invented.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess

import pytest

from hive.store.cli import main

ROWS = '{"WIDGET_CODE": "W-0001", "QUANTITY": "3"}\n{"WIDGET_CODE": "W-0002", "QUANTITY": "6"}\n'
CARD = "---\ntype: dbobject\ntitle: WIDGET\n---\n\nA synthetic widget table.\n"
FILES = {
    "concepts/widget/db/tables/WIDGET.md": CARD,
    "records/widget/tables/widgets/v1/rows.jsonl": ROWS,
    "ingest-runs/20270101T000000Z-0a1b2c3d/ledger.jsonl": '{"path": "widgets.csv"}\n',
}


def put(root, files):
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")


def tree(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*")
            if p.is_file()}


@pytest.fixture
def store(tmp_path, monkeypatch):
    folder = tmp_path / "store"
    put(folder / "data", FILES)
    monkeypatch.setenv("CORPUS_STORE_DIR", str(folder))
    return folder


@pytest.fixture
def run(capsys):
    def command(*arguments, code=0):
        assert main(list(arguments)) == code
        said = capsys.readouterr()
        return said.err if code and not said.out else json.loads(said.out)

    return command


def test_a_snapshot_is_a_dated_folder_of_plain_files_with_a_sha256_for_each(store, run):
    # Names that `sha256sum` must escape, so that GNU coreutils alone can check any snapshot.
    odd = {"records/widget/back\\slash.txt": "a", "records/widget/two\nlines.txt": "b"}
    put(store / "data", odd)
    built = run("build")
    snapshot = store / "snapshots" / built["snapshot"]
    assert re.fullmatch(r"\d{8}T\d{6}Z-[0-9a-f]{8}", built["snapshot"])
    copied = tree(snapshot)
    sums = copied.pop("SHA256SUMS")
    assert copied == {name: text.encode() for name, text in {**FILES, **odd}.items()}
    assert hashlib.sha256(ROWS.encode()).hexdigest().encode() in sums
    # Ubuntu 26.04 has the uutils sha256sum, which cannot read an escaped line, and GNU's beside it.
    gnu = shutil.which("gnusha256sum") or "sha256sum"
    checked = subprocess.run([gnu, "--strict", "-c", "SHA256SUMS"], cwd=snapshot,
                             capture_output=True, text=True, check=False)
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert (built["files"], built["digest"]) == (5, hashlib.sha256(sums).hexdigest())


def test_a_build_leaves_out_what_a_writer_has_not_finished(store, run):
    put(store / "data", {"ingest-runs/j/.lock": "", "ingest-runs/j/.writing-x1/record.yaml": "half",
                         "ingest-runs/j/.job.json.writing": "half"})
    assert run("build")["files"] == len(FILES)


def test_only_plain_files_that_exist_make_a_snapshot(store, run, tmp_path):
    (store / "data" / "records" / "elsewhere").symlink_to(tmp_path)
    assert "is a link" in run("build", code=1)
    (store / "data" / "records" / "elsewhere").unlink()
    for path in (store / "data").rglob("*"):
        if path.is_file():
            path.unlink()
    assert "nothing to snapshot" in run("build", code=1)
    assert not list((store / "snapshots").iterdir())


def test_verify_names_each_changed_missing_and_unlisted_file(store, run):
    name = run("build")["snapshot"]
    assert run("verify", name)["ok"] is True
    snapshot = store / "snapshots" / name
    rows = snapshot / "records/widget/tables/widgets/v1/rows.jsonl"
    rows.chmod(0o600)
    rows.write_text(ROWS.replace("W-0002", "W-0003"), encoding="utf-8")
    (snapshot / "concepts/widget/db/tables/WIDGET.md").unlink()
    put(snapshot, {"records/widget/extra.txt": "x"})
    report = run("verify", name, code=1)
    assert report["ok"] is False
    assert report["changed"] == ["records/widget/tables/widgets/v1/rows.jsonl"]
    assert report["missing"] == ["concepts/widget/db/tables/WIDGET.md"]
    assert report["unlisted"] == ["records/widget/extra.txt"]


def test_an_unchanged_file_is_shared_and_a_damaged_one_is_not(store, run):
    rows, card = "records/widget/tables/widgets/v1/rows.jsonl", "concepts/widget/db/tables/WIDGET.md"
    first = store / "snapshots" / run("build")["snapshot"]
    # The card of the first snapshot is damaged in place: a later snapshot must not take it over.
    (first / card).chmod(0o600)
    (first / card).write_text("damaged", encoding="utf-8")
    put(store / "data", {"records/widget/new.txt": "n"})
    second = store / "snapshots" / run("build")["snapshot"]
    assert (second / card).read_text(encoding="utf-8") == CARD
    assert (second / rows).stat().st_ino == (first / rows).stat().st_ino
    assert (second / card).stat().st_ino != (first / card).stat().st_ino
    assert not os.access(second / rows, os.W_OK) or os.geteuid() == 0


def test_compare_lists_what_was_added_removed_and_changed(store, run):
    first = run("build")["snapshot"]
    assert run("compare", first)["same"] is True
    put(store / "data", {"records/widget/new.txt": "n",
                         "concepts/widget/db/tables/WIDGET.md": CARD + "More.\n"})
    (store / "data/ingest-runs/20270101T000000Z-0a1b2c3d/ledger.jsonl").unlink()
    wanted = {"same": False, "added": ["records/widget/new.txt"],
              "removed": ["ingest-runs/20270101T000000Z-0a1b2c3d/ledger.jsonl"],
              "changed": ["concepts/widget/db/tables/WIDGET.md"]}
    against_live = run("compare", first)
    assert {key: against_live[key] for key in wanted} == wanted
    between = run("compare", first, run("build")["snapshot"])
    assert {key: between[key] for key in wanted} == wanted


def test_restore_gives_back_the_same_bytes_and_lays_them_beside_cards(store, run, tmp_path):
    name = run("build")["snapshot"]
    assert run("restore", name, str(tmp_path / "empty"))["restored"] == len(FILES)
    assert tree(tmp_path / "empty") == {n: t.encode() for n, t in FILES.items()}
    cards = {"concepts/widget/overview.md": "# Widgets\n"}
    put(tmp_path / "corpus", cards)
    run("restore", name, str(tmp_path / "corpus"))
    assert tree(tmp_path / "corpus") == {n: t.encode() for n, t in {**FILES, **cards}.items()}
    again = run("restore", name, str(tmp_path / "corpus"))
    assert (again["restored"], again["already_there"]) == (0, len(FILES))


def test_restore_never_replaces_a_file_and_then_writes_nothing(store, run, tmp_path):
    name = run("build")["snapshot"]
    held = {"records/widget/tables/widgets/v1/rows.jsonl": "newer rows\n"}
    put(tmp_path / "corpus", held)
    assert "nothing is restored" in run("restore", name, str(tmp_path / "corpus"), code=1)
    assert tree(tmp_path / "corpus") == {n: t.encode() for n, t in held.items()}


def test_restore_writes_nothing_outside_the_folder(store, run, tmp_path):
    name = run("build")["snapshot"]
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "linked").mkdir()
    (tmp_path / "linked" / "records").symlink_to(outside)
    assert "nothing is restored" in run("restore", name, str(tmp_path / "linked"), code=1)
    assert not list(outside.iterdir())
    # A checksum file that names a path above the folder, as a tampered copy could.
    sums = store / "snapshots" / name / "SHA256SUMS"
    sums.write_text(sums.read_text() + f"{hashlib.sha256(b'x').hexdigest()}  ../escaped\n")
    assert "../escaped" in run("restore", name, str(tmp_path / "fresh"), code=1)
    assert not (tmp_path / "fresh").exists() and not (tmp_path / "escaped").exists()


def test_restore_writes_nothing_through_a_link_that_leads_nowhere(store, run, tmp_path):
    name = run("build")["snapshot"]
    # `concepts` sorts before `records`, so a check that misses the link would write files first.
    (tmp_path / "to").mkdir()
    (tmp_path / "to" / "records").symlink_to(tmp_path / "to" / "gone")
    assert "nothing is restored" in run("restore", name, str(tmp_path / "to"), code=1)
    assert not tree(tmp_path / "to")
    (tmp_path / "folder-link").symlink_to(tmp_path / "gone")
    assert "is not a folder" in run("restore", name, str(tmp_path / "folder-link"), code=1)
    assert not (tmp_path / "gone").exists()


def test_restore_refuses_a_snapshot_that_no_longer_matches(store, run, tmp_path):
    name = run("build")["snapshot"]
    (store / "snapshots" / name / "concepts/widget/db/tables/WIDGET.md").unlink()
    assert "does not match its checksums" in run("restore", name, str(tmp_path / "to"), code=1)
    assert not (tmp_path / "to").exists()


@pytest.mark.parametrize("value", [None, "", "  ", "missing"])
@pytest.mark.parametrize("command", [["build"], ["verify", "x"], ["compare", "x"],
                                     ["restore", "x", "y"]])
def test_an_unset_empty_or_missing_store_is_refused_by_name(command, value, run, tmp_path,
                                                            monkeypatch):
    monkeypatch.chdir(tmp_path)
    if value is not None:
        monkeypatch.setenv("CORPUS_STORE_DIR", str(tmp_path / value) if value.strip() else value)
    assert "CORPUS_STORE_DIR" in run(*command, code=1)
    assert not list(tmp_path.iterdir())


def test_a_store_inside_a_git_work_tree_is_refused(run, tmp_path, monkeypatch):
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    put(tmp_path / "repo" / "store" / "data", FILES)
    monkeypatch.setenv("CORPUS_STORE_DIR", str(tmp_path / "repo" / "store"))
    assert "inside the Git work tree" in run("build", code=1)
    # A data folder that is only a link into a work tree would fill Git all the same.
    (tmp_path / "linked").mkdir()
    (tmp_path / "linked" / "data").symlink_to(tmp_path / "repo" / "store" / "data")
    monkeypatch.setenv("CORPUS_STORE_DIR", str(tmp_path / "linked"))
    assert "inside the Git work tree" in run("build", code=1)
    # So would a snapshots folder that leads into one.
    put(tmp_path / "snapped" / "data", FILES)
    (tmp_path / "snapped" / "snapshots").symlink_to(tmp_path / "repo")
    monkeypatch.setenv("CORPUS_STORE_DIR", str(tmp_path / "snapped"))
    assert "inside the Git work tree" in run("build", code=1)
    assert [path.name for path in (tmp_path / "repo").iterdir() if path.name != "store"] == [".git"]
