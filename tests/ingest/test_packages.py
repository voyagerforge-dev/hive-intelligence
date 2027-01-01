"""The credential check inside ZIP archives and Office packages. Every value is invented."""
import io
import struct
import zipfile

import pytest

from hive.ingest import packages
from hive.ingest.jobs import JobStore
from hive.ingest.scan import scan_folder
from hive.ingest.summary import coverage
from tests.ingest import builders as b
from tests.ingest import secrets as s


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "jobs")


def zipped(members: dict[str, bytes | str]) -> bytes:
    held = io.BytesIO()
    with zipfile.ZipFile(held, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return held.getvalue()


def word(path, members):
    """A Word package with further parts."""
    b.office(path, "docx")
    with zipfile.ZipFile(path, "a") as package:
        for name, data in members.items():
            package.writestr(name, data)
    return path


def packaged(name: str, content: bytes) -> bytes:
    """The `\\x01Ole10Native` stream of a file that was dropped into a document [MS-OLEDS]."""
    path = f"C:\\Users\\robot\\{name}\0".encode("ascii")
    body = (struct.pack("<H", 2) + f"{name}\0".encode("ascii") + path
            + struct.pack("<HHI", 0, 3, len(path)) + path
            + struct.pack("<I", len(content)) + content + bytes(2))
    return struct.pack("<I", len(body)) + body


def embedded(tmp_path, streams) -> bytes:
    return b.compound_file(tmp_path / "ole.bin", streams).read_bytes()


def entry(store, root):
    job = scan_folder(root, store)["job"]
    return job, {e["path"]: e for e in store.load(job).entries}


@pytest.mark.parametrize(("member", "content", "kind"), [
    ("word/embeddings/deploy.env", s.env_file(), "settings file with secrets"),
    ("customXml/item1.xml", s.pem(), "private key block"),
    ("docProps/robot.json", s.service_account(), "service account key"),
    ("word/embeddings/store.p12", s.pkcs12(), "PKCS#12 keystore"),
])
def test_a_credential_part_excludes_the_whole_package(tmp_path, store, member, content, kind):
    root = tmp_path / "folder"
    word(root / "design.docx", {member: content})
    job, ledger = entry(store, root)
    found = ledger["design.docx"]
    assert (found["state"], found["handler"], found["format"]) == ("excluded", None, "credential")
    assert found["reason"] == f"credential: {kind} (member: {member})"
    assert found["member"] == member and found["members_checked"] >= 1
    assert s.SECRET not in store.load(job).ledger_path.read_text()
    summary = coverage(store, job)
    assert [g["kind"] for g in summary["credentials"]["groups"]] == [kind]
    assert summary["members"]["files_excluded_through_a_member"] == 1


def test_an_archive_inside_an_archive_is_opened(tmp_path, store):
    root = tmp_path / "folder"
    inner = zipped({"deep/id_rsa": s.pem("RSA PRIVATE KEY")})
    b.write(root / "dump.zip", zipped({"readme.txt": "x", "inner.zip": inner}))
    _, ledger = entry(store, root)
    assert ledger["dump.zip"]["member"] == "inner.zip!deep/id_rsa"
    assert ledger["dump.zip"]["reason"].startswith("credential: private key block")


def test_a_file_dropped_into_a_document_is_checked(tmp_path, store):
    root = tmp_path / "folder"
    ole = embedded(tmp_path, {"\x01Ole10Native": packaged("deploy.env", s.env_file().encode())})
    word(root / "design.docx", {"word/embeddings/oleObject1.bin": ole})
    _, ledger = entry(store, root)
    assert ledger["design.docx"]["member"] == "word/embeddings/oleObject1.bin!deploy.env"
    assert ledger["design.docx"]["reason"].startswith("credential: settings file with secrets")


def test_a_workbook_embedded_in_an_object_is_opened(tmp_path, store):
    root = tmp_path / "folder"
    ole = embedded(tmp_path, {"Package": zipped({"xl/embeddings/key.pem": s.pem()})})
    word(root / "design.docx", {"word/embeddings/oleObject2.bin": ole})
    _, ledger = entry(store, root)
    assert ledger["design.docx"]["member"] \
        == "word/embeddings/oleObject2.bin!Package!xl/embeddings/key.pem"


def test_a_package_without_a_credential_stays_with_its_handler(tmp_path, store):
    root = tmp_path / "folder"
    ole = embedded(tmp_path, {"\x01Ole10Native": packaged("notes.txt", b"nothing here")})
    word(root / "design.docx", {"word/embeddings/oleObject1.bin": ole,
                                "docProps/core.xml": "<core/>"})
    b.write(root / "dump.zip", zipped({"a.txt": "x", "inner.zip": zipped({"b.txt": "y"})}))
    job, ledger = entry(store, root)
    assert [(e["state"], e["member"]) for e in ledger.values()] == [("claimed", None)] * 2
    assert ledger["dump.zip"]["members_checked"] == 3
    # The parts of the Word package and the file in the embedded object.
    assert ledger["design.docx"]["members_checked"] == 5
    assert coverage(store, job)["members"] == {
        "checked": 8, "files_excluded_through_a_member": 0}


def test_a_large_member_is_checked_like_a_small_one(tmp_path, store, monkeypatch):
    monkeypatch.setattr(packages, "_HELD_BYTES", 16)
    root = tmp_path / "folder"
    b.write(root / "dump.zip", zipped({"log.txt": "x" * 100 + "\n" + s.pem()}))
    _, ledger = entry(store, root)
    assert ledger["dump.zip"]["member"] == "log.txt"


@pytest.mark.parametrize(("limit", "value"), [("_TOTAL_BYTES", 64), ("_MEMBERS", 1), ("_DEPTH", 0)])
def test_an_archive_that_cannot_be_checked_whole_reaches_no_handler(
        tmp_path, store, monkeypatch, limit, value):
    monkeypatch.setattr(packages, limit, value)
    root = tmp_path / "folder"
    b.write(root / "dump.zip", zipped({"a.txt": "x" * 100, "inner.zip": zipped({"b.txt": "y"})}))
    _, ledger = entry(store, root)
    assert ledger["dump.zip"]["state"] == "unhandled"
    assert ledger["dump.zip"]["reason"] == "credential check failed: UncheckedMember"


def test_a_damaged_member_reaches_no_handler(tmp_path, store):
    root = tmp_path / "folder"
    data = bytearray(zipped({"a.txt": "widget " * 50}))
    data[40:44] = b"\xff\xff\xff\xff"
    b.write(root / "dump.zip", bytes(data))
    _, ledger = entry(store, root)
    assert ledger["dump.zip"]["state"] == "unhandled"
    assert ledger["dump.zip"]["reason"].startswith("credential check failed: ")


def test_an_encrypted_archive_keeps_its_own_reason(tmp_path, store):
    root = tmp_path / "folder"
    b.encrypted_zip(root / "locked.zip")
    _, ledger = entry(store, root)
    assert ledger["locked.zip"]["reason"].startswith("encrypted ZIP")
