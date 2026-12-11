"""Offline unit tests for the MySQL `information_schema.COLUMNS` spreadsheet and CSV importer.

All workbooks are synthetic and built in memory with Python's standard library `zipfile`.
"""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

import pytest
import yaml

from hivedbparse import parse_info_schema as info_mod
from hivedbparse.parse_info_schema import InfoSchemaError, parse_info_schema
from hivedbparse.run import RunError, main, run_info_schema

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_XLSX_TYPES = "application/vnd.openxmlformats-officedocument.spreadsheetml"


def _col_letters(idx: int) -> str:
    """Convert 1-based column index to Excel column letters (1 -> A, 27 -> AA)."""
    out = ""
    while idx > 0:
        idx, rem = divmod(idx - 1, 26)
        out = chr(ord("A") + rem) + out
    return out


def _build_xlsx(
    sheets: Mapping[str, Sequence[Sequence[object]]],
    *,
    use_shared_strings: bool = True,
    extra_parts: Mapping[str, str | bytes] | None = None,
) -> bytes:
    """Build a synthetic `.xlsx` workbook in memory using only stdlib `zipfile`."""
    shared: list[str] = []
    shared_index: dict[str, int] = {}

    def _sst_idx(text: str) -> int:
        if text not in shared_index:
            shared_index[text] = len(shared)
            shared.append(text)
        return shared_index[text]

    members: dict[str, str | bytes] = {}
    overrides = [("xl/workbook.xml", f"{_XLSX_TYPES}.sheet.main+xml")]
    sheet_tags: list[str] = []
    rel_tags: list[str] = []

    for sheet_num, (sheet_name, rows) in enumerate(sheets.items(), 1):
        row_xml: list[str] = []
        for row_num, values in enumerate(rows, 1):
            cell_xml: list[str] = []
            for col_num, val in enumerate(values, 1):
                if val is None:
                    continue
                ref = f"{_col_letters(col_num)}{row_num}"
                if isinstance(val, bool):
                    cell_xml.append(f'<c r="{ref}" t="b"><v>{int(val)}</v></c>')
                elif isinstance(val, (int, float)):
                    cell_xml.append(f'<c r="{ref}"><v>{val!r}</v></c>')
                elif use_shared_strings:
                    idx = _sst_idx(str(val))
                    cell_xml.append(f'<c r="{ref}" t="s"><v>{idx}</v></c>')
                else:
                    cell_xml.append(
                        f'<c r="{ref}" t="inlineStr"><is>'
                        f'<t xml:space="preserve">{escape(str(val))}</t></is></c>'
                    )
            row_xml.append(f'<row r="{row_num}">{"".join(cell_xml)}</row>')

        part = f"xl/worksheets/sheet{sheet_num}.xml"
        members[part] = (
            f'<worksheet xmlns="{_MAIN_NS}" xmlns:r="{_REL_NS}">'
            f"<sheetData>{''.join(row_xml)}</sheetData></worksheet>"
        )
        overrides.append((part, f"{_XLSX_TYPES}.worksheet+xml"))
        sheet_tags.append(
            f'<sheet name={quoteattr(sheet_name)} sheetId="{sheet_num}" r:id="rId{sheet_num}"/>'
        )
        rel_tags.append(
            f'<Relationship Id="rId{sheet_num}" '
            f'Type="{_REL_NS}/worksheet" Target="worksheets/sheet{sheet_num}.xml"/>'
        )

    if shared:
        items = "".join(
            f'<si><t xml:space="preserve">{escape(s)}</t></si>' for s in shared
        )
        members["xl/sharedStrings.xml"] = f'<sst xmlns="{_MAIN_NS}">{items}</sst>'
        overrides.append(("xl/sharedStrings.xml", f"{_XLSX_TYPES}.sharedStrings+xml"))
        rel_tags.append(
            f'<Relationship Id="rShared" Type="{_REL_NS}/sharedStrings" '
            f'Target="sharedStrings.xml"/>'
        )

    members["xl/workbook.xml"] = (
        f'<workbook xmlns="{_MAIN_NS}" xmlns:r="{_REL_NS}">'
        f"<sheets>{''.join(sheet_tags)}</sheets></workbook>"
    )
    members["xl/_rels/workbook.xml.rels"] = (
        f'<Relationships xmlns="{_PKG_REL_NS}">{"".join(rel_tags)}</Relationships>'
    )
    members["_rels/.rels"] = (
        f'<Relationships xmlns="{_PKG_REL_NS}">'
        f'<Relationship Id="rId1" Type="{_REL_NS}/officeDocument" Target="xl/workbook.xml"/>'
        f"</Relationships>"
    )
    overrides_xml = "".join(
        f'<Override PartName="/{part}" ContentType="{ctype}"/>' for part, ctype in overrides
    )
    members["[Content_Types].xml"] = (
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        f'<Default Extension="xml" ContentType="application/xml"/>{overrides_xml}</Types>'
    )
    if extra_parts:
        members.update(extra_parts)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in members.items():
            zf.writestr(zipfile.ZipInfo(name), content)
    return buf.getvalue()


def _frontmatter(md: str) -> dict:
    parts = md.split("---", 2)
    assert len(parts) >= 3
    loaded = yaml.safe_load(parts[1])
    assert isinstance(loaded, dict)
    return loaded


_HEADERS = [
    "TABLE_SCHEMA",
    "TABLE_NAME",
    "COLUMN_NAME",
    "ORDINAL_POSITION",
    "COLUMN_DEFAULT",
    "IS_NULLABLE",
    "DATA_TYPE",
    "CHARACTER_MAXIMUM_LENGTH",
    "NUMERIC_PRECISION",
    "NUMERIC_SCALE",
    "COLUMN_TYPE",
    "COLUMN_KEY",
    "EXTRA",
    "COLUMN_COMMENT",
]


@pytest.mark.parametrize("use_shared_strings", [True, False])
def test_xlsx_import_skips_scratch_sheets_and_system_schemas_and_sorts_ordinals(
    tmp_path: Path, use_shared_strings: bool
):
    xlsx = tmp_path / "catalog.xlsx"
    xlsx.write_bytes(
        _build_xlsx(
            {
                "Sheet1": [["Notes", "Owner"], ["Scratch sheet", "Ops"]],
                "Columns": [
                    _HEADERS,
                    # Built-in system schemas must be skipped by default.
                    ["information_schema", "TABLES", "TABLE_NAME", 1, None, "NO", "varchar", 64, None, None, "varchar(64)", "", "", ""],
                    ["mysql", "user", "Host", 1, "", "NO", "char", 255, None, None, "char(255)", "PRI", "", ""],
                    ["performance_schema", "threads", "THREAD_ID", 1, None, "NO", "bigint", None, 20, 0, "bigint unsigned", "PRI", "", ""],
                    ["SYS", "version", "sys_version", 1, None, "NO", "varchar", 64, None, None, "varchar(64)", "", "", ""],
                    # Out-of-order ORDINAL_POSITION rows (including float 2.0 from Excel).
                    ["orders_db", "shipments", "status", 3, "OPEN", "NO", "varchar", 16, None, None, "varchar(16)", "MUL", "", "States: OPEN|CLOSED\nline2"],
                    ["orders_db", "shipments", "shipment_id", 1, None, "NO", "bigint", None, 19, 0, "bigint", "PRI", "auto_increment", "Primary id"],
                    ["orders_db", "shipments", "total_amount", 2.0, "0.00", "YES", "decimal", None, 10, 2, None, "", "", "Order total"],
                    # Same table name in another schema must not collide.
                    ["archive_db", "shipments", "shipment_id", 1, None, "NO", "varchar", 36, None, None, None, "PRI", "", ""],
                ],
                "Sheet2": [["Unrelated"], ["Just totals"]],
            },
            use_shared_strings=use_shared_strings,
        )
    )

    out = tmp_path / "out"
    report = run_info_schema(xlsx, out, product="widgets", snapshot="2024-q4")

    assert report.sheets_scanned == 3
    assert report.catalog_sheets == ["Columns"]
    assert report.skipped_sheets == ["Sheet1", "Sheet2"]
    assert report.rows_read == 8
    assert report.rows_skipped_system == 4
    assert [s.lower() for s in report.skipped_system_schemas] == [
        "information_schema",
        "mysql",
        "performance_schema",
        "sys",
    ]
    assert report.counts == {"table": {"parsed": 2, "emitted": 2}}

    orders_card_path = out / "tables" / "orders_db" / "shipments.md"
    archive_card_path = out / "tables" / "archive_db" / "shipments.md"
    assert orders_card_path.is_file()
    assert archive_card_path.is_file()

    card = orders_card_path.read_text(encoding="utf-8")
    fm = _frontmatter(card)
    assert fm["type"] == "dbobject"
    assert fm["kind"] == "table"
    assert fm["product"] == "widgets"
    assert fm["module"] == "orders_db"
    assert fm["schema"] == "orders_db"
    assert fm["table"] == "shipments"
    assert fm["snapshot"] == "2024-q4"
    assert fm["platform"] == ["mysql"]
    assert fm["title"] == "orders_db.shipments (2024-q4)"
    assert "snapshot:2024-q4" in fm["tags"]
    assert fm["sources"] == ["catalog.xlsx#Columns"]
    assert str(tmp_path) not in card  # no local path leaked into cards

    # Verify columns are sorted by ORDINAL_POSITION (1, 2, 3), with metadata preserved
    # and pipe/newline escaped cleanly.
    col_lines = [line for line in card.splitlines() if line.startswith("| ")][1:]
    assert [line.split("|")[1].strip() for line in col_lines] == [
        "shipment_id",
        "total_amount",
        "status",
    ]
    assert "| shipment_id | bigint | NOT NULL | PRI |  | auto_increment | Primary id |" in card
    assert "| total_amount | decimal(10,2) | NULL |  | 0.00 |  | Order total |" in card
    assert "| status | varchar(16) | NOT NULL | MUL | OPEN |  | States: OPEN\\|CLOSED line2 |" in card
    assert "## Primary key\nshipment_id" in card

    # Verify fallback to DATA_TYPE + CHARACTER_MAXIMUM_LENGTH when COLUMN_TYPE is absent.
    archive_card = archive_card_path.read_text(encoding="utf-8")
    assert "| shipment_id | varchar(36) | NOT NULL | PRI |" in archive_card

    manifest_rows = [
        json.loads(line) for line in (out / "manifest.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [r["id"] for r in manifest_rows] == [
        "widgets/db/tables/archive_db/shipments",
        "widgets/db/tables/orders_db/shipments",
    ]
    assert all(r["snapshot"] == "2024-q4" for r in manifest_rows)

    run_rec = json.loads((out / ".hive-schema.run.json").read_text(encoding="utf-8"))
    assert run_rec["outcome"] == "ok"
    assert run_rec["cards_written"] == 2
    assert run_rec["input"]["mode"] == "information_schema"
    assert run_rec["input"]["snapshot"] == "2024-q4"


def test_ordinal_position_falls_back_to_row_order_when_missing(tmp_path: Path):
    xlsx = tmp_path / "no_ordinal.xlsx"
    xlsx.write_bytes(
        _build_xlsx(
            {
                "Catalog": [
                    ["table_schema", "table_name", "column_name", "data_type"],
                    ["core", "items", "zeta", "int"],
                    ["core", "items", "alpha", "varchar"],
                    ["core", "items", "middle", "text"],
                ]
            }
        )
    )
    parsed = parse_info_schema(xlsx)
    assert len(parsed.tables) == 1
    assert [c.name for c in parsed.tables[0].columns] == ["zeta", "alpha", "middle"]


def test_csv_and_tsv_exports_are_supported(tmp_path: Path):
    csv_path = tmp_path / "columns.csv"
    csv_path.write_text(
        "TABLE_SCHEMA,TABLE_NAME,COLUMN_NAME,ORDINAL_POSITION,IS_NULLABLE,DATA_TYPE,COLUMN_TYPE,COLUMN_KEY,EXTRA,COLUMN_COMMENT\n"
        "mysql,user,Host,1,NO,char,char(255),PRI,,system row\n"
        "inventory_db,bins,bin_code,2,NO,varchar,varchar(32),UNI,,Bin code\n"
        "inventory_db,bins,bin_id,1,NO,bigint,bigint,PRI,auto_increment,Primary key\n",
        encoding="utf-8",
    )
    out = tmp_path / "out_csv"
    report = run_info_schema(csv_path, out, product="widgets")
    assert report.counts == {"table": {"parsed": 1, "emitted": 1}}
    assert report.rows_skipped_system == 1
    card = (out / "tables" / "inventory_db" / "bins.md").read_text(encoding="utf-8")
    col_names = [line.split("|")[1].strip() for line in card.splitlines() if line.startswith("| ")][1:]
    assert col_names == ["bin_id", "bin_code"]
    assert "snapshot:" not in card

    tsv_path = tmp_path / "columns.tsv"
    tsv_path.write_text(
        "TABLE_SCHEMA\tTABLE_NAME\tCOLUMN_NAME\tDATA_TYPE\n"
        "inventory_db\tzones\tzone_id\tint\n",
        encoding="utf-8",
    )
    out_tsv = tmp_path / "out_tsv"
    tsv_report = run_info_schema(tsv_path, out_tsv, product="widgets")
    assert tsv_report.counts == {"table": {"parsed": 1, "emitted": 1}}
    zones = (out_tsv / "tables" / "inventory_db" / "zones.md").read_text(encoding="utf-8")
    assert "| zone_id | int |  |  |  |  |  |" in zones
    assert "## Primary key\nunknown" in zones


def test_type_without_column_type_never_invents_a_modifier(tmp_path: Path):
    cases = [
        ("int", "", "10", "0", "int"),
        ("tinyint", "", "3", "0", "tinyint"),
        ("double", "", "22", "", "double"),
        ("longtext", "4294967295", "", "", "longtext"),
        ("enum", "6", "", "", "enum"),
        ("varbinary", "16", "", "", "varbinary(16)"),
        ("decimal", "", "10", "2", "decimal(10,2)"),
        ("bit", "", "8", "", "bit(8)"),
    ]
    csv_path = tmp_path / "columns.csv"
    csv_path.write_text(
        "TABLE_SCHEMA,TABLE_NAME,COLUMN_NAME,DATA_TYPE,"
        "CHARACTER_MAXIMUM_LENGTH,NUMERIC_PRECISION,NUMERIC_SCALE\n"
        + "".join(
            f"s,t,c{i},{data_type},{length},{precision},{scale}\n"
            for i, (data_type, length, precision, scale, _) in enumerate(cases)
        ),
        encoding="utf-8",
    )
    columns = parse_info_schema(csv_path).tables[0].columns
    assert [c.type_mysql for c in columns] == [expected for *_, expected in cases]


@pytest.mark.parametrize(
    "bad_part",
    ["xl/workbook.xml", "xl/sharedStrings.xml", "xl/worksheets/sheet1.xml"],
)
def test_doctype_in_any_xlsx_xml_part_is_refused(tmp_path: Path, bad_part: str):
    evil = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE bomb [<!ENTITY a "xxxxxxxxxx"><!ENTITY b "&a;&a;&a;&a;&a;">]>'
        f'<root xmlns="{_MAIN_NS}">&b;</root>'
    )
    xlsx = tmp_path / "evil.xlsx"
    xlsx.write_bytes(
        _build_xlsx(
            {"Catalog": [["TABLE_SCHEMA", "TABLE_NAME", "COLUMN_NAME", "DATA_TYPE"], ["s", "t", "c", "int"]]},
            extra_parts={bad_part: evil},
        )
    )
    with pytest.raises(InfoSchemaError, match="DOCTYPE"):
        parse_info_schema(xlsx)


def test_oversized_xml_member_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    xlsx = tmp_path / "big.xlsx"
    xlsx.write_bytes(
        _build_xlsx(
            {
                "Catalog": [
                    ["TABLE_SCHEMA", "TABLE_NAME", "COLUMN_NAME", "DATA_TYPE"],
                    ["orders_db", "orders", "id", "bigint"],
                ]
            }
        )
    )
    monkeypatch.setattr(info_mod, "MAX_DATA_PART_BYTES", 64)
    with pytest.raises(InfoSchemaError, match="limit"):
        parse_info_schema(xlsx)


def test_workbook_without_catalog_sheet_raises_run_error(tmp_path: Path):
    xlsx = tmp_path / "ordinary.xlsx"
    xlsx.write_bytes(_build_xlsx({"Sheet1": [["Name", "Value"], ["Widget", "42"]]}))
    with pytest.raises(RunError, match="no MySQL information_schema.COLUMNS header"):
        run_info_schema(xlsx, tmp_path / "out")


def test_relationship_path_traversal_is_refused(tmp_path: Path):
    rels = (
        f'<Relationships xmlns="{_PKG_REL_NS}">'
        f'<Relationship Id="rId1" Type="{_REL_NS}/worksheet" Target="../../etc/passwd"/>'
        f"</Relationships>"
    )
    xlsx = tmp_path / "traversal.xlsx"
    xlsx.write_bytes(
        _build_xlsx(
            {"Catalog": [["TABLE_SCHEMA", "TABLE_NAME", "COLUMN_NAME", "DATA_TYPE"]]},
            extra_parts={"xl/_rels/workbook.xml.rels": rels},
        )
    )
    with pytest.raises(InfoSchemaError, match="unsafe relationship target"):
        parse_info_schema(xlsx)


def test_cli_info_schema_snapshot_alias_system_schema_flags_and_determinism(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    xlsx = tmp_path / "db_snapshot.xlsx"
    xlsx.write_bytes(
        _build_xlsx(
            {
                "Columns": [
                    ["TABLE_SCHEMA", "TABLE_NAME", "COLUMN_NAME", "ORDINAL_POSITION", "DATA_TYPE", "COLUMN_KEY"],
                    ["mysql", "user", "Host", 1, "char", "PRI"],
                    ["staging_tmp", "scratch", "id", 1, "int", "PRI"],
                    ["billing_db", "invoices", "invoice_id", 1, "bigint", "PRI"],
                ]
            }
        )
    )
    out1 = tmp_path / "out1"
    rc = main(
        [
            "--info-schema",
            str(xlsx),
            "--out",
            str(out1),
            "--product",
            "acme",
            "--version",
            "v2025.01",
            "--skip-schema",
            "staging_tmp",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["counts"] == {"table": {"parsed": 1, "emitted": 1}}
    assert payload["snapshot"] == "v2025.01"
    assert set(payload["skipped_system_schemas"]) == {"mysql", "staging_tmp"}

    # Byte-identical second run.
    out2 = tmp_path / "out2"
    assert (
        main(
            [
                "--info-schema",
                str(xlsx),
                "--out",
                str(out2),
                "--product",
                "acme",
                "--snapshot",
                "v2025.01",
                "--skip-schema",
                "staging_tmp",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (out1 / "tables/billing_db/invoices.md").read_bytes() == (
        out2 / "tables/billing_db/invoices.md"
    ).read_bytes()
    assert (out1 / "manifest.jsonl").read_bytes() == (out2 / "manifest.jsonl").read_bytes()

    # --include-system-schemas keeps mysql.user.
    out_all = tmp_path / "out_all"
    assert (
        main(
            [
                "--info-schema",
                str(xlsx),
                "--out",
                str(out_all),
                "--include-system-schemas",
            ]
        )
        == 0
    )
    payload_all = json.loads(capsys.readouterr().out)
    assert payload_all["counts"] == {"table": {"parsed": 3, "emitted": 3}}
    assert (out_all / "tables/mysql/user.md").is_file()


def test_cli_rejects_incompatible_mode_flags(tmp_path: Path):
    src = tmp_path / "ddl"
    src.mkdir()
    out = tmp_path / "out"
    with pytest.raises(SystemExit) as exc1:
        main(["--src", str(src), "--out", str(out), "--snapshot", "v1"])
    assert exc1.value.code == 2

    xlsx = tmp_path / "cat.xlsx"
    xlsx.write_bytes(
        _build_xlsx({"Columns": [["TABLE_SCHEMA", "TABLE_NAME", "COLUMN_NAME", "DATA_TYPE"]]})
    )
    with pytest.raises(SystemExit) as exc2:
        main(["--info-schema", str(xlsx), "--out", str(out), "--limit-modules", "1"])
    assert exc2.value.code == 2
