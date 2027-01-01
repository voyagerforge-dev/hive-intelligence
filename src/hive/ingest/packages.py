"""The credential check of what a ZIP archive or an Office package holds.

An Office package is a ZIP archive: its parts, its embedded files, its custom XML, its document
properties and its embedded objects are all members. Each member gets the check that a file of the
folder gets (`credentials.find_credential`). An archive inside an archive is opened, and so is an
embedded object, which is a compound file that may hold a whole file.

A file that cannot be checked whole raises, so that it reaches no handler. A member with the
encryption flag is the one exception: nothing can read it, and the scan leaves an encrypted
archive to the catch-all.
"""
from __future__ import annotations

import io
import mmap
import shutil
import struct
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import IO

import olefile

from hive.ingest.credentials import find_credential

_ZIP = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
_OLE = bytes.fromhex("d0cf11e0a1b11ae1")
# A larger member is written to a temporary file and searched there.
_HELD_BYTES = 8 * 1024 * 1024
# Of one file of the folder, with everything that it holds. More is a decompression bomb.
_TOTAL_BYTES = 16 * 1024 * 1024 * 1024
_MEMBERS = 100_000
_DEPTH = 5
_PACKAGED = "\x01Ole10Native"

Data = bytes | mmap.mmap


class UncheckedMember(Exception):
    """A member that the check cannot read, or that is past a limit."""


@dataclass(frozen=True)
class Inside:
    """`member` names the credential member: the path inside the archive, and `!` before the
    path inside each archive or object that it holds."""

    kind: str | None
    member: str | None
    checked: int


class _Walk:
    def __init__(self) -> None:
        self.checked = self.bytes = 0

    def count(self, size: int) -> None:
        self.checked += 1
        self.bytes += size
        if self.checked > _MEMBERS or self.bytes > _TOTAL_BYTES:
            raise UncheckedMember("the archive holds more than the check reads")

    def archive(self, stream: IO[bytes], depth: int) -> tuple[str, str] | None:
        """(kind, member) of the first credential member."""
        with zipfile.ZipFile(stream) as archive:
            for info in archive.infolist():
                if info.is_dir() or info.flag_bits & 0x1:
                    continue
                self.count(info.file_size)
                name = PureWindowsPath(info.filename).name
                with archive.open(info) as member:
                    if info.file_size <= _HELD_BYTES:
                        found = self.content(member.read(), name, depth)
                    else:
                        found = self.spooled(member, name, depth)
                if found:
                    kind, below = found
                    return kind, info.filename + (f"!{below}" if below else "")
        return None

    def spooled(self, member: IO[bytes], name: str, depth: int) -> tuple[str, str] | None:
        with tempfile.TemporaryFile() as held:
            shutil.copyfileobj(member, held)
            held.flush()
            with mmap.mmap(held.fileno(), 0, access=mmap.ACCESS_READ) as data:
                return self.content(data, name, depth)

    def content(self, data: Data, name: str, depth: int) -> tuple[str, str] | None:
        """(kind, the path below this member, empty for the member itself)."""
        kind = find_credential(data, name)
        if kind:
            return kind, ""
        head = bytes(data[:8])
        if not (head.startswith(_ZIP) or head == _OLE):
            return None
        if depth >= _DEPTH:
            raise UncheckedMember("archives are nested too deep")
        # `mmap` reads and seeks as a file does.
        stream: IO[bytes] = io.BytesIO(data) if isinstance(data, bytes) else data  # type: ignore[assignment]
        stream.seek(0)
        if head == _OLE:
            return self.compound(stream, depth + 1)
        return self.archive(stream, depth + 1)

    def compound(self, stream: IO[bytes], depth: int) -> tuple[str, str] | None:
        """The streams of an embedded object. A file that was dropped into a document is held
        in a package stream."""
        with olefile.OleFileIO(stream) as ole:
            for path in ole.listdir(streams=True, storages=False):
                data = ole.openstream(path).read()
                shown = "/".join("".join(c for c in part if c.isprintable()) for part in path)
                packaged = _packaged(data) if path[-1] == _PACKAGED else None
                if packaged:
                    shown, data = packaged
                    self.count(len(data))
                found = self.content(data, PureWindowsPath(shown).name, depth)
                if found:
                    kind, below = found
                    return kind, shown + (f"!{below}" if below else "")
        return None


def _packaged(data: bytes) -> tuple[str, bytes] | None:
    """(name, content) of the file in an `Ole10Native` stream [MS-OLEDS 2.3.6], or None when the
    stream does not have that shape."""
    def text(at: int) -> tuple[str, int]:
        end = data.index(b"\0", at)
        return data[at:end].decode("cp1252", "replace"), end + 1

    try:
        label, at = text(6)
        source, at = text(at)
        (skipped,) = struct.unpack_from("<I", data, at + 4)
        at += 8 + skipped
        (size,) = struct.unpack_from("<I", data, at)
    except (ValueError, struct.error):
        return None
    content = data[at + 4: at + 4 + size]
    if len(content) != size:
        return None
    return PureWindowsPath(label or source).name or "object", content


def _check(stream: IO[bytes]) -> Inside:
    walk = _Walk()
    if not stream.read(4).startswith(_ZIP):
        return Inside(None, None, 0)
    stream.seek(0)
    try:
        zipfile.ZipFile(stream).close()
    except Exception:  # noqa: BLE001 - not a readable archive: the scan names that defect
        return Inside(None, None, 0)
    stream.seek(0)
    found = walk.archive(stream, 0)
    kind, member = found if found else (None, None)
    return Inside(kind, member, walk.checked)


def check_file(path: Path) -> Inside:
    """The check of a file of the folder. A file that is no ZIP archive holds nothing."""
    with path.open("rb") as handle:
        return _check(handle)


def check_bytes(data: bytes) -> Inside:
    return _check(io.BytesIO(data))
