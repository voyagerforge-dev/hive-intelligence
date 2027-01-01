"""What a file is, read from its content. The extension only breaks a tie between text formats.

`detect` never decides which handler takes a file. It names the format, says what it saw, and
names a defect (empty, corrupt, encrypted) when the content cannot be what it announces or
cannot be read without a password. A file that is protected but opens with a default password
is not a defect, and its evidence says so. The handlers decide from that.
"""
from __future__ import annotations

import codecs
import io
import json
import mmap
import re
import struct
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import IO
from xml.etree import ElementTree

import msoffcrypto
import olefile
from msoffcrypto.exceptions import DecryptionError, InvalidKeyError
from msoffcrypto.method.xor_obfuscation import DocumentXOR
from pypdf import PasswordType, PdfReader

from hive.ingest.opc import open_xml_stream, resolve_part

# How much of a file is enough to name a text format.
SAMPLE_BYTES = 64 * 1024
# A package's own table of contents is small. A larger one is a decompression bomb.
PACKAGE_PART_BYTES = 4 * 1024 * 1024
# Text that must be parsed whole (JSON) or searched to its end (ZPL) is read up to here.
FULL_TEXT_BYTES = 64 * 1024 * 1024
# Bounded header inspection for MySQL information_schema.COLUMNS workbooks.
_INFO_SCHEMA_REQUIRED = frozenset({"table_schema", "table_name", "column_name", "data_type"})
_INFO_SCHEMA_MAX_SHEETS = 64
_INFO_SCHEMA_MAX_ROWS = 10
_INFO_SCHEMA_SHEET_BYTES = 1 * 1024 * 1024
_INFO_SCHEMA_SST_BYTES = 64 * 1024 * 1024
_WORKSHEET_PATH_RE = re.compile(r"xl/worksheets/sheet(\d+)\.xml$")


@dataclass(frozen=True)
class Detection:
    format: str
    evidence: tuple[str, ...]
    defect: str | None = None


# -- extensions ---------------------------------------------------------------------------------

MARKDOWN_EXTENSIONS = frozenset({".md", ".markdown"})

_EXTENSIONS: dict[str, frozenset[str]] = {
    ext: frozenset(formats.split())
    for ext, formats in {
        ".docx": "docx", ".docm": "docx", ".dotx": "docx", ".dotm": "docx",
        ".xlsx": "xlsx information-schema-xlsx", ".xlsm": "xlsx information-schema-xlsx",
        ".xltx": "xlsx information-schema-xlsx", ".xltm": "xlsx information-schema-xlsx",
        ".xlsb": "xlsb",
        ".pptx": "pptx", ".pptm": "pptx", ".ppsx": "pptx", ".potx": "pptx",
        ".vsdx": "vsdx", ".vsdm": "vsdx", ".vstx": "vsdx", ".vssx": "vsdx",
        ".odt": "odt", ".ods": "ods", ".odp": "odp",
        ".doc": "doc", ".dot": "doc", ".xls": "xls", ".ppt": "ppt", ".vsd": "vsd",
        ".msg": "msg", ".mpp": "mpp", ".one": "onenote",
        ".pdf": "pdf",
        ".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".gif": "gif", ".bmp": "bmp",
        ".tif": "tiff", ".tiff": "tiff", ".webp": "webp", ".heic": "heif", ".heif": "heif",
        ".emf": "emf", ".wmf": "wmf", ".svg": "svg",
        ".mp4": "mp4", ".m4v": "mp4", ".m4a": "m4a", ".mov": "quicktime mp4",
        ".mkv": "matroska", ".webm": "matroska", ".avi": "avi", ".wav": "wav",
        ".mp3": "mp3", ".ogg": "ogg", ".flac": "flac",
        ".zip": "zip", ".jar": "zip", ".gz": "gzip", ".tgz": "gzip", ".7z": "7z",
        ".rar": "rar", ".tar": "tar",
        ".html": "html", ".htm": "html", ".mhtml": "mhtml", ".mht": "mhtml",
        ".md": "markdown", ".markdown": "markdown",
        ".txt": "text velocity zpl sql-ddl",
        ".csv": "csv", ".tsv": "csv",
        ".json": "json openapi swagger json-schema postman-collection postman-environment",
        ".yaml": "text openapi swagger", ".yml": "text openapi swagger",
        ".xml": "xml xsd wsdl bpmn drawio svg html",
        ".xsd": "xsd", ".wsdl": "wsdl", ".bpmn": "bpmn", ".drawio": "drawio xml",
        ".sql": "sql sql-ddl", ".ddl": "sql sql-ddl",
        ".vm": "velocity zpl", ".vtl": "velocity zpl", ".zpl": "zpl",
    }.items()
}

_TEXT_FORMATS = frozenset({
    "text", "markdown", "csv", "html", "mhtml", "json", "openapi", "swagger", "json-schema",
    "postman-collection", "postman-environment", "xml", "xsd", "wsdl", "bpmn", "drawio", "svg",
    "sql", "sql-ddl", "velocity", "zpl",
})


def extension_mismatch(name: str, fmt: str) -> str | None:
    """A note when the name promises something the content is not.

    A text format under an extension nothing here knows (`.log`, `.properties`) is not a
    mismatch, because that extension promises nothing. A binary format under it is.
    """
    ext = PurePosixPath(name).suffix.lower()
    expected = _EXTENSIONS.get(ext)
    if expected is None:
        if fmt in _TEXT_FORMATS or fmt in {"binary", "empty", "ole", "opc"}:
            return None
    elif fmt in expected:
        return None
    return f"extension {ext or '(none)'} does not match detected format {fmt}"


# -- passwords ----------------------------------------------------------------------------------

# Excel encrypts a workbook that is only protected with this password, and opens it unasked.
EXCEL_PASSWORD = "VelvetSweatshop"
_POWERPOINT_PASSWORD = "/01Hannes Ruescher/01"
_FILEPASS, _EOF = 0x002F, 0x000A
_READABLE = "protected but readable"


def _protected(fmt: str, evidence: tuple[str, ...], opens_with: str | None) -> Detection:
    """A password-protected file: readable when a default password opens it, else a defect."""
    if opens_with:
        return Detection(fmt, (*evidence, f"{_READABLE}: opens with {opens_with}"))
    return Detection(fmt, evidence, "encrypted file: it cannot be read without a password")


def protected_but_readable(evidence: Iterable[object]) -> bool:
    """Whether the evidence of a detection says that a default password opens the file."""
    return any(str(e).startswith(_READABLE) for e in evidence)


def _filepass(path: Path, stream: str) -> bytes | None:
    """The FILEPASS record of the workbook globals, or None when the workbook has none."""
    with olefile.OleFileIO(path) as ole, ole.openstream(stream) as records:
        while True:
            number, size = struct.unpack("<HH", records.read(4))
            body = records.read(size)
            if len(body) != size:
                raise ValueError("the workbook stream ends inside a record")
            if number in (_FILEPASS, _EOF):
                return body if number == _FILEPASS else None


def _password_opens(path: Path, password: str) -> bool:
    try:
        with path.open("rb") as handle:
            office = msoffcrypto.OfficeFile(handle)
            office.load_key(password=password)
            return office.key is not None
    except (InvalidKeyError, DecryptionError):
        return False


def _excel_password_opens(path: Path, stream: str, filepass: bytes) -> bool:
    # msoffcrypto reads BIFF8 only. A BIFF5 `Book` has XOR obfuscation: a key and a verifier.
    if stream == "Book":
        return DocumentXOR.verifypw(EXCEL_PASSWORD, struct.unpack("<2H", filepass)[1])
    return _password_opens(path, EXCEL_PASSWORD)


def _legacy_office(path: Path, fmt: str, stream: str, evidence: tuple[str, ...]) -> Detection:
    """A binary Word, Excel or PowerPoint file, which keeps its stream names when encrypted."""
    opens_with = None
    try:
        if fmt == "xls":
            filepass = _filepass(path, stream)
            if filepass is None:
                return Detection(fmt, evidence)
            marker = "FILEPASS record"
            if _excel_password_opens(path, stream, filepass):
                opens_with = "Excel's default password"
        else:
            with path.open("rb") as handle:
                if not msoffcrypto.OfficeFile(handle).is_encrypted():
                    return Detection(fmt, evidence)
            if fmt == "doc":
                marker = "FIB fEncrypted flag"
            else:
                marker = "CryptSession10Container"
                if _password_opens(path, _POWERPOINT_PASSWORD):
                    opens_with = "PowerPoint's default password"
    except Exception as error:  # noqa: BLE001 - the parsers raise many types on hostile bytes
        return Detection(fmt, evidence,
                         f"corrupt file: cannot tell if it is encrypted: {_describe(error)}")
    return _protected(fmt, (*evidence, marker), opens_with)


def _encrypted_package(path: Path, evidence: tuple[str, ...]) -> Detection:
    """An Office package inside an encrypted compound file, named by what it decrypts to."""
    plain = io.BytesIO()
    try:
        with path.open("rb") as handle:
            office = msoffcrypto.OfficeFile(handle)
            office.load_key(password=EXCEL_PASSWORD, verify_password=True)
            office.decrypt(plain)
    except Exception:  # noqa: BLE001 - whatever stops the default password, the file stays closed
        return _protected("encrypted-office", evidence, None)
    inner = _zip(plain, catalog=False)
    opened = _protected(inner.format, (*evidence, *inner.evidence), "Excel's default password")
    return Detection(opened.format, opened.evidence, inner.defect)


def _pdf(path: Path) -> Detection:
    evidence = ("PDF header",)
    # The trailer that names the encryption dictionary is never compressed.
    with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
        if data.find(b"/Encrypt") < 0:
            return Detection("pdf", evidence)
    try:
        with path.open("rb") as handle:
            reader = PdfReader(handle)
            if not reader.is_encrypted:
                return Detection("pdf", evidence)
            opened = reader.decrypt("") != PasswordType.NOT_DECRYPTED
    except Exception as error:  # noqa: BLE001 - pypdf raises many types on hostile bytes
        return Detection("pdf", evidence,
                         f"corrupt or encrypted PDF: /Encrypt cannot be opened: {_describe(error)}")
    return _protected("pdf", (*evidence, "/Encrypt dictionary"),
                      "the empty user password" if opened else None)


# -- containers ---------------------------------------------------------------------------------

_OPC_MAIN = (
    ("docx", ("wordprocessingml.document.main", "wordprocessingml.template.main",
              "ms-word.document.macroenabled.main",
              "ms-word.template.macroenabledtemplate.main")),
    ("xlsb", ("ms-excel.sheet.binary.macroenabled.main",)),
    ("xlsx", ("spreadsheetml.sheet.main", "spreadsheetml.template.main",
              "ms-excel.sheet.macroenabled.main", "ms-excel.template.macroenabled.main")),
    ("pptx", ("presentationml.presentation.main", "presentationml.slideshow.main",
              "presentationml.template.main", "ms-powerpoint.presentation.macroenabled.main",
              "ms-powerpoint.slideshow.macroenabled.main",
              "ms-powerpoint.template.macroenabled.main")),
    ("vsdx", ("ms-visio.drawing.main", "ms-visio.drawing.macroenabled.main",
              "ms-visio.template", "ms-visio.stencil")),
)

_ODF = {
    "application/vnd.oasis.opendocument.text": "odt",
    "application/vnd.oasis.opendocument.spreadsheet": "ods",
    "application/vnd.oasis.opendocument.presentation": "odp",
}


def _zip(path: Path | IO[bytes], *, catalog: bool = True) -> Detection:
    magic = "ZIP signature"
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            names = {m.filename for m in members}
            if any(m.flag_bits & 0x1 for m in members):
                return Detection("zip", (magic, "member with the encryption flag"),
                                 "encrypted ZIP: its members cannot be read without a password")
            if "[Content_Types].xml" in names:
                return _opc(archive, names, catalog)
            if "mimetype" in names:
                with archive.open("mimetype") as member:
                    declared = member.read(200).decode("ascii", "replace").strip()
                if declared in _ODF:
                    return Detection(_ODF[declared], (magic, f"mimetype member {declared}"))
    except Exception as error:  # noqa: BLE001 - zipfile raises many types on hostile bytes
        return Detection("zip", (magic,), f"corrupt ZIP container: {_describe(error)}")
    return Detection("zip", (magic, f"{len(members)} members, no [Content_Types].xml"))


def _xml_local(tag: str) -> str:
    return tag.rpartition("}")[2]


def _read_opc_xml(archive: zipfile.ZipFile, name: str, max_bytes: int) -> ElementTree.Element:
    raw, stream = open_xml_stream(archive, name, max_bytes)
    try:
        chunks: list[bytes] = []
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        raw.close()
    return ElementTree.fromstring(b"".join(chunks))


def _xlsx_sheet_parts(archive: zipfile.ZipFile, names: set[str]) -> list[tuple[str, str]]:
    """Return up to `_INFO_SCHEMA_MAX_SHEETS` `(sheet_name, member_path)` entries."""
    workbook_part = "xl/workbook.xml"
    if "_rels/.rels" in names:
        rels_root = _read_opc_xml(archive, "_rels/.rels", PACKAGE_PART_BYTES)
        for rel in rels_root:
            if (_xml_local(rel.tag) == "Relationship"
                    and rel.get("Type", "").endswith("/officeDocument")
                    and rel.get("TargetMode") != "External"):
                candidate = resolve_part("_rels/.rels", rel.get("Target", ""))
                if candidate in names:
                    workbook_part = candidate
                    break

    if workbook_part in names:
        wb_root = _read_opc_xml(archive, workbook_part, PACKAGE_PART_BYTES)
        directory, _, wb_name = workbook_part.rpartition("/")
        rels_part = f"{directory}/_rels/{wb_name}.rels" if directory else f"_rels/{wb_name}.rels"
        rels: dict[str, str] = {}
        if rels_part in names:
            rels_root = _read_opc_xml(archive, rels_part, PACKAGE_PART_BYTES)
            for rel in rels_root:
                if _xml_local(rel.tag) != "Relationship" or rel.get("TargetMode") == "External":
                    continue
                rid = rel.get("Id", "")
                target = rel.get("Target", "")
                if rid and target:
                    rels[rid] = resolve_part(workbook_part, target)
        sheets: list[tuple[str, str]] = []
        for elem in wb_root.iter():
            if _xml_local(elem.tag) != "sheet":
                continue
            sheet_name = elem.get("name", "").strip() or f"sheet{len(sheets) + 1}"
            rid = ""
            for attr_key, attr_val in elem.attrib.items():
                if _xml_local(attr_key) == "id":
                    rid = attr_val
                    break
            part = rels.get(rid, "")
            if part and part in names:
                sheets.append((sheet_name, part))
                if len(sheets) >= _INFO_SCHEMA_MAX_SHEETS:
                    break
        if sheets:
            return sheets

    numbered: list[tuple[int, str]] = []
    for name in names:
        match = _WORKSHEET_PATH_RE.fullmatch(name)
        if match:
            numbered.append((int(match.group(1)), name))
    return [(f"sheet{num}", part) for num, part in sorted(numbered)[:_INFO_SCHEMA_MAX_SHEETS]]


def _peek_xlsx_rows(
    archive: zipfile.ZipFile, part: str
) -> list[list[tuple[str, int | str]]]:
    """Stream up to `_INFO_SCHEMA_MAX_ROWS` non-empty rows from one worksheet."""
    rows: list[list[tuple[str, int | str]]] = []
    raw, stream = open_xml_stream(archive, part, _INFO_SCHEMA_SHEET_BYTES)
    try:
        for _event, elem in ElementTree.iterparse(stream, events=("end",)):
            if _xml_local(elem.tag) != "row":
                continue
            row: list[tuple[str, int | str]] = []
            for child in elem:
                if _xml_local(child.tag) != "c":
                    continue
                kind = child.get("t", "")
                if kind == "inlineStr":
                    text = "".join(
                        node.text
                        for node in child.iter()
                        if _xml_local(node.tag) == "t" and node.text is not None
                    ).strip()
                    if text:
                        row.append(("text", text))
                    continue
                v_text = ""
                for sub in child:
                    if _xml_local(sub.tag) == "v" and sub.text is not None:
                        v_text = sub.text.strip()
                        break
                if not v_text:
                    continue
                if kind == "s":
                    try:
                        row.append(("s", int(v_text)))
                    except ValueError:
                        continue
                else:
                    row.append(("text", v_text))
            elem.clear()
            if row:
                rows.append(row)
                if len(rows) >= _INFO_SCHEMA_MAX_ROWS:
                    break
    finally:
        raw.close()
    return rows


def _resolve_shared_strings(
    archive: zipfile.ZipFile, part: str, needed: set[int]
) -> dict[int, str]:
    """Stream `xl/sharedStrings.xml` only up to `max(needed)` and return `{index: text}`."""
    if not needed:
        return {}
    limit = max(needed)
    found: dict[int, str] = {}
    idx = 0
    raw, stream = open_xml_stream(archive, part, _INFO_SCHEMA_SST_BYTES)
    try:
        for _event, elem in ElementTree.iterparse(stream, events=("end",)):
            if _xml_local(elem.tag) != "si":
                continue
            if idx in needed:
                found[idx] = "".join(
                    node.text
                    for node in elem.iter()
                    if _xml_local(node.tag) == "t" and node.text is not None
                ).strip()
            elem.clear()
            idx += 1
            if idx > limit:
                break
    finally:
        raw.close()
    return found


def _detect_information_schema_xlsx(archive: zipfile.ZipFile, names: set[str]) -> str | None:
    """Return the first worksheet name holding MySQL `information_schema.COLUMNS` headers."""
    try:
        sheets = _xlsx_sheet_parts(archive, names)
        if not sheets:
            return None
        pending: list[tuple[str, list[list[tuple[str, int | str]]]]] = []
        needed: set[int] = set()
        for sheet_name, part in sheets:
            rows = _peek_xlsx_rows(archive, part)
            for row in rows:
                inline = {str(val).lower() for kind, val in row if kind == "text"}
                if _INFO_SCHEMA_REQUIRED <= inline:
                    return sheet_name
                for kind, val in row:
                    if kind == "s" and isinstance(val, int) and val >= 0:
                        needed.add(val)
            if rows:
                pending.append((sheet_name, rows))

        if not needed or "xl/sharedStrings.xml" not in names:
            return None
        sst = _resolve_shared_strings(archive, "xl/sharedStrings.xml", needed)
        for sheet_name, rows in pending:
            for row in rows:
                resolved = {
                    (sst.get(val, "") if kind == "s" and isinstance(val, int) else str(val)).lower()
                    for kind, val in row
                }
                if _INFO_SCHEMA_REQUIRED <= resolved:
                    return sheet_name
    except Exception:  # noqa: BLE001 - zipfile and its codecs raise many types on hostile bytes
        return None
    return None


def _opc(archive: zipfile.ZipFile, names: set[str], catalog: bool) -> Detection:
    with archive.open("[Content_Types].xml") as member:
        types = member.read(PACKAGE_PART_BYTES + 1)
    if len(types) > PACKAGE_PART_BYTES:
        raise ValueError(f"[Content_Types].xml is larger than {PACKAGE_PART_BYTES} bytes")
    root = ElementTree.fromstring(types)
    declared = [
        element.get("ContentType", "")
        for element in root
        if element.tag.endswith("}Override")
        and element.get("PartName", "").lstrip("/") in names
    ]
    for fmt, markers in _OPC_MAIN:
        for content_type in declared:
            if any(marker in content_type.lower() for marker in markers):
                if fmt == "xlsx" and catalog:
                    catalog_sheet = _detect_information_schema_xlsx(archive, names)
                    if catalog_sheet is not None:
                        return Detection(
                            "information-schema-xlsx",
                            (
                                "ZIP signature",
                                f"[Content_Types].xml: {content_type}",
                                (
                                    f"MySQL information_schema.COLUMNS headers in worksheet "
                                    f"{catalog_sheet!r}"
                                ),
                            ),
                        )
                return Detection(fmt, ("ZIP signature", f"[Content_Types].xml: {content_type}"))
    return Detection("opc", ("ZIP signature", "[Content_Types].xml names no known main part"))


_OLE_STREAMS = (
    ("EncryptedPackage", "encrypted-office"),
    ("WordDocument", "doc"),
    ("Workbook", "xls"),
    ("Book", "xls"),
    ("PowerPoint Document", "ppt"),
    ("VisioDocument", "vsd"),
    ("__properties_version1.0", "msg"),
)
_MPP_CLSIDS = frozenset({
    "74B78F3A-C8C8-11D1-BE11-00C04FB6FAF1",
    "1A9B6DB0-8D3C-11CF-8E5A-00AA00BDEE8D",
})


def _compound(path: Path) -> Detection:
    magic = "OLE compound file signature"
    try:
        with olefile.OleFileIO(path) as ole:
            names = {entry[0] for entry in ole.listdir(streams=True, storages=True)}
            clsid = (ole.root.clsid or "").upper()
    except Exception as error:  # noqa: BLE001 - olefile raises many types on hostile bytes
        return Detection("ole", (magic,), f"corrupt OLE container: {_describe(error)}")
    for stream, fmt in _OLE_STREAMS:
        if stream in names:
            evidence = (magic, f"stream {stream}")
            if fmt == "encrypted-office":
                return _encrypted_package(path, evidence)
            if fmt in {"doc", "xls", "ppt"}:
                return _legacy_office(path, fmt, stream, evidence)
            return Detection(fmt, evidence)
    if clsid in _MPP_CLSIDS:
        return Detection("mpp", (magic, f"root class id {clsid} (MS Project)"))
    return Detection("ole", (magic, "no known stream"))


# -- magic bytes --------------------------------------------------------------------------------

_PREFIXES: tuple[tuple[bytes, str, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "png", "PNG signature"),
    (b"\xff\xd8\xff", "jpeg", "JPEG signature"),
    (b"GIF87a", "gif", "GIF signature"),
    (b"GIF89a", "gif", "GIF signature"),
    (b"II*\x00", "tiff", "TIFF signature"),
    (b"MM\x00*", "tiff", "TIFF signature"),
    (b"\xd7\xcd\xc6\x9a", "wmf", "placeable WMF signature"),
    (b"\x01\x00\x09\x00\x00\x03", "wmf", "WMF header"),
    (b"\x1a\x45\xdf\xa3", "matroska", "Matroska/WebM signature"),
    (b"OggS", "ogg", "Ogg signature"),
    (b"fLaC", "flac", "FLAC signature"),
    (b"ID3\x02", "mp3", "ID3 tag"),
    (b"ID3\x03", "mp3", "ID3 tag"),
    (b"ID3\x04", "mp3", "ID3 tag"),
    (b"\xff\xfb", "mp3", "MPEG audio frame"),
    (b"\xff\xf3", "mp3", "MPEG audio frame"),
    (b"\x1f\x8b\x08", "gzip", "gzip signature"),
    (b"7z\xbc\xaf\x27\x1c", "7z", "7-Zip signature"),
    (b"Rar!\x1a\x07", "rar", "RAR signature"),
    (bytes.fromhex("e4525c7b8cd8a74daeb15378d02996d3"), "onenote", "OneNote section GUID"),
    (b"SQLite format 3\x00", "sqlite", "SQLite signature"),
    (b"\x7fELF", "executable", "ELF signature"),
)
_RIFF = {b"WEBP": "webp", b"WAVE": "wav", b"AVI ": "avi"}
_IMAGE_BRANDS = frozenset({b"heic", b"heix", b"heif", b"mif1", b"avif"})


def _magic(path: Path, head: bytes) -> Detection | None:
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return _zip(path)
    if head.startswith(bytes.fromhex("d0cf11e0a1b11ae1")):
        return _compound(path)
    for prefix, fmt, name in _PREFIXES:
        if head.startswith(prefix):
            return Detection(fmt, (name,))
    if head.startswith(b"RIFF") and head[8:12] in _RIFF:
        return Detection(_RIFF[head[8:12]], (f"RIFF {head[8:12].decode().strip()} signature",))
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in _IMAGE_BRANDS:
            fmt = "heif"
        else:
            fmt = {b"qt  ": "quicktime", b"M4A ": "m4a"}.get(brand, "mp4")
        return Detection(fmt, (f"ISO media ftyp brand {brand.decode('ascii', 'replace')!r}",))
    if head.startswith(b"\x01\x00\x00\x00") and head[40:44] == b" EMF":
        return Detection("emf", ("EMF header record",))
    if head.startswith(b"BM") and head[6:10] == bytes(4):
        return Detection("bmp", ("BMP header",))
    if head[257:262] == b"ustar":
        return Detection("tar", ("tar header",))
    # A PDF reader accepts the header anywhere in the first kilobyte.
    if b"%PDF-" in head[:1024] and (head.startswith(b"%PDF-") or b"\x00" in head):
        return _pdf(path)
    return None


# -- text ---------------------------------------------------------------------------------------

_UTF16 = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)
# Control bytes that no text file holds. Tab, line feed, form feed, carriage return, the
# DOS end-of-file mark and escape are ordinary.
_CONTROL = bytes(set(range(32)) - {9, 10, 12, 13, 26, 27})


def _text_encoding(sample: bytes, whole: bool) -> str | None:
    """The encoding that reads `sample` as text, or None when it is not text."""
    if sample.startswith(_UTF16):
        return "utf-16"
    if len(sample.translate(None, _CONTROL)) != len(sample):
        return None
    try:
        codecs.getincrementaldecoder("utf-8-sig")().decode(sample, final=whole)
    except UnicodeDecodeError:
        return "cp1252"
    return "utf-8-sig"


def _read_text(path: Path, encoding: str, limit: int) -> str:
    with path.open("rb") as handle:
        return handle.read(limit).decode(encoding, "replace")


_MHTML_VERSION = re.compile(r"^MIME-Version:", re.IGNORECASE | re.MULTILINE)
_MHTML_RELATED = re.compile(r"^Content-Type:\s*multipart/related", re.IGNORECASE | re.MULTILINE)
_HTML_START = re.compile(r"\s*(?:<!--.*?-->\s*)*+(?:<!doctype\s+html|<html[\s>])",
                         re.IGNORECASE | re.DOTALL)
_HTML_TAG = re.compile(r"<(?:html|head|body|div|table|p)[\s/>]", re.IGNORECASE)
_HTML_FRAGMENT = frozenset({"head", "body", "div", "p", "meta"})
_XML_ROOTS: dict[tuple[str, str], str] = {
    ("http://www.w3.org/2001/XMLSchema", "schema"): "xsd",
    ("http://schemas.xmlsoap.org/wsdl/", "definitions"): "wsdl",
    ("http://www.w3.org/ns/wsdl", "description"): "wsdl",
    ("http://www.omg.org/spec/BPMN/20100524/MODEL", "definitions"): "bpmn",
    ("http://www.w3.org/2000/svg", "svg"): "svg",
    ("", "mxfile"): "drawio",
    ("", "mxGraphModel"): "drawio",
    ("", "svg"): "svg",
}


def _xml_root(path: Path) -> tuple[str, str] | None:
    """(namespace, local name) of the root element, reading no further than its start tag."""
    try:
        with path.open("rb") as handle:
            for _, element in ElementTree.iterparse(handle, events=("start",)):
                namespace, _, local = element.tag.rpartition("}")
                return namespace.removeprefix("{"), local
    except (ElementTree.ParseError, ValueError, LookupError):
        return None
    return None


def _markup(path: Path, ext: str, sample: str) -> Detection | None:
    if _HTML_START.match(sample):
        return Detection("html", ("HTML doctype or html element",))
    root = _xml_root(path)
    if root is not None:
        namespace, local = root
        named = f"XML root element {local!r}, namespace {namespace or '(none)'}"
        # An HTML fragment with no doctype opens like XML.
        fragment = not namespace and local.lower() in _HTML_FRAGMENT and "<?xml" not in sample
        if local.lower() == "html" or fragment:
            return Detection("html", (named,))
        return Detection(_XML_ROOTS.get(root, "xml"), (named,))
    if _HTML_TAG.search(sample):
        return Detection("html", ("HTML tags, not well-formed XML",))
    if ext in {".xml", ".xsd", ".wsdl", ".bpmn", ".drawio", ".svg"}:
        return Detection("xml", ("starts with '<'",), "corrupt file: invalid XML")
    return None


def _json_format(document: object) -> tuple[str, str]:
    if isinstance(document, dict):
        for key in ("openapi", "swagger"):
            if isinstance(document.get(key), str):
                return key, f"JSON top-level key {key!r}"
        info = document.get("info")
        schema = info.get("schema") if isinstance(info, dict) else None
        if isinstance(schema, str) and re.search(r"schema\.(?:get)?postman\.com", schema):
            return "postman-collection", "Postman collection info.schema"
        if "_postman_variable_scope" in document:
            return "postman-environment", "JSON top-level key '_postman_variable_scope'"
        declared = document.get("$schema")
        if isinstance(declared, str) and "json-schema.org" in declared:
            return "json-schema", "JSON top-level key '$schema' names json-schema.org"
    return "json", "JSON with no OpenAPI, Swagger, Postman or JSON Schema marker"


def _json(path: Path, ext: str, encoding: str, size: int) -> Detection | None:
    if size > FULL_TEXT_BYTES:
        if ext != ".json":
            return None
        return Detection("json", ("extension .json",),
                         f"JSON file larger than {FULL_TEXT_BYTES} bytes: not parsed")
    try:
        document = json.loads(_read_text(path, encoding, size + 1))
    except (ValueError, RecursionError) as error:
        if ext != ".json":
            return None
        return Detection("json", ("extension .json",),
                         f"corrupt file: invalid JSON: {_describe(error)}")
    fmt, evidence = _json_format(document)
    return Detection(fmt, (evidence,))


_ZPL_LEAD = re.compile(r"\s*[\^~]")
_VELOCITY = re.compile(r"^[ \t]*#\{?(?:set|foreach)\}?\s*\(\s*\$", re.MULTILINE)
_OPENAPI_YAML = re.compile(r"""^(openapi|swagger):[ \t]*['"]?\d""", re.MULTILINE)
_SQL_NOISE = re.compile(
    r"\A(?:\s+|--[^\n]*|/\*.*?\*/|(?:PROMPT|REM|SET)\b[^\n]*)*", re.IGNORECASE | re.DOTALL)
_SQL_DDL = re.compile(
    r"(?:CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:GLOBAL\s+TEMPORARY|UNIQUE|MATERIALIZED|PUBLIC|"
    r"EDITIONABLE|NONEDITIONABLE|FORCE)\s+)*(?:TABLE|VIEW|PROCEDURE|FUNCTION|PACKAGE|TRIGGER|"
    r"SEQUENCE|INDEX|TYPE|SYNONYM)\s+[\w\"`\[]|ALTER\s+TABLE\s+[\w\"`\[]|"
    r"COMMENT\s+ON\s+(?:TABLE|COLUMN)\s)", re.IGNORECASE)

_SQL_END = re.compile(r";[ \t\r]*$|^/[ \t\r]*$", re.MULTILINE)


def _text(path: Path, encoding: str, size: int) -> Detection:
    ext = path.suffix.lower()
    sample = _read_text(path, encoding, SAMPLE_BYTES)
    stripped = sample.lstrip()
    markdown = ext in MARKDOWN_EXTENSIONS

    headers = sample[:4096]
    if _MHTML_VERSION.search(headers) and _MHTML_RELATED.search(headers):
        return Detection("mhtml", ("MIME headers with multipart/related",))
    if not markdown:
        whole = _read_text(path, encoding, size + 1) if size <= FULL_TEXT_BYTES else sample
        if "^XA" in whole and "^XZ" in whole and (
                ext in {".zpl", ".lbl", ".prn"} or _ZPL_LEAD.match(whole)):
            return Detection("zpl", ("ZPL label commands ^XA and ^XZ",))
        if _VELOCITY.search(sample):
            return Detection("velocity", ("Velocity #set or #foreach directive",))
    if stripped.startswith("<") and not markdown:
        found = _markup(path, ext, sample)
        if found:
            return found
    if stripped.startswith(("{", "[")) or ext == ".json":
        found = _json(path, ext, encoding, size)
        if found:
            return found
    if not markdown:
        yaml = _OPENAPI_YAML.search(sample)
        if yaml:
            return Detection(yaml.group(1), (f"YAML top-level key {yaml.group(1)!r}",))
        # Outside a SQL file the words alone could open a sentence, so a statement must end.
        statement = _SQL_DDL.match(sample, _SQL_NOISE.match(sample).end())  # type: ignore[union-attr]
        if statement and (ext in {".sql", ".ddl"} or _SQL_END.search(sample)):
            return Detection("sql-ddl", ("first SQL statement is DDL",))
    if markdown:
        return Detection("markdown", ("text with extension " + ext,))
    if ext in {".csv", ".tsv"}:
        return Detection("csv", ("text with extension " + ext,))
    if ext in {".sql", ".ddl"}:
        return Detection("sql", ("text with extension " + ext + ", first statement is not DDL",))
    return Detection("text", (f"readable as {encoding} text, no more specific marker",))


def _describe(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"[:200]


def detect(path: Path) -> Detection:
    """Name the format of one regular file."""
    size = path.stat().st_size
    if size == 0:
        return Detection("empty", ("0 bytes",), "empty file")
    with path.open("rb") as handle:
        head = handle.read(SAMPLE_BYTES)
    found = _magic(path, head)
    if found:
        return found
    encoding = _text_encoding(head, whole=size <= len(head))
    if encoding:
        return _text(path, encoding, size)
    return Detection("binary", ("no known signature, not text",))
