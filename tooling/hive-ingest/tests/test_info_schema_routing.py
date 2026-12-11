"""Offline tests for MySQL `information_schema.COLUMNS` `.xlsx` detection and routing."""
from __future__ import annotations

import io
import zipfile

import msoffcrypto
import pytest

from hiveingest.detect import detect, extension_mismatch
from hiveingest.jobs import JobStore
from hiveingest.scan import scan_folder
from tests import builders as b
from tests import xlsxbuild as x


def _catalog_xlsx_bytes(*, shared_strings: bool, scratch_first: bool = False) -> bytes:
    header = ["TABLE_SCHEMA", "TABLE_NAME", "COLUMN_NAME", "ORDINAL_POSITION", "DATA_TYPE"]
    row = ["orders_db", "shipments", "shipment_id", 1, "bigint"]
    sheets: dict[str, str] = {}
    if scratch_first:
        sheets["Sheet1"] = x.worksheet(x.data([["Summary", "Count"], ["Tables", 1]]))
    if shared_strings:
        sst = [*header, "orders_db", "shipments", "shipment_id", "bigint"]
        hdr_cells = [x.cell(f"{chr(65 + i)}1", i, kind="s") for i in range(len(header))]
        row_cells = [
            x.cell("A2", 5, kind="s"),
            x.cell("B2", 6, kind="s"),
            x.cell("C2", 7, kind="s"),
            x.cell("D2", 1),
            x.cell("E2", 8, kind="s"),
        ]
        sheets["Catalog"] = x.worksheet(x.data([hdr_cells, row_cells]))
        return x.package(sheets, shared=sst)
    sheets["Catalog"] = x.worksheet(x.data([header, row]))
    return x.package(sheets)


@pytest.mark.parametrize("shared_strings", [True, False])
@pytest.mark.parametrize("scratch_first", [False, True])
def test_detect_recognizes_information_schema_xlsx(
    tmp_path, shared_strings: bool, scratch_first: bool
):
    path = tmp_path / "mysql_catalog.xlsx"
    path.write_bytes(
        _catalog_xlsx_bytes(shared_strings=shared_strings, scratch_first=scratch_first)
    )
    found = detect(path)
    assert found.format == "information-schema-xlsx"
    assert found.defect is None
    assert any("information_schema.COLUMNS" in e for e in found.evidence)
    assert extension_mismatch("mysql_catalog.xlsx", found.format) is None


def test_scan_routes_information_schema_xlsx_to_dbobject_while_normal_xlsx_stays_ambiguous(
    tmp_path,
):
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "mysql_catalog.xlsx").write_bytes(
        _catalog_xlsx_bytes(shared_strings=True, scratch_first=True)
    )
    x.save(
        folder / "field_mapping.xlsx",
        {"Mapping": x.worksheet(x.data([["Source Field", "Target Field"], ["id", "order_id"]]))},
    )

    store = JobStore(tmp_path / "jobs")
    summary = scan_folder(folder, store)
    entries = {e["path"]: e for e in store.load(summary["job"]).entries}

    catalog = entries["mysql_catalog.xlsx"]
    assert (catalog["format"], catalog["state"], catalog["handler"], catalog["decided_by"]) == (
        "information-schema-xlsx",
        "claimed",
        "dbobject",
        "code",
    )
    assert catalog["extension_mismatch"] is None

    normal = entries["field_mapping.xlsx"]
    assert normal["format"] == "xlsx"
    assert normal["state"] == "ambiguous"
    assert sorted(normal["candidates"]) == ["mapping", "table"]


def test_doctype_in_xlsx_worksheet_does_not_expand_during_detect(tmp_path):
    entities = "".join(f'<!ENTITY e{n} "{f"&e{n - 1};" * 10}">' for n in range(1, 10))
    evil = (
        f'<!DOCTYPE x [<!ENTITY e0 "{"a" * 50}">{entities}]>'
        f'<worksheet xmlns="{x.MAIN}"><sheetData/></worksheet>'
    )
    path = tmp_path / "hostile.xlsx"
    path.write_bytes(x.package({"Sheet1": evil}))
    found = detect(path)
    assert found.format == "xlsx"
    assert found.defect is None


def test_unsupported_worksheet_compression_still_detects_as_xlsx(tmp_path):
    part = "xl/worksheets/sheet1.xml"
    data = bytearray(x.package({"Sheet1": x.worksheet(x.data([["Source", "Target"]]))}))
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        local_header = archive.getinfo(part).header_offset
    central_header = data.rindex(part.encode()) - 46
    for method_offset in (local_header + 8, central_header + 10):
        data[method_offset : method_offset + 2] = (99).to_bytes(2, "little")
    path = tmp_path / "odd_compression.xlsx"
    path.write_bytes(data)

    found = detect(path)
    assert found.format == "xlsx"
    assert found.defect is None


def test_default_password_encrypted_information_schema_xlsx_is_detected(tmp_path):
    plain = tmp_path / "plain_catalog.xlsx"
    plain.write_bytes(_catalog_xlsx_bytes(shared_strings=True))
    locked = tmp_path / "locked_catalog.xlsx"
    # Encrypt using Excel's default password, just like builders.locked_office.
    out = io.BytesIO()
    with plain.open("rb") as fh:
        office = msoffcrypto.OfficeFile(fh)
        office.encrypt("VelvetSweatshop", out)
    locked.write_bytes(out.getvalue())

    found = detect(locked)
    assert found.format == "information-schema-xlsx"
    assert found.defect is None
    assert any("protected but readable" in e for e in found.evidence)
    assert b.locked_office(tmp_path / "ordinary_locked.xlsx", "xlsx", "VelvetSweatshop").is_file()
