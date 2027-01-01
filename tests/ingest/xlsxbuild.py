"""Hand-built XLSX packages for the tests, so that a test controls every byte of the XML.

Every name and value here is invented.
"""
from __future__ import annotations

import io
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from openpyxl.utils import get_column_letter

MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
_TYPES = "application/vnd.openxmlformats-officedocument.spreadsheetml"

# Style numbers of `STYLES`.
GENERAL, DATE, ZEROS, DATETIME, TIME, PERCENT, DURATION = range(7)

STYLES = (
    f'<styleSheet xmlns="{MAIN}">'
    '<numFmts count="2"><numFmt numFmtId="164" formatCode="00000"/>'
    '<numFmt numFmtId="165" formatCode="[h]:mm:ss"/></numFmts>'
    '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
    '<fills count="1"><fill><patternFill patternType="none"/></fill></fills>'
    '<borders count="1"><border/></borders>'
    '<cellStyleXfs count="1"><xf/></cellStyleXfs>'
    '<cellXfs count="7"><xf numFmtId="0"/><xf numFmtId="14" applyNumberFormat="1"/>'
    '<xf numFmtId="164" applyNumberFormat="1"/><xf numFmtId="22" applyNumberFormat="1"/>'
    '<xf numFmtId="20" applyNumberFormat="1"/><xf numFmtId="9" applyNumberFormat="1"/>'
    '<xf numFmtId="165" applyNumberFormat="1"/></cellXfs>'
    "</styleSheet>")


def cell(ref: str, value: object = None, style: int = 0, formula: str | None = None,
         kind: str | None = None) -> str:
    """A `<c>` element. A string is an inline string, unless `kind` says what the value is."""
    attributes = f' r="{ref}"' + (f' s="{style}"' if style else "")
    held = "" if formula is None else f"<f>{escape(formula)}</f>"
    if value is None:
        return f"<c{attributes}>{held}</c>"
    if kind is not None:
        return f'<c{attributes} t="{kind}">{held}<v>{escape(str(value))}</v></c>'
    if isinstance(value, bool):
        return f'<c{attributes} t="b">{held}<v>{int(value)}</v></c>'
    if isinstance(value, (int, float)):
        return f"<c{attributes}>{held}<v>{value!r}</v></c>"
    if formula is not None:
        return f'<c{attributes} t="str">{held}<v>{escape(str(value))}</v></c>'
    return (f'<c{attributes} t="inlineStr"><is><t xml:space="preserve">{escape(str(value))}'
            "</t></is></c>")


def data(rows: Mapping[int, Sequence[object]] | Sequence[Sequence[object]],
         hidden: Sequence[int] = ()) -> str:
    """`<sheetData>` from rows of values. A list starts at row 1. None leaves a cell out, and a
    value that starts with `<c` is a cell as it is."""
    numbered = rows if isinstance(rows, Mapping) else dict(enumerate(rows, 1))
    out = []
    for number, values in numbered.items():
        cells = []
        for column, value in enumerate(values, 1):
            if isinstance(value, str) and value.startswith("<c"):
                cells.append(value)
            elif value is not None:
                cells.append(cell(f"{get_column_letter(column)}{number}", value))
        flag = ' hidden="1"' if number in hidden else ""
        out.append(f'<row r="{number}"{flag}>{"".join(cells)}</row>')
    return f"<sheetData>{''.join(out)}</sheetData>"


def worksheet(body: str, before: str = "") -> str:
    return f'<worksheet xmlns="{MAIN}" xmlns:r="{R}">{before}{body}</worksheet>'


def rels(targets: Mapping[str, tuple[str, str]], external: Sequence[str] = ()) -> str:
    """A relationships part from {id: (kind, target)}."""
    out = []
    for name, (kind, target) in targets.items():
        base = kind if "://" in kind else f"{R}/{kind}"
        mode = ' TargetMode="External"' if name in external else ""
        out.append(f'<Relationship Id="{name}" Type="{base}" Target={quoteattr(target)}{mode}/>')
    return f'<Relationships xmlns="{PACKAGE_RELS}">{"".join(out)}</Relationships>'


def package(sheets: Mapping[str, str], *, shared: Sequence[str] = (),
            parts: Mapping[str, str | bytes] | None = None,
            states: Mapping[str, str] | None = None, workbook: str = "",
            properties: str = "") -> bytes:
    """An XLSX package. `sheets` is {name: worksheet XML}; the sheet N is
    `xl/worksheets/sheetN.xml`. `parts` adds or replaces parts. `workbook` is added after the
    list of sheets."""
    overrides = [("xl/workbook.xml", f"{_TYPES}.sheet.main+xml"),
                 ("xl/styles.xml", f"{_TYPES}.styles+xml")]
    members: dict[str, str | bytes] = {"xl/styles.xml": STYLES}
    listed, targets = [], {"rStyles": ("styles", "styles.xml")}
    for number, (name, body) in enumerate(sheets.items(), 1):
        part = f"xl/worksheets/sheet{number}.xml"
        members[part] = body
        overrides.append((part, f"{_TYPES}.worksheet+xml"))
        state = (states or {}).get(name)
        flag = f' state="{state}"' if state else ""
        listed.append(f'<sheet name={quoteattr(name)} sheetId="{number}"{flag} r:id="rId{number}"/>')
        targets[f"rId{number}"] = ("worksheet", f"worksheets/sheet{number}.xml")
    if shared:
        items = "".join(s if s.startswith("<si>") else
                        f'<si><t xml:space="preserve">{escape(s)}</t></si>' for s in shared)
        members["xl/sharedStrings.xml"] = f'<sst xmlns="{MAIN}">{items}</sst>'
        overrides.append(("xl/sharedStrings.xml", f"{_TYPES}.sharedStrings+xml"))
        targets["rShared"] = ("sharedStrings", "sharedStrings.xml")
    members["xl/workbook.xml"] = (
        f'<workbook xmlns="{MAIN}" xmlns:r="{R}">{properties}<sheets>{"".join(listed)}</sheets>'
        f"{workbook}</workbook>")
    members["xl/_rels/workbook.xml.rels"] = rels(targets)
    members["_rels/.rels"] = rels({"rId1": ("officeDocument", "xl/workbook.xml")})
    members.update(parts or {})
    types = "".join(f'<Override PartName="/{part}" ContentType="{kind}"/>'
                    for part, kind in overrides)
    members["[Content_Types].xml"] = (
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        f'<Default Extension="xml" ContentType="application/xml"/>{types}</Types>')
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, content in members.items():
            # A fixed time on each member, so that the same workbook is the same bytes, and
            # the same file hash, whenever it is built.
            archive.writestr(zipfile.ZipInfo(name), content)
    return out.getvalue()


def save(path: Path, sheets: Mapping[str, str], **more: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(package(sheets, **more))  # type: ignore[arg-type]
    return path
