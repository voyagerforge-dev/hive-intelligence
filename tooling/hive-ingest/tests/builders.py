"""Synthetic files for the tests. Every byte here is invented; no client file is involved."""
from __future__ import annotations

import hashlib
import struct
import zipfile
from pathlib import Path

from msoffcrypto.format.ooxml import OOXMLFile
from openpyxl import Workbook
from pypdf import PdfWriter

_CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"

MAIN_PARTS = {
    "docx": ("word/document.xml",
             "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"),
    "xlsx": ("xl/workbook.xml",
             "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"),
    "pptx": ("ppt/presentation.xml",
             "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"),
    "vsdx": ("visio/document.xml", "application/vnd.ms-visio.drawing.main+xml"),
}


def zip_file(path: Path, members: dict[str, bytes | str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for name, data in members.items():
            z.writestr(name, data)
    return path


def office(path: Path, kind: str) -> Path:
    part, content_type = MAIN_PARTS[kind]
    types = (
        f'<?xml version="1.0"?><Types xmlns="{_CT_NS}">'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="/{part}" ContentType="{content_type}"/></Types>'
    )
    return zip_file(path, {"[Content_Types].xml": types, part: "<root/>"})


def encrypted_zip(path: Path) -> Path:
    """A ZIP whose one member carries the encryption flag, which `zipfile` cannot write."""
    zip_file(path, {"secret.txt": "x"})
    data = bytearray(path.read_bytes())
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        at = data.index(signature) + offset
        data[at] |= 0x1
    path.write_bytes(bytes(data))
    return path


_FREE, _END, _FATSECT, _NOSTREAM = 0xFFFFFFFF, 0xFFFFFFFE, 0xFFFFFFFD, 0xFFFFFFFF


def _directory_entry(name: str, kind: int, right: int = _NOSTREAM, child: int = _NOSTREAM,
                     clsid: bytes = bytes(16), start: int = _END, size: int = 0) -> bytes:
    encoded = name.encode("utf-16-le")
    return struct.pack(
        "<64sHBBIII16sIQQIQ",
        encoded.ljust(64, b"\0"), len(encoded) + 2, kind, 1,
        _NOSTREAM, right, child, clsid, 0, 0, 0, start, size,
    )


def compound_file(path: Path, streams: list[str] | dict[str, bytes],
                  clsid: bytes = bytes(16)) -> Path:
    """A minimal OLE compound file: a header, one FAT sector, a directory and the streams.

    A list names empty streams. Content is padded to 4096 bytes or more, which keeps a stream
    out of the mini stream.
    """
    contents = streams if isinstance(streams, dict) else dict.fromkeys(streams, b"")
    ordered = sorted(contents, key=lambda s: (len(s), s.upper()))
    directory_sectors = len(ordered) // 4 + 1
    fat = [_FATSECT]

    def chain(sectors: int) -> int:
        first = len(fat)
        fat.extend([*range(first + 1, first + sectors), _END])
        return first

    chain(directory_sectors)
    entries = [_directory_entry("Root Entry", 5, child=1 if ordered else _NOSTREAM, clsid=clsid)]
    bodies = []
    for number, name in enumerate(ordered, 1):
        right = number + 1 if number < len(ordered) else _NOSTREAM
        data = contents[name]
        if data:
            data = data.ljust(max(4096, -(-len(data) // 512) * 512), b"\0")
            bodies.append(data)
        start = chain(len(data) // 512) if data else _END
        entries.append(_directory_entry(name, 2, right=right, start=start, size=len(data)))
    while len(entries) % 4:
        entries.append(bytes(128))
    fat += [_FREE] * (128 - len(fat))
    header = struct.pack(
        "<8s16sHHHHH6sIIIIIIIII",
        bytes.fromhex("d0cf11e0a1b11ae1"), bytes(16), 0x3E, 3, 0xFFFE, 9, 6, bytes(6),
        0, 1, 1, 0, 4096, _END, 0, _END, 0,
    )
    difat = struct.pack("<109I", 0, *([_FREE] * 108))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + difat + struct.pack("<128I", *fat) + b"".join(entries)
                     + b"".join(bodies))
    return path


def word(path: Path, encrypted: bool) -> Path:
    """A Word 97 file as far as its FIB base, whose bit 0x0100 is fEncrypted [MS-DOC 2.5.2]."""
    fib = struct.pack("<5HHHIBBHHII", 0xA5EC, 0xC1, 0, 0x409, 0,
                      0x0100 if encrypted else 0, 0xBF, 0, 0, 0, 0, 0, 0, 0)
    return compound_file(path, {"WordDocument": fib})


def xor_verifier(password: str) -> int:
    """CreatePasswordVerifier_Method1 of [MS-OFFCRYPTO] 2.3.7.1."""
    verifier = 0
    for byte in reversed([len(password), *password.encode("ascii")]):
        verifier = (((verifier >> 14) & 1) | ((verifier << 1) & 0x7FFF)) ^ byte
    return verifier ^ 0xCE4B


def excel(path: Path, password: str | None, stream: str = "Workbook") -> Path:
    """Workbook globals: BOF, an XOR obfuscation FILEPASS when there is a password, and EOF.

    BIFF8 (`Workbook`) opens FILEPASS with an encryption type; BIFF5 (`Book`) has none.
    """
    def record(number: int, body: bytes) -> bytes:
        return struct.pack("<HH", number, len(body)) + body

    records = record(0x0809, struct.pack("<HH", 0x0600 if stream == "Workbook" else 0x0500, 5)
                     + bytes(12))
    if password is not None:
        kind = struct.pack("<H", 0) if stream == "Workbook" else b""
        records += record(0x002F, kind + struct.pack("<HH", 0x1234, xor_verifier(password)))
    return compound_file(path, {stream: records + record(0x000A, b"")})


def _rc4(key: bytes, data: bytes) -> bytes:
    state, j = list(range(256)), 0
    for i in range(256):
        j = (j + state[i] + key[i % len(key)]) % 256
        state[i], state[j] = state[j], state[i]
    out, i, j = bytearray(), 0, 0
    for byte in data:
        i = (i + 1) % 256
        j = (j + state[i]) % 256
        state[i], state[j] = state[j], state[i]
        out.append(byte ^ state[(state[i] + state[j]) % 256])
    return bytes(out)


def _crypto_api_info(password: str) -> bytes:
    """A 128-bit RC4 CryptoAPI EncryptionInfo with its password verifier [MS-OFFCRYPTO 2.3.5]."""
    salt, verifier = bytes(range(16)), bytes(range(16, 32))
    initial = hashlib.sha1(salt + password.encode("utf-16-le")).digest()
    key = hashlib.sha1(initial + bytes(4)).digest()[:16]
    sealed = _rc4(key, verifier + hashlib.sha1(verifier).digest())
    header = struct.pack("<8I", 0x04, 0, 0x6801, 0x8004, 128, 1, 0, 0) + bytes(2)
    return (struct.pack("<HHII", 2, 2, 0x04, len(header)) + header
            + struct.pack("<I", 16) + salt + sealed[:16] + struct.pack("<I", 20) + sealed[16:])


def powerpoint(path: Path, password: str | None) -> Path:
    """A current user atom, the user edit it points at and the persist directory [MS-PPT 2.3].

    Only an encrypted presentation's user edit names a CryptSession10Container, which makes
    the atom 0x20 bytes long instead of 0x1C.
    """
    def record(version: int, kind: int, body: bytes) -> bytes:
        return struct.pack("<HHI", version, kind, len(body)) + body

    token = 0xE391C05F if password is None else 0xF3D1C4DF
    current = record(0, 0x0FF6, struct.pack("<IIIHHBBHI", 0x14, token, 0, 0, 0x03F4, 3, 0, 0, 8))
    session = b"" if password is None else struct.pack("<I", 1)
    directory_at = 8 + 0x1C + len(session)
    edit = record(0, 0x0FF5, struct.pack("<IHBBIIIIHH", 0, 0, 0, 3, 0, directory_at, 1, 2, 0, 0)
                  + session)
    # One persist object, id 1, which follows this 16-byte directory.
    document = edit + record(0, 0x1772, struct.pack("<II", 1 | 1 << 20, directory_at + 16))
    if password is not None:
        document += record(0x000F, 0x2F14, _crypto_api_info(password))
    return compound_file(path, {"Current User": current, "PowerPoint Document": document})


def locked_pdf(path: Path, user_password: str, algorithm: str = "AES-256") -> Path:
    """A one-page PDF with an /Encrypt dictionary. An empty user password leaves it readable."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.encrypt(user_password=user_password, owner_password="owner", algorithm=algorithm)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        writer.write(handle)
    return path


def titled_pdf(path: Path, title: str) -> Path:
    """An unprotected one-page PDF whose title is written into the file as plain text."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.add_metadata({"/Title": title})
    with path.open("wb") as handle:
        writer.write(handle)
    return path


def locked_office(path: Path, kind: str, password: str) -> Path:
    """An Office package inside an encrypted compound file [MS-OFFCRYPTO 2.3.4].

    msoffcrypto writes a package under 4096 bytes wrongly, so the package is padded past that.
    """
    plain = office(path.with_name(path.name + ".plain"), kind)
    with zipfile.ZipFile(plain, "a") as package:
        package.writestr("padding.bin", bytes(5000))
    with plain.open("rb") as source, path.open("wb") as target:
        OOXMLFile(source).encrypt(password, target)
    plain.unlink()
    return path


def write(path: Path, data: bytes | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    return path


PDF = b"%PDF-1.7\n1 0 obj<<>>endobj\n%%EOF\n"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(24)
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + bytes(24)
EMF = struct.pack("<II", 1, 88) + bytes(32) + b" EMF" + bytes(40)
WMF = bytes.fromhex("d7cdc69a") + bytes(32)
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + bytes(16)
ONENOTE = bytes.fromhex("e4525c7b8cd8a74daeb15378d02996d3") + bytes(32)
MPP_CLSID = bytes.fromhex("3a8fb774c8c8d111be1100c04fb6faf1")


def workbook(path: Path, sheets: dict[str, list[list[object]]]) -> Path:
    """A real XLSX whose sheets hold the given rows."""
    book = Workbook()
    book.remove(book.active)
    for title, rows in sheets.items():
        sheet = book.create_sheet(title)
        for row in rows:
            sheet.append(row)
    path.parent.mkdir(parents=True, exist_ok=True)
    book.save(path)
    return path


# Invented headers. The first reads as a field mapping to code; the other two do not.
MAPPING_ROWS = [["Source Field", "Target Field", "Rule"], ["widgetId", "WidgetKey", "copy"]]
UNCLEAR_ROWS = [["Gadget", "Cog", "Colour"], ["g-1", "c-9", "teal"]]
SCRIPT_ROWS = [["Step", "Action", "Expected Result"], [1, "Open the widget", "It opens"]]


class FakeJev:
    """A System One client that answers each Choice from `reply(state)`.

    `reply` returns (choice, probability), an exception to raise, or a raw response dict.
    """

    def __init__(self, reply):
        self.reply = reply
        self.asked: list[tuple[dict, dict]] = []

    def __call__(self):
        return self

    def ask(self, state, questions, *, model):
        ((qid, question),) = questions.items()
        self.asked.append((state, question))
        answer = self.reply(state)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, dict):
            return answer
        choice, probability = answer
        others = [o for o in question["criteria"] if o != choice]
        probabilities = {o: (1 - probability) / len(others) for o in others}
        probabilities[choice] = probability
        return {"model": model, "answers": {qid: {
            "type": "choice", "choice": choice, "probabilities": probabilities,
            "confidence": probability}}}


class BatchJev:
    """A System One client that answers each Choice of a request from `reply(question, state)`.

    `reply` returns (choice, probability) or an exception to raise.
    """

    def __init__(self, reply):
        self.reply = reply
        self.asked: list[tuple[dict, dict]] = []

    def __call__(self):
        return self

    def ask(self, state, questions, *, model):
        self.asked.append((state, questions))
        answers = {}
        for qid, question in questions.items():
            given = self.reply(question, state)
            if isinstance(given, Exception):
                raise given
            choice, probability = given
            others = [o for o in question["criteria"] if o != choice]
            probabilities = {o: (1 - probability) / len(others) for o in others}
            probabilities[choice] = probability
            answers[qid] = {"type": "choice", "choice": choice, "probabilities": probabilities,
                            "confidence": probability}
        return {"model": model, "answers": answers}


def no_jev():
    raise AssertionError("this test must not reach Jev")
