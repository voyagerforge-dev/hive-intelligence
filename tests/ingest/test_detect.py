import json

import pytest

from hive.ingest.detect import detect, extension_mismatch
from tests.ingest import builders as b


@pytest.mark.parametrize("kind", ["docx", "xlsx", "pptx", "vsdx"])
def test_office_packages_are_told_apart_by_content_types(tmp_path, kind):
    found = detect(b.office(tmp_path / "anything.bin", kind))
    assert found.format == kind
    assert found.defect is None
    assert any("[Content_Types].xml" in e for e in found.evidence)


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b.PDF, "pdf"), (b.PNG, "png"), (b.JPEG, "jpeg"), (b.EMF, "emf"), (b.WMF, "wmf"),
        (b.MP4, "mp4"), (b.ONENOTE, "onenote"),
        (b"GIF89a" + bytes(20), "gif"),
        (b"\x1aE\xdf\xa3" + bytes(20), "matroska"),
        (b"RIFF\x00\x00\x00\x00WAVEfmt " + bytes(8), "wav"),
        (b"\x1f\x8b\x08" + bytes(20), "gzip"),
        (bytes(range(256)), "binary"),
    ],
)
def test_magic_bytes(tmp_path, data, expected):
    assert detect(b.write(tmp_path / "f", data)).format == expected


@pytest.mark.parametrize(
    ("streams", "expected"),
    [
        (["WordDocument"], "doc"), (["Workbook"], "xls"), (["PowerPoint Document"], "ppt"),
        (["VisioDocument"], "vsd"), (["__properties_version1.0"], "msg"), (["Other"], "ole"),
    ],
)
def test_compound_files_are_told_apart_by_their_streams(tmp_path, streams, expected):
    assert detect(b.compound_file(tmp_path / "f", streams)).format == expected


def test_project_file_is_told_by_its_root_class_id(tmp_path):
    found = detect(b.compound_file(tmp_path / "f", ["Props14"], clsid=b.MPP_CLSID))
    assert found.format == "mpp"


def test_encrypted_office_file_is_a_defect(tmp_path):
    found = detect(b.compound_file(tmp_path / "f.docx", ["EncryptedPackage", "EncryptionInfo"]))
    assert found.format == "encrypted-office"
    assert "encrypted" in found.defect


def test_encrypted_zip_is_a_defect(tmp_path):
    found = detect(b.encrypted_zip(tmp_path / "f.zip"))
    assert found.format == "zip"
    assert "encrypted" in found.defect


@pytest.mark.parametrize(
    ("build", "fmt"),
    [
        (lambda p: b.word(p, encrypted=True), "doc"),
        (lambda p: b.excel(p, "secret"), "xls"),
        (lambda p: b.excel(p, "secret", stream="Book"), "xls"),
        (lambda p: b.powerpoint(p, "secret"), "ppt"),
        (lambda p: b.locked_pdf(p, "secret"), "pdf"),
        (lambda p: b.locked_pdf(p, "secret", "RC4-128"), "pdf"),
        (lambda p: b.locked_office(p, "xlsx", "secret"), "encrypted-office"),
    ],
)
def test_a_file_that_needs_a_password_is_a_defect(tmp_path, build, fmt):
    found = detect(build(tmp_path / "f"))
    assert found.format == fmt
    assert "encrypted" in found.defect


@pytest.mark.parametrize(
    ("build", "fmt"),
    [
        (lambda p: b.excel(p, "VelvetSweatshop"), "xls"),
        (lambda p: b.excel(p, "VelvetSweatshop", stream="Book"), "xls"),
        (lambda p: b.locked_office(p, "xlsx", "VelvetSweatshop"), "xlsx"),
        (lambda p: b.powerpoint(p, "/01Hannes Ruescher/01"), "ppt"),
        (lambda p: b.locked_pdf(p, ""), "pdf"),
        (lambda p: b.locked_pdf(p, "", "RC4-128"), "pdf"),
    ],
)
def test_a_protected_file_that_opens_by_default_is_readable_and_says_so(tmp_path, build, fmt):
    found = detect(build(tmp_path / "f"))
    assert (found.format, found.defect) == (fmt, None)
    assert any("protected but readable" in e for e in found.evidence)


@pytest.mark.parametrize(
    ("build", "fmt"),
    [
        (lambda p: b.word(p, encrypted=False), "doc"),
        (lambda p: b.excel(p, None), "xls"),
        (lambda p: b.excel(p, None, stream="Book"), "xls"),
        (lambda p: b.powerpoint(p, None), "ppt"),
        (lambda p: b.titled_pdf(p, "how /Encrypt works"), "pdf"),
    ],
)
def test_an_unprotected_file_is_neither_a_defect_nor_protected(tmp_path, build, fmt):
    found = detect(build(tmp_path / "f"))
    assert (found.format, found.defect) == (fmt, None)
    assert not any("protected" in e for e in found.evidence)


def test_a_pdf_whose_encryption_cannot_be_opened_is_a_defect(tmp_path):
    data = b.PDF + b"trailer<</Encrypt 9 0 R>>\n"
    assert "/Encrypt" in detect(b.write(tmp_path / "f.pdf", data)).defect


@pytest.mark.parametrize("stream", ["WordDocument", "Workbook", "PowerPoint Document"])
def test_a_legacy_file_whose_encryption_cannot_be_ruled_out_is_corrupt(tmp_path, stream):
    assert "corrupt" in detect(b.compound_file(tmp_path / "f", [stream])).defect


@pytest.mark.parametrize("data", [b"PK\x03\x04 truncated", bytes.fromhex("d0cf11e0a1b11ae1") + b"x"])
def test_corrupt_containers_are_defects(tmp_path, data):
    assert "corrupt" in detect(b.write(tmp_path / "f.docx", data)).defect


def test_empty_file_is_a_defect(tmp_path):
    found = detect(b.write(tmp_path / "f.docx", b""))
    assert (found.format, found.defect) == ("empty", "empty file")


def test_a_container_that_inflates_past_the_limit_is_a_defect(tmp_path):
    bomb = b.zip_file(tmp_path / "f.docx", {"[Content_Types].xml": "<a>" + " " * 5_000_000})
    assert "[Content_Types].xml" in detect(bomb).defect


def test_an_entity_bomb_does_not_expand(tmp_path):
    entities = "".join(
        f'<!ENTITY e{n} "{f"&e{n - 1};" * 10}">' for n in range(1, 10))
    text = f'<!DOCTYPE x [<!ENTITY e0 "{"a" * 50}">{entities}]><x y="&e9;"/>'
    found = detect(b.write(tmp_path / "f.xml", text))
    assert "invalid XML" in found.defect


def test_plain_zip_and_other_packages(tmp_path):
    assert detect(b.zip_file(tmp_path / "a", {"x.txt": "x"})).format == "zip"
    odt = b.zip_file(tmp_path / "b", {"mimetype": "application/vnd.oasis.opendocument.text"})
    assert detect(odt).format == "odt"


XSD = '<?xml version="1.0"?><xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"/>'
WSDL = '<definitions xmlns="http://schemas.xmlsoap.org/wsdl/"/>'
BPMN = '<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL"/>'


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (XSD, "xsd"), (WSDL, "wsdl"), (BPMN, "bpmn"),
        ("<mxfile><diagram/></mxfile>", "drawio"),
        ('<svg xmlns="http://www.w3.org/2000/svg"/>', "svg"),
        ("<order><id>1</id></order>", "xml"),
        ("\n <!DOCTYPE html>\n<html><body><br></body></html>", "html"),
        ('<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"/>', "html"),
        ("<div><p>unclosed<br></div>", "html"),
    ],
)
def test_xml_is_told_apart_by_root_element_and_namespace(tmp_path, text, expected):
    assert detect(b.write(tmp_path / "f.txt", text)).format == expected


@pytest.mark.parametrize(
    ("root", "expected"),
    [('<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"/>', "xsd"), ("<html></html>", "html")],
)
def test_a_long_comment_header_does_not_stall_detection(tmp_path, root, expected):
    header = "".join(f"<!-- line {n} -->\n" for n in range(40))
    assert detect(b.write(tmp_path / "f.txt", header + root)).format == expected


def test_utf16_xml_is_read(tmp_path):
    data = '<?xml version="1.0" encoding="UTF-16"?><mxfile/>'.encode("utf-16")
    assert detect(b.write(tmp_path / "f", data)).format == "drawio"


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        ({"openapi": "3.0.1", "paths": {}}, "openapi"),
        ({"swagger": "2.0"}, "swagger"),
        ({"info": {"schema": "https://schema.getpostman.com/json/collection/v2.1.0/"}},
         "postman-collection"),
        ({"values": [], "_postman_variable_scope": "environment"}, "postman-environment"),
        ({"$schema": "https://json-schema.org/draft/2020-12/schema"}, "json-schema"),
        ({"Data": []}, "json"),
        ([1, 2], "json"),
    ],
)
def test_json_is_told_apart_by_top_level_keys(tmp_path, document, expected):
    assert detect(b.write(tmp_path / "f.dat", json.dumps(document))).format == expected


def test_invalid_json_in_a_json_file_is_a_defect(tmp_path):
    found = detect(b.write(tmp_path / "f.json", '{"a": 1 "b": 2}'))
    assert found.format == "json"
    assert "invalid JSON" in found.defect


def test_braces_in_a_text_file_are_not_a_broken_json(tmp_path):
    found = detect(b.write(tmp_path / "f.txt", "{placeholder} then prose"))
    assert (found.format, found.defect) == ("text", None)


def test_invalid_xml_in_an_xml_file_is_a_defect(tmp_path):
    assert "invalid XML" in detect(b.write(tmp_path / "f.xml", "<a <b")).defect


@pytest.mark.parametrize(
    ("name", "text", "expected"),
    [
        ("a.yaml", "openapi: 3.0.0\ninfo: {}\n", "openapi"),
        ("a.yaml", "swagger: '2.0'\ninfo: {}\n", "swagger"),
        ("a.vm", "#set( $total = 1 )\n$total\n", "velocity"),
        ("a.txt", "header\n#foreach($line in $lines)\n#end\n", "velocity"),
        ("a.md", "# Title\n\n```\n#set($a = 1)\n```\n", "markdown"),
        ("a.zpl", "\n^XA\n^FO50,50^FDhello^FS\n^XZ\n", "zpl"),
        ("a.txt", "^XA^FDhello^FS^XZ", "zpl"),
        ("a.md", "# Labels\n\nStart with ^XA and end with ^XZ.\n", "markdown"),
        ("a.txt", "-- header\nCREATE TABLE widget (id INT);\n", "sql-ddl"),
        ("a.sql", "/* c */\nCREATE OR REPLACE PACKAGE BODY p AS END;\n", "sql-ddl"),
        ("a.sql", "SELECT 1 FROM dual;\n", "sql"),
        ("a.csv", "a,b\n1,2\n", "csv"),
        ("a.txt", "Create a table for the report.\n", "text"),
        ("a.txt", "Create table of contents before you print\n", "text"),
        ("a.sql", "CREATE TABLE widget (id INT)\n", "sql-ddl"),
        ("a.log", "started\n", "text"),
        ("a.doc", "MIME-Version: 1.0\nContent-Type: multipart/related;\n", "mhtml"),
        ("a.doc", ("Date: Mon\nSubject: x\nMIME-Version: 1.0\n"
                   "Content-Type: multipart/related;\n"), "mhtml"),
    ],
)
def test_text_formats(tmp_path, name, text, expected):
    assert detect(b.write(tmp_path / name, text)).format == expected


def test_legacy_encoded_text_is_still_text(tmp_path):
    found = detect(b.write(tmp_path / "a.csv", "name,caf\xe9\n".encode("cp1252")))
    assert (found.format, found.defect) == ("csv", None)


def test_multibyte_character_cut_at_the_sample_edge_stays_text(tmp_path):
    data = ("x" * 65535 + "é" * 10).encode()
    assert detect(b.write(tmp_path / "a.txt", data)).format == "text"


@pytest.mark.parametrize(
    ("name", "fmt"),
    [("a.docx", "docx"), ("a.DOCX", "docx"), ("a.jpg", "jpeg"), ("a.log", "text"),
     ("noext", "text"), ("a.xml", "xsd"), ("a.json", "openapi"), ("a.txt", "velocity")],
)
def test_matching_extensions_are_not_a_mismatch(name, fmt):
    assert extension_mismatch(name, fmt) is None


@pytest.mark.parametrize(
    ("name", "fmt"),
    [("a.png", "jpeg"), ("a.doc", "mhtml"), ("a.docx", "text"), ("noext", "docx"),
     ("a.dat", "pdf"), ("a.pdf", "binary")],
)
def test_extension_mismatch_is_named(name, fmt):
    note = extension_mismatch(name, fmt)
    assert note is not None and fmt in note
