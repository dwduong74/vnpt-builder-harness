"""Zero-dependency pure-Python stdlib `.xlsx` reader, cell patcher, and writer.

Designed to be both importable on host (for unit tests) and deployed verbatim to
`/tmp/vh_xlsx.py` inside Track 2 containers where `openpyxl` is not installed.
Preserves 100% UTF-8 Vietnamese text, existing styles/formatting, and formulas.
"""

from __future__ import annotations

import ast
import operator
import pathlib
import re
import xml.etree.ElementTree as ET
import zipfile
from decimal import Decimal
from typing import Any

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_XML_NS = "http://www.w3.org/XML/1998/namespace"

ET.register_namespace("", _MAIN_NS)
ET.register_namespace("r", _REL_NS)

_CELL_REF_RE = re.compile(r"^([A-Za-z]+)(\d+)$")


def col_to_index(col_letters: str) -> int:
    """Convert Excel column letters ('A'->0, 'Z'->25, 'AA'->26) to 0-based int."""
    idx = 0
    for ch in col_letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def index_to_col(idx: int) -> str:
    """Convert 0-based column int to Excel column letters (0->'A', 26->'AA')."""
    n = idx + 1
    out: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(ord("A") + rem))
    return "".join(reversed(out))


def parse_cell_ref(ref: str) -> tuple[int, int]:
    """Return (row_1based, col_0based) for a cell ref like 'C12'."""
    m = _CELL_REF_RE.match(ref.strip())
    if not m:
        raise ValueError(f"Invalid Excel cell reference: {ref!r}")
    return int(m.group(2)), col_to_index(m.group(1))


def _load_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    out: list[str] = []
    for si in root.findall(f"{{{_MAIN_NS}}}si"):
        parts = [t.text or "" for t in si.iter(f"{{{_MAIN_NS}}}t")]
        out.append("".join(parts))
    return out


def _resolve_sheet_targets(zf: zipfile.ZipFile) -> list[tuple[str, str]]:
    """Return ordered list of (sheet_name, zip_member_path) from workbook.xml + rels."""
    wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
    rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    rel_map: dict[str, str] = {}
    for rel in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
        rid = rel.attrib.get("Id", "")
        target = rel.attrib.get("Target", "").lstrip("/")
        if not target.startswith("xl/"):
            target = "xl/" + target
        rel_map[rid] = target

    sheets: list[tuple[str, str]] = []
    for sh in wb_root.findall(f".//{{{_MAIN_NS}}}sheet"):
        name = sh.attrib.get("name", "Sheet")
        rid = sh.attrib.get(f"{{{_REL_NS}}}id", "")
        target = rel_map.get(rid, "")
        if target and target in zf.namelist():
            sheets.append((name, target))
    return sheets


def _parse_numeric(raw: str) -> int | float | str:
    try:
        f = float(raw)
        if f.is_integer() and "e" not in raw.lower():
            return int(f)
        return f
    except ValueError:
        return raw


def read_xlsx(path: str | pathlib.Path) -> dict[str, dict[str, Any]]:
    """Read all sheets from an `.xlsx` file using pure Python stdlib.

    Returns:
        {
            sheet_name: {
                "cells": {"A1": value, ...},
                "formulas": {"C2": "=SUM(...)", ...},
                "rows": [[row1_colA, row1_colB, ...], ...],
                "max_row": int,
                "max_col": int,
            }
        }
    """
    p = pathlib.Path(path)
    result: dict[str, dict[str, Any]] = {}
    with zipfile.ZipFile(p, "r") as zf:
        shared = _load_shared_strings(zf)
        for sheet_name, target in _resolve_sheet_targets(zf):
            root = ET.fromstring(zf.read(target))
            cells: dict[str, Any] = {}
            errors: dict[str, str] = {}
            formulas: dict[str, str] = {}
            grid: dict[int, dict[int, Any]] = {}
            max_row = 0
            max_col = 0

            for row_el in root.findall(f".//{{{_MAIN_NS}}}sheetData/{{{_MAIN_NS}}}row"):
                r_num = int(row_el.attrib.get("r", "0") or 0)
                col_cursor = 0
                for c_el in row_el.findall(f"{{{_MAIN_NS}}}c"):
                    ref = c_el.attrib.get("r", "")
                    if ref and _CELL_REF_RE.match(ref):
                        row_idx, col_idx = parse_cell_ref(ref)
                        col_cursor = col_idx + 1
                    else:
                        row_idx = r_num or (max_row + 1)
                        col_idx = col_cursor
                        col_cursor += 1
                        ref = f"{index_to_col(col_idx)}{row_idx}"

                    t_attr = c_el.attrib.get("t", "")
                    f_el = c_el.find(f"{{{_MAIN_NS}}}f")
                    v_el = c_el.find(f"{{{_MAIN_NS}}}v")
                    is_el = c_el.find(f"{{{_MAIN_NS}}}is")

                    if f_el is not None and f_el.text:
                        formulas[ref] = "=" + f_el.text.lstrip("=")

                    val: Any = None
                    if t_attr == "s" and v_el is not None and v_el.text is not None:
                        s_idx = int(v_el.text)
                        val = shared[s_idx] if 0 <= s_idx < len(shared) else ""
                    elif t_attr == "inlineStr" and is_el is not None:
                        val = "".join(t.text or "" for t in is_el.iter(f"{{{_MAIN_NS}}}t"))
                    elif t_attr == "str" and v_el is not None:
                        val = v_el.text or ""
                    elif t_attr == "b" and v_el is not None:
                        val = v_el.text == "1"
                    elif t_attr == "e" and v_el is not None:
                        val = v_el.text or ""
                        errors[ref] = val
                    elif v_el is not None and v_el.text is not None:
                        val = _parse_numeric(v_el.text)
                    elif ref in formulas:
                        val = formulas[ref]

                    if val is not None:
                        cells[ref] = val
                        grid.setdefault(row_idx, {})[col_idx] = val
                        if row_idx > max_row:
                            max_row = row_idx
                        if col_idx + 1 > max_col:
                            max_col = col_idx + 1

            if max_row * max_col > 3_000_000:
                raise ValueError("Sheet too large for dense preview")
            rows: list[list[Any]] = []
            for r in range(1, max_row + 1):
                rmap = grid.get(r, {})
                rows.append([rmap.get(c) for c in range(max_col)])

            result[sheet_name] = {
                "cells": cells,
                "formulas": formulas,
                "errors": errors,
                "rows": rows,
                "max_row": max_row,
                "max_col": max_col,
            }
    return result


def _set_cell_element_value(c_el: ET.Element, value: Any) -> None:
    """Mutate an OOXML `<c>` element in-place while preserving style `s` and ref `r`."""
    for child in list(c_el):
        c_el.remove(child)

    if value is None or value == "":
        c_el.attrib.pop("t", None)
        return

    if isinstance(value, bool):
        c_el.attrib["t"] = "b"
        v = ET.SubElement(c_el, f"{{{_MAIN_NS}}}v")
        v.text = "1" if value else "0"
    elif isinstance(value, (int, float)):
        c_el.attrib.pop("t", None)
        v = ET.SubElement(c_el, f"{{{_MAIN_NS}}}v")
        v.text = str(value)
    elif isinstance(value, str) and value.startswith("="):
        c_el.attrib.pop("t", None)
        f_el = ET.SubElement(c_el, f"{{{_MAIN_NS}}}f")
        f_el.text = value[1:]
    else:
        c_el.attrib["t"] = "inlineStr"
        is_el = ET.SubElement(c_el, f"{{{_MAIN_NS}}}is")
        t_el = ET.SubElement(is_el, f"{{{_MAIN_NS}}}t")
        sval = str(value)
        if sval != sval.strip() or "\n" in sval:
            t_el.attrib[f"{{{_XML_NS}}}space"] = "preserve"
        t_el.text = sval


def update_xlsx_cells(
    src_path: str | pathlib.Path,
    dst_path: str | pathlib.Path,
    updates: dict[str, dict[str, Any]],
) -> str:
    """Patch specific cells in an existing `.xlsx` file while preserving all styles & sheets.

    Args:
        src_path: Path to source `.xlsx` file.
        dst_path: Destination `.xlsx` path (may equal `src_path`).
        updates: Mapping `{sheet_name: {"C2": 1500000, "D2": "Hợp lệ", "E2": "=SUM(C2:C8)"}}`.
    """
    src = pathlib.Path(src_path)
    dst = pathlib.Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst.with_suffix(".xlsx.tmp")

    with zipfile.ZipFile(src, "r") as zin:
        target_by_name = dict(_resolve_sheet_targets(zin))
        modified_members: dict[str, bytes] = {}

        for sheet_name, cell_map in updates.items():
            if sheet_name not in target_by_name:
                raise KeyError(f"Sheet {sheet_name!r} not found. Available: {list(target_by_name)}")
            member = target_by_name[sheet_name]
            root = ET.fromstring(zin.read(member))
            sheet_data = root.find(f"{{{_MAIN_NS}}}sheetData")
            if sheet_data is None:
                sheet_data = ET.SubElement(root, f"{{{_MAIN_NS}}}sheetData")

            row_elems: dict[int, ET.Element] = {}
            for r_el in sheet_data.findall(f"{{{_MAIN_NS}}}row"):
                r_idx = int(r_el.attrib.get("r", "0") or 0)
                if r_idx > 0:
                    row_elems[r_idx] = r_el

            for raw_ref, val in cell_map.items():
                ref = raw_ref.strip().upper()
                row_idx, col_idx = parse_cell_ref(ref)
                r_el = row_elems.get(row_idx)
                if r_el is None:
                    r_el = ET.Element(f"{{{_MAIN_NS}}}row", {"r": str(row_idx)})
                    inserted = False
                    for i, existing in enumerate(list(sheet_data)):
                        er = int(existing.attrib.get("r", "0") or 0)
                        if er > row_idx:
                            sheet_data.insert(i, r_el)
                            inserted = True
                            break
                    if not inserted:
                        sheet_data.append(r_el)
                    row_elems[row_idx] = r_el

                target_c: ET.Element | None = None
                for c_el in r_el.findall(f"{{{_MAIN_NS}}}c"):
                    if c_el.attrib.get("r", "").upper() == ref:
                        target_c = c_el
                        break
                if target_c is None:
                    target_c = ET.Element(f"{{{_MAIN_NS}}}c", {"r": ref})
                    inserted_c = False
                    for i, existing_c in enumerate(list(r_el)):
                        ec_ref = existing_c.attrib.get("r", "")
                        if ec_ref and _CELL_REF_RE.match(ec_ref):
                            _, ec_col = parse_cell_ref(ec_ref)
                            if ec_col > col_idx:
                                r_el.insert(i, target_c)
                                inserted_c = True
                                break
                    if not inserted_c:
                        r_el.append(target_c)

                _set_cell_element_value(target_c, val)

            modified_members[member] = ET.tostring(root, encoding="utf-8", xml_declaration=True)

        with zipfile.ZipFile(tmp_dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                # Drop calcChain.xml when patching formulas so Excel/LibreOffice rebuilds cleanly
                if item.filename == "xl/calcChain.xml":
                    continue
                if item.filename in modified_members:
                    zout.writestr(item, modified_members[item.filename])
                else:
                    zout.writestr(item, zin.read(item.filename))

    tmp_dst.replace(dst)
    return str(dst)


def write_new_xlsx(dst_path: str | pathlib.Path, sheets: dict[str, list[list[Any]]]) -> str:
    """Create a brand-new valid `.xlsx` file from `{sheet_name: [[row1], [row2], ...]}` using pure stdlib."""
    dst = pathlib.Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    sheet_items = list(sheets.items()) or [("Sheet1", [])]

    ct_overrides = [
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
    ]
    wb_sheets = []
    wb_rels = [
        '<Relationship Id="rIdStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
    ]
    sheet_xmls: dict[str, bytes] = {}

    for idx, (sname, rows) in enumerate(sheet_items, 1):
        rid = f"rId{idx}"
        part = f"worksheets/sheet{idx}.xml"
        ct_overrides.append(
            f'<Override PartName="/xl/{part}" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
        safe_name = sname.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")
        wb_sheets.append(f'<sheet name="{safe_name}" sheetId="{idx}" r:id="{rid}"/>')
        wb_rels.append(
            f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="{part}"/>'
        )

        ws = ET.Element(f"{{{_MAIN_NS}}}worksheet")
        sd = ET.SubElement(ws, f"{{{_MAIN_NS}}}sheetData")
        for r_idx, row in enumerate(rows, 1):
            r_el = ET.SubElement(sd, f"{{{_MAIN_NS}}}row", {"r": str(r_idx)})
            for c_idx, val in enumerate(row):
                if val is None or val == "":
                    continue
                ref = f"{index_to_col(c_idx)}{r_idx}"
                c_el = ET.SubElement(r_el, f"{{{_MAIN_NS}}}c", {"r": ref})
                _set_cell_element_value(c_el, val)
        sheet_xmls[f"xl/{part}"] = ET.tostring(ws, encoding="utf-8", xml_declaration=True)

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        + "".join(ct_overrides)
        + "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<workbook xmlns="{_MAIN_NS}" xmlns:r="{_REL_NS}">'
        "<sheets>" + "".join(wb_sheets) + "</sheets></workbook>"
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_PKG_REL_NS}">'
        + "".join(wb_rels)
        + "</Relationships>"
    )
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<styleSheet xmlns="{_MAIN_NS}">'
        '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
        '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>'
        "</styleSheet>"
    )

    tmp_dst = dst.with_suffix(".xlsx.tmp")
    with zipfile.ZipFile(tmp_dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        zout.writestr("[Content_Types].xml", content_types.encode("utf-8"))
        zout.writestr("_rels/.rels", root_rels.encode("utf-8"))
        zout.writestr("xl/workbook.xml", workbook_xml.encode("utf-8"))
        zout.writestr("xl/_rels/workbook.xml.rels", workbook_rels.encode("utf-8"))
        zout.writestr("xl/styles.xml", styles_xml.encode("utf-8"))
        for member, data in sheet_xmls.items():
            zout.writestr(member, data)

    tmp_dst.replace(dst)
    return str(dst)


def format_xlsx_preview(path: str | pathlib.Path, *, max_rows_per_sheet: int = 80, max_sheets: int = 8, book=None) -> str:
    """Format an `.xlsx` file into a readable coordinate-aware Markdown table preview."""
    data = book if book is not None else read_xlsx(path)
    lines: list[str] = []
    for s_idx, (name, info) in enumerate(data.items()):
        if s_idx >= max_sheets:
            lines.append(f"... (+{len(data) - max_sheets} sheet nữa)")
            break
        lines.append(f"## Sheet: {name} ({info['max_row']} hàng x {info['max_col']} cột)")
        col_headers = [index_to_col(c) for c in range(info["max_col"])]
        if col_headers:
            lines.append("Row | " + " | ".join(col_headers))
        for r_idx, row in enumerate(info["rows"], 1):
            if r_idx > max_rows_per_sheet:
                lines.append(
                    f"... (còn {info['max_row'] - max_rows_per_sheet} dòng — dùng `python_exec` với `import sys; sys.path.insert(0, '/tmp'); import vh_xlsx` để đọc/sửa toàn bộ!)"
                )
                break
            vals = ["" if v is None else str(v) for v in row]
            if any(vals):
                lines.append(f"{r_idx} | " + " | ".join(vals))
        if info["formulas"]:
            sample_f = list(info["formulas"].items())[:15]
            lines.append("Formulas sample: " + ", ".join(f"{k}={v}" for k, v in sample_f))
    return "\n".join(lines)


_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


class _SheetNumbers:
    """Small decimal checker, deliberately not an Excel interpreter. Never execute formulas."""

    def __init__(self, sheet):
        self.sheet = sheet
        self.active = set()
        self.memo = {}

    def total(self, span, *, strict):
        ends = span.upper().replace("$", "").split(":")
        if len(ends) not in (1, 2) or not all(re.fullmatch(r"[A-Z]{1,3}[1-9]\d{0,6}", s) for s in ends):
            raise ValueError("invalid_range")
        a, b = parse_cell_ref(ends[0])
        c, d = parse_cell_ref(ends[-1])
        if c < a or d < b or (c-a+1)*(d-b+1) > 100_000:
            raise ValueError("invalid_range")
        result = Decimal(0)
        for row in range(a, c+1):
            for col in range(b, d+1):
                ref = index_to_col(col) + str(row)
                if not strict and ref not in self.sheet["formulas"] and ref not in self.sheet.get("errors", {}):
                    if type(self.sheet["cells"].get(ref)) not in (int, float):
                        continue  # SUM ignores blanks and text in ranges.
                result += self.number(ref)
        return result

    def expression(self, node):
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return Decimal(str(node.value))
        if isinstance(node, ast.Name) and re.fullmatch(r"[A-Z]{1,3}[1-9]\d{0,6}", node.id):
            return self.number(node.id)
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](self.expression(node.left), self.expression(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            return self.expression(node.operand) * (-1 if isinstance(node.op, ast.USub) else 1)
        raise ValueError("unsupported_formula")

    def number(self, ref):
        if ref in self.memo:
            return self.memo[ref]
        if ref in self.active:
            raise ArithmeticError("circular_reference")
        if len(self.active) >= 64:
            raise ValueError("too_deep")
        formula = self.sheet["formulas"].get(ref)
        if formula:
            expr = formula[1:].replace("$", "").strip().upper()
            self.active.add(ref)
            try:
                match = re.fullmatch(r"SUM\(\s*([A-Z0-9]+:[A-Z0-9]+)\s*\)", expr)
                if match:
                    value = self.total(match[1], strict=False)
                elif len(expr) <= 250 and re.fullmatch(r"[A-Z0-9.+*/() -]+", expr) and "//" not in expr:
                    value = self.expression(ast.parse(expr, mode="eval").body)
                else:
                    raise ValueError("unsupported_formula")
            finally:
                self.active.remove(ref)
        else:
            raw = self.sheet["cells"].get(ref)
            if type(raw) not in (int, float):
                raise ValueError(f"{ref} trống hoặc không phải số")
            value = Decimal(str(raw))
        if not value.is_finite():
            raise ArithmeticError("non_finite")
        self.memo[ref] = value
        return value


def validate_xlsx(book, expected_columns=(), checks=()):
    issues = []
    warnings = []
    verified = skipped = 0
    if not book or not any(sheet["cells"] for sheet in book.values()):
        issues.append("Workbook không có dữ liệu")
    if expected_columns and not any(
        all(col in row for col in expected_columns)
        for sheet in book.values() for row in sheet["rows"][:50]
    ):
        issues.append("Không có dòng tiêu đề chứa đủ các cột yêu cầu trong 50 hàng đầu")
    sheets = {name: _SheetNumbers(info) for name, info in book.items()}
    for name, calc in sheets.items():
        sheet = calc.sheet
        for ref, error in sheet.get("errors", {}).items():
            issues.append(f"{name}!{ref} {error}")
        for ref, formula in sheet["formulas"].items():
            if "#REF!" in re.sub(r'"[^"]*"', "", formula.upper()) or formula.strip() == "=":
                issues.append(f"{name}!{ref} công thức lỗi tham chiếu hoặc rỗng")
                continue
            try:
                value = calc.number(ref)
                cached = sheet["cells"].get(ref)
                if type(cached) in (int, float) and abs(Decimal(str(cached)) - value) > Decimal("0.00000001"):
                    issues.append(f"{name}!{ref} giá trị lưu {cached} khác kết quả tính lại {value}")
                verified += 1
            except ArithmeticError:
                issues.append(f"{name}!{ref} lỗi số học hoặc tham chiếu vòng")
            except (ValueError, SyntaxError, RecursionError):
                skipped += 1
                if len(warnings) < 5:
                    warnings.append(f"{name}!{ref}")
    for i, check in enumerate(checks, 1):
        try:
            calc = sheets[check["sheet"]]
            span = check["range"]
            amount = calc.total(span, strict=True)
            if "expected" not in check and "total_cell" not in check:
                raise ValueError("thiếu expected hoặc total_cell")
            if "total_cell" in check:
                ref = check["total_cell"].upper().replace("$", "")
                if check.get("require_formula") and ref not in calc.sheet["formulas"]:
                    issues.append(f"{check['sheet']}!{ref} thiếu công thức")
                if calc.number(ref) != amount:
                    issues.append(f"{check['sheet']}!{ref} khác tổng {span} = {amount}")
            elif check.get("require_formula"):
                raise ValueError("thiếu total_cell")
            if "expected" in check and amount != Decimal(str(check["expected"])):
                issues.append(f"{check['sheet']}!{span} tổng {amount} khác yêu cầu {check['expected']}")
        except (ArithmeticError, ValueError, TypeError, KeyError, AttributeError, SyntaxError, RecursionError) as exc:
            issues.append(f"Phép đối chiếu {i} không xác minh được ({str(exc)[:90]})")
    return {"issues": issues[:20], "issue_count": len(issues), "formulas_checked": verified,
            "formulas_unverified": skipped, "examples_unverified": warnings, "checks_requested": len(checks)}
