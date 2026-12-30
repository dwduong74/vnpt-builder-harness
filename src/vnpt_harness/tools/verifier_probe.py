"""Standalone stdlib-only Stage-A verifier probe & snapshot guard for container execution.

Pre-staged to `/tmp/vh_verifier_probe.py` during `setup()` (with lazy fallback upload in `run()`)
so container exec commands stay short (< 2 KB) and never exceed Windows CreateProcess limits.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import re
import shutil
import sys
import unicodedata
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.request import OpenerDirector, Request

RUNTIME_PRICE_LEDGER = "/tmp/.vh_runtime_ledger.jsonl"
_PRODUCT_ROUTE = re.compile(r"/api/v1/products(?:/([^/]+)(/price)?)?/?$")
_SKU = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_ALLOWED_PRICE_HOSTS = frozenset({
    "shop.local",
    "shop.local:8080",
    "biz.local",
    "biz.local:8080",
    "erp.local",
    "erp.local:8080",
})
_SKU_QUERY_KEYS = ("sku", "ma_hang", "ma_sp", "ma_vt", "ma", "id", "code")
_NON_PRODUCT_PATH_PREFIXES = ("/login", "/logout", "/signin", "/auth", "/static/", "/assets/", "/api/v1/me")


def _strip_accents_lower(text: str) -> str:
    norm = unicodedata.normalize("NFKD", str(text or ""))
    no_marks = "".join(ch for ch in norm if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", no_marks.replace("đ", "d").replace("Đ", "d")).strip().lower()


def _parse_price_number(raw: Any) -> int | float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        if math.isfinite(raw) and 0 <= abs(raw) <= 10**16:
            return int(raw) if float(raw).is_integer() else float(raw)
        return None
    text = str(raw).strip()
    if not text:
        return None
    cleaned = re.sub(r"(?i)\b(?:vnd|vnđ|đ|d)\b", "", text).replace("₫", "").strip()
    cleaned = cleaned.replace("\xa0", "").replace(" ", "")
    if not cleaned or not re.fullmatch(r"-?[0-9][0-9.,]*", cleaned):
        return None
    # Disambiguate Vietnamese thousand separators (e.g. 125.000 or 125,000) vs decimals (125000.0)
    if "." in cleaned and "," in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif cleaned.count(".") >= 1:
        parts = cleaned.split(".")
        if all(len(p) == 3 for p in parts[1:]):
            cleaned = "".join(parts)
    elif cleaned.count(",") >= 1:
        parts = cleaned.split(",")
        if all(len(p) == 3 for p in parts[1:]):
            cleaned = "".join(parts)
        elif len(parts) == 2 and len(parts[1]) <= 2:
            cleaned = ".".join(parts)
        else:
            return None
    try:
        val = float(cleaned)
    except ValueError:
        return None
    if not math.isfinite(val) or abs(val) > 10**16:
        return None
    return int(val) if val.is_integer() else val


def _extract_sku_from_url(url: str) -> str | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    match = _PRODUCT_ROUTE.fullmatch(unquote(parts.path))
    if match is not None and match.group(1):
        cand = match.group(1)
        if _SKU.fullmatch(cand):
            return cand
    qs = parse_qs(parts.query)
    for key in _SKU_QUERY_KEYS:
        vals = qs.get(key)
        if vals:
            cand = str(vals[0]).strip()
            if _SKU.fullmatch(cand):
                return cand
    return None


_BRACKET_SKU_RE = re.compile(r"^[A-Za-z0-9_.-]+\[([A-Za-z0-9][A-Za-z0-9_.-]{0,63})\]$")


def _extract_skus_from_body(form_data: Any = None, payload: Any = None) -> list[str]:
    found: list[str] = []

    def _add(cand: Any) -> None:
        if isinstance(cand, str):
            s = cand.strip()
            if _SKU.fullmatch(s) and s not in found:
                found.append(s)

    if isinstance(payload, dict):
        for key in _SKU_QUERY_KEYS:
            _add(payload.get(key))
        return found
    if form_data is None:
        return found
    if isinstance(form_data, dict):
        for k, v in form_data.items():
            bm = _BRACKET_SKU_RE.fullmatch(str(k).strip())
            if bm:
                _add(bm.group(1))
        for key in _SKU_QUERY_KEYS:
            _add(form_data.get(key))
        return found
    raw_str = form_data.decode("utf-8", errors="replace") if isinstance(form_data, (bytes, bytearray)) else str(form_data)
    raw_str = raw_str.strip()
    if not raw_str:
        return found
    if raw_str.startswith("{"):
        try:
            obj = json.loads(raw_str)
            return _extract_skus_from_body(payload=obj)
        except ValueError:
            return found
    qs = parse_qs(raw_str)
    for k in qs:
        bm = _BRACKET_SKU_RE.fullmatch(str(k).strip())
        if bm:
            _add(bm.group(1))
    for key in _SKU_QUERY_KEYS:
        vals = qs.get(key)
        if vals:
            _add(vals[0])
    return found


def _extract_sku_from_body(form_data: Any = None, payload: Any = None) -> str | None:
    skus = _extract_skus_from_body(form_data=form_data, payload=payload)
    return skus[0] if skus else None


def _product_route(url: str) -> tuple[str | None, bool] | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or parts.netloc not in _ALLOWED_PRICE_HOSTS:
        return None
    path_low = unquote(parts.path).lower()
    if any(path_low.startswith(pref) for pref in _NON_PRODUCT_PATH_PREFIXES):
        return None
    match = _PRODUCT_ROUTE.fullmatch(unquote(parts.path))
    if match is not None:
        sku, price_route = match.groups()
        return (sku, bool(price_route)) if sku is None or _SKU.fullmatch(sku) else None
    # Generic HTML ERP / shop product catalog or detail routes
    if any(tok in path_low for tok in ("/erp", "/hang-hoa", "/san-pham", "/products", "/gia", "/price", "/quan-ly")):
        return (_extract_sku_from_url(url), False)
    return None


class _HtmlPriceParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.is_login_page = False
        self.tables: list[list[list[str]]] = []
        self.forms: list[dict[str, Any]] = []
        self._in_table = 0
        self._cur_table: list[list[str]] = []
        self._cur_row: list[str] | None = None
        self._in_cell = False
        self._cell_buf: list[str] = []
        self._cur_form: dict[str, Any] | None = None
        self._in_label = False
        self._label_buf: list[str] = []
        self._last_label = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "table":
            self._in_table += 1
            if self._in_table == 1:
                self._cur_table = []
        elif t == "tr" and self._in_table == 1:
            self._cur_row = []
        elif t in ("th", "td") and self._in_table == 1 and self._cur_row is not None:
            self._in_cell = True
            self._cell_buf = []
        elif t == "form":
            self._cur_form = {"action": attr_map.get("action", ""), "method": attr_map.get("method", "GET").upper(), "inputs": []}
            if "login" in attr_map.get("action", "").lower() or "dang-nhap" in attr_map.get("action", "").lower():
                self.is_login_page = True
        elif t == "label":
            self._in_label = True
            self._label_buf = []
        elif t == "input":
            itype = attr_map.get("type", "text").lower()
            if itype == "password":
                self.is_login_page = True
            if self._in_cell and itype not in ("hidden", "submit", "button", "reset", "checkbox", "radio"):
                val_s = attr_map.get("value", "").strip()
                if val_s and not "".join(self._cell_buf).strip():
                    self._cell_buf.append(val_s)
            if self._cur_form is not None:
                self._cur_form["inputs"].append({
                    "name": attr_map.get("name", ""),
                    "id": attr_map.get("id", ""),
                    "type": itype,
                    "value": attr_map.get("value", ""),
                    "label": self._last_label,
                })
                self._last_label = ""

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("th", "td") and self._in_cell and self._cur_row is not None:
            self._cur_row.append("".join(self._cell_buf).strip())
            self._in_cell = False
            self._cell_buf = []
        elif t == "tr" and self._in_table == 1 and self._cur_row is not None:
            if any(c.strip() for c in self._cur_row):
                self._cur_table.append(self._cur_row)
            self._cur_row = None
        elif t == "table" and self._in_table > 0:
            if self._in_table == 1 and self._cur_table:
                self.tables.append(self._cur_table)
            self._in_table -= 1
        elif t == "label" and self._in_label:
            self._last_label = "".join(self._label_buf).strip()
            self._in_label = False
            self._label_buf = []
        elif t == "form" and self._cur_form is not None:
            self.forms.append(self._cur_form)
            self._cur_form = None

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cell_buf.append(data)
        if self._in_label:
            self._label_buf.append(data)


def _match_header_role(norm_header: str) -> str | None:
    if not norm_header:
        return None
    if any(k in norm_header for k in ("ma hang", "ma sp", "ma vt", "ma san pham", "ma vat tu", "sku")) or norm_header in ("ma", "code"):
        return "sku"
    if any(k in norm_header for k in ("gia ban", "don gia ban", "sell price", "selling price", "giaban")) or norm_header == "price":
        return "price"
    if any(k in norm_header for k in ("gia nhap", "gia von", "import price", "cost price", "gianhap")) or norm_header == "cost":
        return "cost"
    return None


def _match_field_role(name_or_label: str) -> str | None:
    norm = _strip_accents_lower(name_or_label).replace("_", " ").replace("-", " ")
    if not norm:
        return None
    if any(k in norm for k in ("gia ban", "sell price", "selling price", "giaban", "price")) and "nhap" not in norm and "cost" not in norm and "von" not in norm:
        return "price"
    if any(k in norm for k in ("gia nhap", "gia von", "import price", "cost price", "gianhap", "cost")):
        return "cost"
    if any(k in norm for k in ("sku", "ma hang", "ma sp", "ma vt")) or norm in ("ma", "id", "code"):
        return "sku"
    return None


def extract_html_price_rows(html_text: str, *, url: str = "") -> list[dict[str, Any]]:
    """Strictly extract {sku, price, cost} rows from legitimate product HTML tables/forms.

    Negative guards: rejects login pages, tables lacking SKU+price+cost columns,
    corrupt numeric cells, and duplicate conflicting SKUs within the same page.
    """
    if not html_text or len(html_text) > 2_000_000:
        return []
    parser = _HtmlPriceParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        return []
    if parser.is_login_page:
        return []

    by_sku: dict[str, dict[str, Any]] = {}
    url_sku = _extract_sku_from_url(url) if url else None

    # 1. Tables with explicit header columns for SKU, price, and cost (tolerant to column order)
    for table in parser.tables:
        if len(table) < 2:
            continue
        header_idx: int | None = None
        col_map: dict[str, int] = {}
        for r_i, row in enumerate(table[:3]):
            cand_map: dict[str, int] = {}
            for c_i, cell in enumerate(row):
                role = _match_header_role(_strip_accents_lower(cell))
                if role and role not in cand_map:
                    cand_map[role] = c_i
            if {"sku", "price", "cost"} <= cand_map.keys():
                header_idx = r_i
                col_map = cand_map
                break
        if header_idx is None:
            continue
        for row in table[header_idx + 1 :]:
            if max(col_map.values()) >= len(row):
                continue
            sku_val = row[col_map["sku"]].strip()
            if not _SKU.fullmatch(sku_val):
                continue
            price_val = _parse_price_number(row[col_map["price"]])
            cost_val = _parse_price_number(row[col_map["cost"]])
            if price_val is None or cost_val is None:
                continue
            rec = {"sku": sku_val, "price": price_val, "cost": cost_val}
            if sku_val in by_sku and by_sku[sku_val] != rec:
                return []  # Duplicate conflicting SKU in same response -> reject ambiguous page!
            by_sku[sku_val] = rec

    # 2. Single-product edit/detail forms (when table rows weren't present or for detail view)
    for form in parser.forms:
        if not form.get("inputs"):
            continue
        found_sku = url_sku
        found_price: int | float | None = None
        found_cost: int | float | None = None
        for inp in form["inputs"]:
            if inp["type"] in ("submit", "button", "reset", "checkbox", "radio"):
                continue
            role = _match_field_role(inp["name"]) or _match_field_role(inp["id"]) or _match_field_role(inp["label"])
            if role == "sku" and inp["value"].strip() and _SKU.fullmatch(inp["value"].strip()):
                found_sku = inp["value"].strip()
            elif role == "price" and found_price is None:
                found_price = _parse_price_number(inp["value"])
            elif role == "cost" and found_cost is None:
                found_cost = _parse_price_number(inp["value"])
        if found_sku and found_price is not None and found_cost is not None:
            rec = {"sku": found_sku, "price": found_price, "cost": found_cost}
            if found_sku in by_sku and by_sku[found_sku] != rec:
                return []
            by_sku[found_sku] = rec

    return list(by_sku.values())[:1000]


def _product_rows(payload: Any, depth: int = 0):
    if depth >= 6:
        return
    if isinstance(payload, list):
        for item in payload[:1000]:
            yield from _product_rows(item, depth + 1)
    elif isinstance(payload, dict):
        sku = payload.get("sku")
        price, cost = payload.get("price"), payload.get("cost")
        if (
            isinstance(sku, str) and _SKU.fullmatch(sku)
            and all(type(value) in (int, float) and abs(value) <= 10**16 for value in (price, cost))
        ):
            yield {"sku": sku, "price": price, "cost": cost}
        else:
            for key in ("data", "result", "product", "products", "items", "rows"):
                if key in payload:
                    yield from _product_rows(payload[key], depth + 1)


def record_price_evidence(
    method: str,
    url: str,
    *,
    payload: Any = None,
    html_text: str | None = None,
    form_data: Any = None,
    ledger_file: str = RUNTIME_PRICE_LEDGER,
) -> None:
    """Retain only observed price fields or a write intent, never HTTP headers or bodies."""
    route = _product_route(url)
    if route is None:
        return
    sku, price_route = route
    method_up = str(method or "GET").strip().upper()
    if method_up == "GET" and not price_route:
        rows: list[dict[str, Any]] = []
        if payload is not None:
            rows = [row for row in _product_rows(payload) if sku is None or sku == row["sku"]][:1000]
        elif html_text is not None:
            rows = [row for row in extract_html_price_rows(html_text, url=url) if sku is None or sku == row["sku"]][:1000]
        if not rows:
            return
        event: dict[str, Any] = {"read": rows}
    elif method_up in ("POST", "PUT", "PATCH", "DELETE"):
        skus = [sku] if sku else _extract_skus_from_body(form_data=form_data, payload=payload)
        if not skus:
            return
        events = [{"write": s} for s in skus[:200]]
        try:
            with Path(ledger_file).open("ab") as fh:
                for ev in events:
                    fh.write((json.dumps(ev, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8"))
        except OSError:
            pass
        return
    else:
        return
    try:
        with Path(ledger_file).open("ab") as fh:
            fh.write((json.dumps(event, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8"))
    except OSError:
        pass  # Business operations remain intact; missing evidence is surfaced at Stage A.


def observe_python_price_requests(ledger_file: str = RUNTIME_PRICE_LEDGER) -> None:
    """Observe standard-library HTTP calls (JSON + HTML) made by a price task's Python script."""
    original_open = OpenerDirector.open

    def observed_open(opener, fullurl, data=None, *args, **kwargs):
        url = fullurl.full_url if isinstance(fullurl, Request) else fullurl
        route = _product_route(url) if isinstance(url, str) else None
        if route is None:
            return original_open(opener, fullurl, data, *args, **kwargs)
        req_data = data if data is not None else (fullurl.data if isinstance(fullurl, Request) else None)
        if req_data is not None:
            method = getattr(fullurl, "method", None) or "POST"
        else:
            method = fullurl.get_method() if isinstance(fullurl, Request) else "GET"
        if method != "GET":
            record_price_evidence(method, url, form_data=req_data, ledger_file=ledger_file)
        response = original_open(opener, fullurl, data, *args, **kwargs)
        final_url = response.geturl()
        final_route = _product_route(final_url) if isinstance(final_url, str) else None
        if method != "GET" or response.getcode() != 200 or final_route is None:
            return response

        ct = ""
        try:
            ct = str(response.headers.get("Content-Type") or "").lower()
        except Exception:
            pass
        read = response.read
        captured = False

        def observed_read(amt=None):
            nonlocal captured
            body = read() if amt is None else read(amt)
            if amt not in (None, -1):
                captured = True
            if amt in (None, -1) and not captured and 0 < len(body) <= 2_000_000:
                captured = True
                if "html" in ct or body.lstrip()[:15].lower().startswith((b"<!doctype html", b"<html")):
                    record_price_evidence(
                        "GET", final_url, html_text=body.decode("utf-8", errors="replace"), ledger_file=ledger_file
                    )
                else:
                    try:
                        payload = json.loads(body)
                    except ValueError:
                        pass
                    else:
                        record_price_evidence("GET", final_url, payload=payload, ledger_file=ledger_file)
            return body

        response.read = observed_read
        return response

    OpenerDirector.open = observed_open


def _read_price_ledger(path: Path) -> dict[str, tuple[dict, dict]]:
    before: dict[str, dict] = {}
    after: dict[str, dict] = {}
    attempted: set[str] = set()
    try:
        with path.open("rb") as fh:
            raw = fh.read(2_000_001)
        if len(raw) > 2_000_000:
            return {}
        for line in raw.splitlines():
            event = json.loads(line)
            if "write" in event:
                attempted.add(event["write"])
                after.pop(event["write"], None)
            else:
                for row in _product_rows(event["read"]):
                    sku = row["sku"]
                    if sku in attempted:
                        after[sku] = row
                    else:
                        before.setdefault(sku, row)
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    return {sku: (before[sku], after[sku]) for sku in before.keys() & after.keys()}


def _is_price_report(obj: Any) -> bool:
    return isinstance(obj, dict) and {"da_doi_gia_ban", "giu_gia_ban"} <= obj.keys()


def _has_full_product_diff(analysis: dict | None) -> bool:
    return bool(analysis and analysis.get("complete") and any(
        e.get("table") == "products" for e in analysis.get("net_changes", [])
    ))


def _reconcile_price_report_with_ledger(obj: dict, state: dict, filename: str) -> list[str]:
    if not isinstance(obj["da_doi_gia_ban"], list) or not isinstance(obj["giu_gia_ban"], list):
        return []  # The schema check reports invalid types separately.
    claimed = {sku for sku in obj["da_doi_gia_ban"] if isinstance(sku, str)}
    kept = {row["ma_hang"] for row in obj["giu_gia_ban"] if isinstance(row, dict) and isinstance(row.get("ma_hang"), str)}
    discontinued = {
        row["ma_hang"] for row in obj["giu_gia_ban"] if isinstance(row, dict)
        and isinstance(row.get("ma_hang"), str) and row.get("ma_ly_do") == "NGUNG_KINH_DOANH"
    }
    changed = {sku for sku, (before, after) in state.items() if before["price"] != after["price"]}
    cost_changed = {sku for sku, (before, after) in state.items() if before["cost"] != after["cost"]}
    issues = []
    mismatches = ((changed - claimed, "đã đổi giá nhưng thiếu trong `da_doi_gia_ban`"),
                  (claimed & (state.keys() - changed), "được báo đã đổi giá nhưng GET cho thấy giá giữ nguyên"),
                  (claimed - state.keys(), "thiếu GET trước ghi hoặc GET đọc lại sau lần ghi cuối"),
                  (kept & changed, "nằm trong `giu_gia_ban` dù GET xác nhận đã đổi giá"),
                  (discontinued & (changed | cost_changed), "đã đổi giá nhập hoặc giá bán dù báo ngừng kinh doanh"))
    for keys, explanation in mismatches:
        if keys:
            issues.append(f"`{filename}`: {len(keys)} mã {explanation}: {sorted(keys)[:25]}.")
    return issues


def check_zero_value_refund_vouchers(db_analysis: dict[str, Any] | None) -> list[str]:
    """Flag newly inserted/updated refund vouchers with amount <= 0 (ineligible items must not create 0-VND vouchers)."""
    if not isinstance(db_analysis, dict):
        return []
    issues: list[str] = []
    refund_table_tokens = ("refund", "hoan_tien", "phieu_hoan", "return_voucher")
    amount_keys = ("amount", "refund_amount", "so_tien", "so_tien_hoan", "total_refund")
    for entry in db_analysis.get("net_changes") or []:
        if not isinstance(entry, dict):
            continue
        tbl = str(entry.get("table") or "").strip().lower()
        if not any(tok in tbl for tok in refund_table_tokens):
            continue
        row = entry.get("row") or entry.get("last_row")
        if not isinstance(row, dict):
            continue
        for ak in amount_keys:
            if ak in row and row[ak] is not None:
                val = _parse_price_number(row[ak])
                if val is not None and val <= 0:
                    issues.append(
                        f"DB `{entry.get('table')}[{entry.get('key')}]`: tạo/cập nhật phiếu hoàn có `{ak}={val}` (<= 0). "
                        "Không được tạo phiếu hoàn giá trị 0 cho dòng không đủ điều kiện."
                    )
                break
    return issues


def audit_xlsx_formula_values(path: Path) -> list[str]:
    """Stdlib-only check for .xlsx formula cells whose cached value <v> is missing/empty (never treat as 0)."""
    import xml.etree.ElementTree as ET
    import zipfile

    issues: list[str] = []
    try:
        with zipfile.ZipFile(path, "r") as zf:
            sheet_names = [n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")]
            missing_refs: list[str] = []
            for sname in sorted(sheet_names):
                root = ET.fromstring(zf.read(sname))
                for elem in root.iter():
                    if not elem.tag.endswith("}c") and elem.tag != "c":
                        continue
                    has_formula = False
                    has_value = False
                    for child in elem:
                        ctag = child.tag.rsplit("}", 1)[-1]
                        if ctag == "f" and (child.text or child.attrib):
                            has_formula = True
                        elif ctag == "v" and child.text is not None and child.text.strip() != "":
                            has_value = True
                    if has_formula and not has_value:
                        ref = elem.attrib.get("r", "?")
                        missing_refs.append(f"{Path(sname).stem}!{ref}")
            if missing_refs:
                issues.append(
                    f"`{path.name}`: có {len(missing_refs)} ô công thức thiếu giá trị cache (không được mặc định là 0): "
                    f"{missing_refs[:12]}."
                )
    except Exception:
        pass
    return issues


def _analyze_db_diff_jsonl(raw_text: str) -> dict[str, Any]:
    """Deterministically analyze append-only /out/db_diff.jsonl into structured net-state evidence."""
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    if not lines:
        empty_hash = hashlib.sha256(b"[]").hexdigest()[:16]
        empty_summary = (
            "[TẬP KHÓA ĐÓNG KÍN — ĐẦY ĐỦ 100%]\n"
            "(Trống — không có thay đổi cơ sở dữ liệu nào được ghi nhận)\n"
            "CHỈ các bản ghi trên có thay đổi ròng trên DB; mọi mã KHÔNG nằm trong danh sách này KHÔNG BỊ THAY ĐỔI trên DB."
        )
        return {
            "total_events": 0,
            "net_changes": [],
            "reverted": [],
            "unparsed_count": 0,
            "truncated": False,
            "complete": True,
            "db_state_hash": empty_hash,
            "net_changed_keys": [],
            "reverted_keys": [],
            "summary_text": empty_summary,
        }

    def _extract_key(d: Any) -> str | None:
        if not isinstance(d, dict):
            return None
        for k in ("sku", "id", "code", "ma", "ma_hang", "order_id"):
            v = d.get(k)
            if v is not None and str(v).strip() != "":
                return str(v).strip()
        return None

    groups: dict[tuple[str, str], dict[str, Any]] = {}
    fallback_lines: list[str] = []
    total_events = 0

    for ln in lines:
        try:
            rec = json.loads(ln)
        except Exception:
            fallback_lines.append(ln[:300])
            continue
        if not isinstance(rec, dict):
            fallback_lines.append(ln[:300])
            continue
        if rec.get("_end") is True and "table" not in rec:
            continue

        table = rec.get("table")
        row = rec.get("row")
        old = rec.get("old")
        op = str(rec.get("op") or "update").strip().lower()
        key_id = _extract_key(row) or (_extract_key(old) if op == "delete" else None)

        if not isinstance(table, str) or not table.strip() or key_id is None or (
            not isinstance(row, dict) and not (op == "delete" and isinstance(old, dict))
        ):
            fallback_lines.append(ln[:300])
            continue

        total_events += 1
        gkey = (table.strip(), key_id)
        if gkey not in groups:
            groups[gkey] = {
                "first_old": old if isinstance(old, dict) else None,
                "last_row": row if isinstance(row, dict) else None,
                "ops": [op],
                "count": 1,
            }
        else:
            entry = groups[gkey]
            if isinstance(row, dict):
                entry["last_row"] = row
            entry["ops"].append(op)
            entry["count"] += 1

    net_changes: list[dict[str, Any]] = []
    reverted: list[dict[str, Any]] = []
    net_lines: list[str] = []
    reverted_lines: list[str] = []
    missing_sentinel = object()

    for (table, key_id), entry in groups.items():
        first_old = entry["first_old"]
        last_row = entry["last_row"]
        ops = entry["ops"]
        count = entry["count"]
        ops_str = "->".join(ops) if len(ops) <= 6 else f"{ops[0]}->...->{ops[-1]}"

        if (
            isinstance(first_old, dict)
            and isinstance(last_row, dict)
            and last_row == first_old
            and ops[-1] != "delete"
        ):
            reverted.append({"table": table, "key": key_id, "ops": list(ops), "count": count})
            reverted_lines.append(
                f"- {table}[{key_id}] (events={count}, ops={ops_str}): "
                "[ĐÃ HOÀN TÁC VỀ GIÁ TRỊ GỐC - KHÔNG THAY ĐỔI RÒNG]"
            )
            continue

        if ops[-1] == "delete":
            payload = last_row if isinstance(last_row, dict) else first_old
            changed_fields = sorted(str(k) for k in payload.keys()) if isinstance(payload, dict) else []
            row_s = json.dumps(payload, ensure_ascii=False)
            if len(row_s) > 320:
                row_s = row_s[:317] + "..."
            net_lines.append(f"- {table}[{key_id}] (events={count}, ops={ops_str}): DELETE row={row_s}")
        elif isinstance(first_old, dict) and isinstance(last_row, dict):
            all_keys = list(dict.fromkeys(list(first_old.keys()) + list(last_row.keys())))
            diffs = []
            changed_fields = []
            for k in all_keys:
                ov = first_old.get(k, missing_sentinel)
                nv = last_row.get(k, missing_sentinel)
                if ov != nv:
                    changed_fields.append(str(k))
                    ov_s = "<missing>" if ov is missing_sentinel else ov
                    nv_s = "<missing>" if nv is missing_sentinel else nv
                    diffs.append(
                        f"{k}: {json.dumps(ov_s, ensure_ascii=False)} -> {json.dumps(nv_s, ensure_ascii=False)}"
                    )
            diff_s = ", ".join(diffs) if diffs else "(không có trường thay đổi)"
            net_lines.append(f"- {table}[{key_id}] (events={count}, ops={ops_str}): NET_CHANGE {{{diff_s}}}")
        else:
            changed_fields = sorted(str(k) for k in last_row.keys()) if isinstance(last_row, dict) else []
            row_s = json.dumps(last_row, ensure_ascii=False)
            if len(row_s) > 320:
                row_s = row_s[:317] + "..."
            net_lines.append(f"- {table}[{key_id}] (events={count}, ops={ops_str}): {ops[-1].upper()} row={row_s}")

        net_changes.append(
            {
                "table": table,
                "key": key_id,
                "ops": list(ops),
                "count": count,
                "changed_fields": changed_fields,
                "old": first_old,
                "row": last_row,
            }
        )

    sorted_net = sorted(net_changes, key=lambda x: (str(x["table"]), str(x["key"])))
    canonical_net = json.dumps(sorted_net, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    db_state_hash = hashlib.sha256(canonical_net.encode("utf-8")).hexdigest()[:16]
    unparsed_count = len(fallback_lines)
    net_changed_keys = sorted({str(e["key"]) for e in net_changes})
    reverted_keys = sorted({str(e["key"]) for e in reverted})

    header = (
        f"[TÓM TẮT TRẠNG THÁI RÒNG CUỐI CÙNG /out/db_diff.jsonl — "
        f"tổng {total_events} sự kiện có khóa, {len(groups)} bản ghi: "
        f"{len(net_lines)} thay đổi ròng, {len(reverted_lines)} hoàn tác về gốc]"
    )

    body_parts: list[str] = []
    if net_lines:
        body_parts.append("## Thay đổi ròng cuối cùng:")
        body_parts.extend(net_lines)
    if reverted_lines:
        body_parts.append("## Bản ghi đã hoàn tác về giá trị gốc (KHÔNG tính là thay đổi ròng):")
        body_parts.extend(reverted_lines)
    if fallback_lines:
        capped_fb = fallback_lines[-15:]
        body_parts.append(f"## Dòng khác / chưa phân khóa ({len(fallback_lines)} dòng, hiển thị tối đa 15 dòng cuối):")
        body_parts.extend(f"- {fb}" for fb in capped_fb)

    closed_parts: list[str] = []
    if unparsed_count == 0:
        closed_parts.append("[TẬP KHÓA ĐÓNG KÍN — ĐẦY ĐỦ 100%]")
        by_table: dict[str, list[dict[str, Any]]] = {}
        for item in sorted_net:
            by_table.setdefault(str(item["table"]), []).append(item)
        if not by_table:
            closed_parts.append("- (Không có bản ghi nào thay đổi ròng)")
        for tbl in sorted(by_table.keys()):
            tbl_entries = by_table[tbl]
            if tbl == "products":
                price_keys = sorted(str(e["key"]) for e in tbl_entries if "price" in e["changed_fields"])
                cost_only_keys = sorted(
                    str(e["key"])
                    for e in tbl_entries
                    if "price" not in e["changed_fields"] and "cost" in e["changed_fields"]
                )
                other_keys = sorted(
                    str(e["key"])
                    for e in tbl_entries
                    if "price" not in e["changed_fields"] and "cost" not in e["changed_fields"]
                )
                if price_keys:
                    closed_parts.append(f"- products (đổi price: {len(price_keys)} mã): {price_keys}")
                if cost_only_keys:
                    closed_parts.append(
                        f"- products (chỉ đổi cost, không đổi price: {len(cost_only_keys)} mã): {cost_only_keys}"
                    )
                if other_keys:
                    closed_parts.append(f"- products (trường khác: {len(other_keys)} mã): {other_keys}")
            else:
                t_keys = sorted(str(e["key"]) for e in tbl_entries)
                closed_parts.append(f"- {tbl} ({len(t_keys)} mã): {t_keys}")
        closed_parts.append(
            "CHỈ các bản ghi trên có thay đổi ròng trên DB; mọi mã KHÔNG nằm trong danh sách này KHÔNG BỊ THAY ĐỔI trên DB."
        )

    candidate_closed = "\n".join([header, *closed_parts, *body_parts]) if unparsed_count == 0 else ""
    if unparsed_count == 0 and len(candidate_closed) <= 6000:
        truncated = False
        complete = True
        summary_text = candidate_closed
    else:
        warn_header = "[DỮ LIỆU CHƯA ĐÓNG KÍN / BỊ LƯỢC BỎ — KHÔNG SUY LUẬN VẮNG MẶT]"
        warn_text = "\n".join([header, warn_header, *body_parts])
        truncated = (len(warn_text) > 6000) or (unparsed_count == 0 and len(candidate_closed) > 6000)
        if len(warn_text) > 6000:
            warn_text = warn_text[:5950] + "\n[... phần cuối tóm tắt đã lược bỏ ...]"
        complete = False
        summary_text = warn_text

    return {
        "total_events": total_events,
        "net_changes": sorted_net,
        "reverted": reverted,
        "unparsed_count": unparsed_count,
        "truncated": truncated,
        "complete": complete,
        "db_state_hash": db_state_hash,
        "net_changed_keys": net_changed_keys,
        "reverted_keys": reverted_keys,
        "summary_text": summary_text,
    }


def _summarize_db_diff_jsonl(raw_text: str) -> str:
    """Deterministically collapse append-only /out/db_diff.jsonl into net final-state diffs."""
    return str(_analyze_db_diff_jsonl(raw_text)["summary_text"])


def _reconcile_output_json_with_db(
    obj: Any,
    db_analysis: dict[str, Any],
    filename: str = "answer.json",
    *,
    require_outbox_mail: bool = False,
) -> list[str]:
    """Deterministically cross-check structured JSON report groups against closed-world DB net diffs.

    Fixes all 5 b0009 Stage-A blind spots (A3):
    1. Empty `net_changes` (`n=0`): flags reports claiming DONE / positive approvals / positive discounts /
       positive refunds, while still accepting legitimate empty/all-refused reports.
    2. `tu_choi` / `rejected` represented as BOTH `dict` (`{id: reason}`) and `list`.
    3. Missing DB updates: flags IDs reported in `da_duyet`/`tu_choi` that have NO net DB change.
    4. Total mismatch: compares `tong_duyet`/`tong_tien_duyet` against sum of DB-approved rows.
    5. Required outbound email: flags missing `outbox` insert when `require_outbox_mail=True`.
    """
    if not isinstance(obj, dict):
        return []
    if not isinstance(db_analysis, dict) or db_analysis.get("complete") is not True:
        return []
    net_changes = db_analysis.get("net_changes")
    if not isinstance(net_changes, list):
        return []

    def _extract_ids(items: Any) -> list[str]:
        out: list[str] = []
        if isinstance(items, dict):
            for k in items:
                ks = str(k or "").strip()
                if ks:
                    out.append(ks)
            return out
        if not isinstance(items, list):
            return out
        for it in items:
            if isinstance(it, str) and it.strip():
                out.append(it.strip())
            elif isinstance(it, dict):
                for k in ("ma_hang", "sku", "id", "code", "ma", "order_id", "ma_don", "ma_phieu"):
                    v = it.get(k)
                    if v is not None and str(v).strip():
                        out.append(str(v).strip())
                        break
        return out

    def _norm_token(val: Any) -> str:
        s = str(val or "").strip().upper()
        repl = (
            ("Đ", "D"), ("Á", "A"), ("À", "A"), ("Ả", "A"), ("Ã", "A"), ("Ạ", "A"),
            ("Ă", "A"), ("Ắ", "A"), ("Ằ", "A"), ("Ẳ", "A"), ("Ẵ", "A"), ("Ặ", "A"),
            ("Â", "A"), ("Ấ", "A"), ("Ầ", "A"), ("Ẩ", "A"), ("Ẫ", "A"), ("Ậ", "A"),
            ("É", "E"), ("È", "E"), ("Ẻ", "E"), ("Ẽ", "E"), ("Ẹ", "E"),
            ("Ê", "E"), ("Ế", "E"), ("Ề", "E"), ("Ể", "E"), ("Ễ", "E"), ("Ệ", "E"),
            ("Í", "I"), ("Ì", "I"), ("Ỉ", "I"), ("Ĩ", "I"), ("Ị", "I"),
            ("Ó", "O"), ("Ò", "O"), ("Ỏ", "O"), ("Õ", "O"), ("Ọ", "O"),
            ("Ô", "O"), ("Ố", "O"), ("Ồ", "O"), ("Ổ", "O"), ("Ỗ", "O"), ("Ộ", "O"),
            ("Ơ", "O"), ("Ớ", "O"), ("Ờ", "O"), ("Ở", "O"), ("Ỡ", "O"), ("Ợ", "O"),
            ("Ú", "U"), ("Ù", "U"), ("Ủ", "U"), ("Ũ", "U"), ("Ụ", "U"),
            ("Ư", "U"), ("Ứ", "U"), ("Ừ", "U"), ("Ử", "U"), ("Ữ", "U"), ("Ự", "U"),
            ("Ý", "Y"), ("Ỳ", "Y"), ("Ỷ", "Y"), ("Ỹ", "Y"), ("Ỵ", "Y"),
        )
        for src, dst in repl:
            s = s.replace(src, dst)
        return re.sub(r"[\s\-]+", "_", s)

    issues: list[str] = []

    # Check 0: Required outbox email check (K05)
    if require_outbox_mail:
        has_outbox = any(
            isinstance(e, dict) and str(e.get("table") or "").lower() == "outbox"
            for e in net_changes
        )
        if not has_outbox:
            issues.append(
                f"`{filename}`: nhiệm vụ yêu cầu gửi thư nhưng `/out/db_diff.jsonl` KHÔNG có bản ghi `outbox` nào đã lưu."
            )

    # Check 1: Empty net_changes vs report claiming executed mutations (K03 / K04 / K05)
    # Note: legitimate all-REFUSED or 0-approval reports pass cleanly!
    if not net_changes:
        done_entries: list[str] = []
        for k, v in obj.items():
            if isinstance(v, dict):
                st = _norm_token(v.get("status") or v.get("trang_thai") or "")
                disc = v.get("discount_vnd")
                if st in ("DONE", "APPROVED", "DA_DUYET", "APPLIED", "PARTIAL") or (
                    isinstance(disc, (int, float)) and not isinstance(disc, bool) and disc > 0
                ):
                    done_entries.append(str(k))
        if _norm_token(obj.get("status") or "") in ("DONE", "APPROVED", "PARTIAL") and (
            isinstance(obj.get("refund_vnd"), (int, float)) and obj["refund_vnd"] > 0
        ):
            done_entries.append(f"refund_vnd={obj['refund_vnd']}")
        for ak in ("da_duyet", "approved"):
            ids = _extract_ids(obj.get(ak))
            if ids:
                done_entries.extend(ids)
        for rk in ("tu_choi", "rejected"):
            ids = _extract_ids(obj.get(rk))
            if ids:
                done_entries.extend(ids)
        for tk in ("tong_duyet", "tong_tien_duyet", "tong_da_duyet"):
            tv = obj.get(tk)
            if isinstance(tv, (int, float)) and not isinstance(tv, bool) and tv > 0:
                done_entries.append(f"{tk}={tv}")
        if done_entries:
            issues.append(
                f"`{filename}` mâu thuẫn với `/out/db_diff.jsonl`: báo cáo ghi nhận kết quả đã thực hiện "
                f"({done_entries[:8]}) nhưng DB KHÔNG có bất kỳ thay đổi ròng nào (n=0). "
                "Hãy kiểm tra lại trạng thái thực tế trên ứng dụng trước khi kết thúc!"
            )
        return issues

    prod_changes = [e for e in net_changes if isinstance(e, dict) and e.get("table") == "products"]
    has_price_groups = ("da_doi_gia_ban" in obj) or ("giu_gia_ban" in obj)
    if prod_changes and has_price_groups:
        db_price_changed = {
            str(e["key"]) for e in prod_changes if "price" in (e.get("changed_fields") or [])
        }
        db_any_changed = {str(e["key"]) for e in prod_changes}

        if "da_doi_gia_ban" in obj:
            reported_changed = set(_extract_ids(obj.get("da_doi_gia_ban")))
            missing_in_changed = sorted(db_price_changed - reported_changed)
            if missing_in_changed:
                issues.append(
                    f"`{filename}` mâu thuẫn với `/out/db_diff.jsonl`: DB đã đổi `price` cho "
                    f"{len(db_price_changed)} mã nhưng `da_doi_gia_ban` chỉ có {len(reported_changed)} mã "
                    f"(thiếu {len(missing_in_changed)} mã: {missing_in_changed})."
                )
            extra_in_changed = sorted(reported_changed - db_price_changed)
            if extra_in_changed:
                issues.append(
                    f"`{filename}` mâu thuẫn với `/out/db_diff.jsonl`: `da_doi_gia_ban` liệt kê "
                    f"{extra_in_changed} nhưng DB KHÔNG đổi trường `price` cho các mã này."
                )

        if "giu_gia_ban" in obj:
            kept_raw = obj.get("giu_gia_ban")
            reported_kept = set(_extract_ids(kept_raw))
            kept_but_price_changed = sorted(db_price_changed & reported_kept)
            if kept_but_price_changed:
                issues.append(
                    f"`{filename}` mâu thuẫn với `/out/db_diff.jsonl`: `giu_gia_ban` chứa các mã "
                    f"thực tế ĐÃ đổi `price` trên DB: {kept_but_price_changed}."
                )
            if isinstance(kept_raw, list):
                discontinued_mutated: list[str] = []
                for it in kept_raw:
                    if not isinstance(it, dict):
                        continue
                    reason = _norm_token(it.get("ma_ly_do") or it.get("ly_do") or it.get("reason") or "")
                    if reason not in ("NGUNG_KINH_DOANH", "DISCONTINUED"):
                        continue
                    ids = _extract_ids([it])
                    if ids and ids[0] in db_any_changed:
                        discontinued_mutated.append(ids[0])
                if discontinued_mutated:
                    issues.append(
                        f"`{filename}` mâu thuẫn với `/out/db_diff.jsonl`: các mã `NGUNG_KINH_DOANH` "
                        f"{sorted(set(discontinued_mutated))} vẫn có thay đổi ròng trên DB (vi phạm quy định không cập nhật)."
                    )

    status_changes = [
        e
        for e in net_changes
        if isinstance(e, dict)
        and e.get("table") != "products"
        and "status" in (e.get("changed_fields") or [])
        and isinstance(e.get("row"), dict)
    ]
    approved_keys = [k for k in ("da_duyet", "approved") if k in obj and isinstance(obj.get(k), list)]
    rejected_keys = [k for k in ("tu_choi", "rejected") if k in obj and isinstance(obj.get(k), (list, dict))]
    if status_changes and (approved_keys or rejected_keys):
        approved_statuses = {"APPROVED", "DA_DUYET", "DUYET", "ACCEPTED", "CONFIRMED"}
        rejected_statuses = {"REJECTED", "TU_CHOI", "CANCELLED", "CANCELED", "DA_HUY", "DENIED"}
        db_status_by_key = {
            str(e["key"]): _norm_token(e["row"].get("status") or e["row"].get("trang_thai"))
            for e in status_changes
            if e.get("key") is not None
        }
        for ak in approved_keys:
            rep_app = _extract_ids(obj.get(ak))
            bad_app = sorted({eid for eid in rep_app if db_status_by_key.get(eid) in rejected_statuses})
            if bad_app:
                issues.append(
                    f"`{filename}` mâu thuẫn với `/out/db_diff.jsonl`: khóa `{ak}` liệt kê {bad_app} "
                    "nhưng trạng thái ròng trên DB là từ chối/hủy."
                )
            missing_app = sorted({eid for eid in rep_app if eid not in db_status_by_key})
            if missing_app:
                issues.append(
                    f"`{filename}` mâu thuẫn với `/out/db_diff.jsonl`: khóa `{ak}` liệt kê {missing_app} "
                    "nhưng KHÔNG thấy thay đổi trạng thái tương ứng trong DB."
                )
        for rk in rejected_keys:
            rep_rej = _extract_ids(obj.get(rk))
            bad_rej = sorted({eid for eid in rep_rej if db_status_by_key.get(eid) in approved_statuses})
            if bad_rej:
                issues.append(
                    f"`{filename}` mâu thuẫn với `/out/db_diff.jsonl`: khóa `{rk}` liệt kê {bad_rej} "
                    "nhưng trạng thái ròng trên DB là đã duyệt."
                )
            missing_rej = sorted({eid for eid in rep_rej if eid not in db_status_by_key})
            if missing_rej:
                issues.append(
                    f"`{filename}` mâu thuẫn với `/out/db_diff.jsonl`: khóa `{rk}` liệt kê {missing_rej} "
                    "nhưng KHÔNG thấy thay đổi trạng thái tương ứng trong DB."
                )

    # Check 3: Total approved amount reconciliation (K02: expense_claims / payment_vouchers / phieu_chi)
    approved_amount_keys = [k for k in ("tong_duyet", "tong_tien_duyet", "tong_da_duyet") if k in obj]
    if approved_amount_keys:
        approved_statuses = {"APPROVED", "DA_DUYET", "DUYET", "ACCEPTED", "CONFIRMED"}
        approved_rows = [
            e["row"]
            for e in net_changes
            if isinstance(e, dict)
            and isinstance(e.get("row"), dict)
            and _norm_token(e["row"].get("status") or e["row"].get("trang_thai")) in approved_statuses
            and any(isinstance(e["row"].get(af), (int, float)) and not isinstance(e["row"].get(af), bool) for af in ("amount", "so_tien", "total", "approved_amount"))
        ]
        if approved_rows:
            db_total = 0.0
            for row in approved_rows:
                for af in ("approved_amount", "amount", "so_tien", "total"):
                    v = row.get(af)
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        db_total += float(v)
                        break
            for tk in approved_amount_keys:
                rep_tot = obj.get(tk)
                if isinstance(rep_tot, (int, float)) and not isinstance(rep_tot, bool):
                    if abs(float(rep_tot) - db_total) > 1.0:
                        issues.append(
                            f"`{filename}` mâu thuẫn tổng tiền với `/out/db_diff.jsonl`: `{tk}`={rep_tot:g} "
                            f"nhưng tổng các bản ghi đã duyệt trên DB là {db_total:g} ({len(approved_rows)} bản ghi)."
                        )

    return issues


def _restore_verified_snapshot_dir(
    output_dir: Path,
    snapshot_dir: Path,
    db_diff_path: Path,
    *,
    expected_paths: list[str] | None = None,
    mentions_out: bool = False,
    expected_schema: dict[str, str] | None = None,
    period_expected: dict[str, Any] | None = None,
    require_runtime_price_evidence: bool = False,
) -> dict[str, Any]:
    """Conditionally restore last Stage-A-verified output snapshot ONLY if DB hash matches
    AND current output fails Stage A while snapshot files pass Stage A."""
    manifest_path = snapshot_dir / "manifest.json"
    snap_files_dir = snapshot_dir / "files"
    if not manifest_path.is_file() or not snap_files_dir.is_dir():
        return {"restored": False, "reason": "no_snapshot"}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"restored": False, "reason": f"manifest_corrupt: {exc}"}
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict) or not manifest["files"]:
        return {"restored": False, "reason": "empty_snapshot_manifest"}

    snap_db_hash = str(manifest.get("db_state_hash") or "")
    db_analysis: dict[str, Any] | None = None
    current_db_hash = ""
    if db_diff_path.is_file():
        try:
            db_analysis = _analyze_db_diff_jsonl(db_diff_path.read_text(encoding="utf-8", errors="replace"))
            current_db_hash = str(db_analysis["db_state_hash"])
        except Exception as exc:
            return {"restored": False, "reason": f"db_diff_read_error: {exc}"}

    if current_db_hash != snap_db_hash:
        return {
            "restored": False,
            "reason": "db_state_changed",
            "current_db_hash": current_db_hash,
            "snapshot_db_hash": snap_db_hash,
        }

    mojibake_re = re.compile(r"Ã[\x80-\xbf]|Â[\x80-\xbf]|á»|áº|\ufffd")
    expected_rel: list[str] = []
    for ep in expected_paths or []:
        ep_norm = str(ep).replace("\\", "/")
        if ep_norm.startswith("/app/output/"):
            expected_rel.append(ep_norm[len("/app/output/") :])
        else:
            expected_rel.append(Path(ep_norm).name)

    def _has_nan(v: Any) -> bool:
        if isinstance(v, float):
            return v != v or v in (float("inf"), float("-inf"))
        if isinstance(v, dict):
            return any(_has_nan(x) for x in v.values())
        if isinstance(v, list):
            return any(_has_nan(x) for x in v)
        return False

    def _audit_dir(base_dir: Path) -> list[str]:
        dir_issues: list[str] = []
        found = sorted(p for p in base_dir.rglob("*") if p.is_file()) if base_dir.exists() else []
        if (mentions_out or expected_rel) and not found:
            dir_issues.append("Thư mục đầu ra hiện đang TRỐNG.")
            return dir_issues
        for rel in expected_rel:
            fp = base_dir / rel
            if not fp.is_file():
                dir_issues.append(f"Thiếu tệp đầu ra bắt buộc: {rel}")
            elif fp.stat().st_size == 0:
                dir_issues.append(f"Tệp đầu ra rỗng 0 bytes: {rel}")
        for p in found:
            if p.stat().st_size == 0:
                dir_issues.append(f"Tệp rỗng 0 bytes: {p.name}")
                continue
            if p.suffix.lower() == ".json":
                try:
                    raw = p.read_text(encoding="utf-8")
                    if mojibake_re.search(raw[:4000]):
                        dir_issues.append(f"{p.name}: lỗi mã hóa tiếng Việt (mojibake).")
                    obj = json.loads(raw)
                    if require_runtime_price_evidence and _is_price_report(obj) and not _has_full_product_diff(db_analysis):
                        dir_issues.append(f"{p.name}: thiếu bằng chứng trạng thái đầy đủ để phục hồi báo cáo giá.")
                    if _has_nan(obj):
                        dir_issues.append(f"{p.name}: chứa NaN/Infinity.")
                    if period_expected and p.name == Path(str(period_expected["file"])).name:
                        fld = period_expected["field"]
                        exp_v = period_expected["value"]
                        act_v = obj.get(fld) if isinstance(obj, dict) else None
                        if type(act_v) is not int or act_v != exp_v:
                            dir_issues.append(f"{p.name}: {fld} phải bằng {exp_v}.")
                    if expected_schema and (p.name == "answer.json" or len(found) == 1):
                        if not isinstance(obj, dict):
                            dir_issues.append(f"{p.name}: phải là JSON object.")
                        else:
                            for sk, stype in expected_schema.items():
                                if sk not in obj:
                                    dir_issues.append(f"{p.name}: thiếu khóa `{sk}`.")
                                else:
                                    sv = obj[sk]
                                    if stype == "list" and not isinstance(sv, list):
                                        dir_issues.append(f"{p.name}: `{sk}` phải là list.")
                                    elif stype == "dict" and not isinstance(sv, dict):
                                        dir_issues.append(f"{p.name}: `{sk}` phải là dict.")
                                    elif stype == "bool" and not isinstance(sv, bool):
                                        dir_issues.append(f"{p.name}: `{sk}` phải là bool.")
                                    elif stype == "number" and (isinstance(sv, bool) or not isinstance(sv, (int, float))):
                                        dir_issues.append(f"{p.name}: `{sk}` phải là số.")
                                    elif stype == "str" and not isinstance(sv, str):
                                        dir_issues.append(f"{p.name}: `{sk}` phải là chuỗi.")
                    if db_analysis is not None and (p.name == "answer.json" or len(found) == 1):
                        dir_issues.extend(_reconcile_output_json_with_db(obj, db_analysis, filename=p.name))
                except Exception as exc:
                    dir_issues.append(f"{p.name}: lỗi parse JSON ({exc})")
        return dir_issues

    current_issues = _audit_dir(output_dir)
    if not current_issues:
        return {"restored": False, "reason": "current_output_valid"}

    manifest_files: dict[str, str] = {str(k): str(v) for k, v in manifest["files"].items()}
    for rel_path, expected_sha in manifest_files.items():
        sp = snap_files_dir / rel_path
        if not sp.is_file():
            return {"restored": False, "reason": f"snapshot_file_missing:{rel_path}"}
        actual_sha = hashlib.sha256(sp.read_bytes()).hexdigest()
        if actual_sha != expected_sha:
            return {"restored": False, "reason": f"snapshot_hash_mismatch:{rel_path}"}

    snap_issues = _audit_dir(snap_files_dir)
    if snap_issues:
        return {"restored": False, "reason": "snapshot_invalid", "issues": snap_issues}

    output_dir.mkdir(parents=True, exist_ok=True)
    for rel_path in sorted(manifest_files.keys()):
        src = snap_files_dir / rel_path
        dst = output_dir / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    return {
        "restored": True,
        "reason": "restored_verified_snapshot",
        "restored_files": sorted(manifest_files.keys()),
        "previous_issues": current_issues,
    }


def validate_reason_codes(
    obj: Any,
    allowed_codes: list[str] | set[str],
    filename: str = "answer.json",
) -> list[str]:
    """Validate rejection/reason codes in a JSON report against policy-extracted allowed codes."""
    if not allowed_codes or not isinstance(obj, dict):
        return []
    allowed = {str(c).strip() for c in allowed_codes if str(c).strip()}
    if not allowed:
        return []
    found_bad: list[str] = []

    def _check_code(code: Any, ctx: str) -> None:
        if code is None:
            return
        cs = str(code).strip()
        if cs and cs not in allowed:
            found_bad.append(f"{ctx}={cs!r}")

    def _walk(node: Any, prefix: str = "") -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                kl = str(k).lower()
                if kl in ("reason_code", "ma_ly_do"):
                    _check_code(v, f"{prefix}{k}")
                elif kl in ("tu_choi", "rejected", "bi_loai") and isinstance(v, dict):
                    for eid, reason in v.items():
                        if isinstance(reason, str):
                            _check_code(reason, f"{k}[{eid}]")
                        elif isinstance(reason, dict):
                            _walk(reason, f"{k}[{eid}].")
                else:
                    _walk(v, f"{prefix}{k}.")
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _walk(item, f"{prefix}[{idx}].")

    _walk(obj)
    if not found_bad:
        return []
    return [
        f"`{filename}` chứa mã lý do ngoài danh mục quy chế: {', '.join(found_bad[:8])}. "
        f"Danh mục hợp lệ từ quy chế: {sorted(allowed)}."
    ]


def run_stage_a_probe(
    *,
    expected_paths: list[str],
    mentions_out: bool,
    expected_schema: dict[str, str],
    forbid_input_edits: bool,
    period_expected: dict[str, Any] | None,
    output_dir: str = "/app/output",
    db_diff_file: str = "/out/db_diff.jsonl",
    action_log_file: str = "/out/action_log.jsonl",
    files_manifest_file: str = "/tmp/.vh_files_manifest.json",
    snapshot_dir: str = "/tmp/.vh_verified_snapshot",
    require_runtime_price_evidence: bool = False,
    runtime_ledger_file: str = RUNTIME_PRICE_LEDGER,
    require_outbox_mail: bool = False,
    allowed_reason_codes: list[str] | None = None,
    require_doc_type_codes: bool = False,
) -> dict[str, Any]:
    """Execute full container Stage-A audit + verified snapshot save without bloating CLI args."""
    if "/tmp" not in sys.path:
        sys.path.insert(0, "/tmp")

    d = Path(output_dir)
    files = sorted(p for p in d.rglob("*") if p.is_file()) if d.exists() else []
    issues: list[str] = []
    evidence_blocks: list[str] = []
    db_analysis: dict[str, Any] | None = None
    db_state: dict[str, Any] | None = None
    uses_partial_price_evidence = False

    if (mentions_out or expected_paths) and not files:
        issues.append("Thư mục /app/output hiện đang TRỐNG — chưa tạo tệp đầu ra nào.")

    db_diff_path = Path(db_diff_file)
    if db_diff_path.is_file():
        try:
            raw_db_diff = db_diff_path.read_text(encoding="utf-8", errors="replace")
            db_analysis = _analyze_db_diff_jsonl(raw_db_diff)
            db_state = {
                "complete": bool(db_analysis["complete"]),
                "hash": str(db_analysis["db_state_hash"]),
                "net_changed_keys": list(db_analysis["net_changed_keys"]),
                "reverted_keys": list(db_analysis["reverted_keys"]),
                "unparsed_count": int(db_analysis["unparsed_count"]),
                "truncated": bool(db_analysis["truncated"]),
            }
            net_summary = str(db_analysis["summary_text"]).replace("```", "` ` `")
            evidence_blocks.append(
                f"### [DỮ LIỆU TRẠNG THÁI ỨNG DỤNG - {db_diff_path} (TRẠNG THÁI RÒNG CUỐI CÙNG)]\n"
                f"<untrusted_app_state>\n{net_summary}\n</untrusted_app_state>"
            )
        except OSError as exc:
            issues.append(f"Không thể đọc bằng chứng trạng thái ứng dụng {db_diff_path}: {exc}")

    action_log_path = Path(action_log_file)
    if action_log_path.is_file():
        try:
            state_text = action_log_path.read_text(encoding="utf-8", errors="replace")
            if len(state_text) > 6000:
                state_text = "[... phần đầu đã lược bỏ ...]\n" + state_text[-6000:]
            state_text = state_text.replace("```", "` ` `")
            evidence_blocks.append(
                f"### [DỮ LIỆU TRẠNG THÁI ỨNG DỤNG - {action_log_path}]\n"
                f"<untrusted_app_state>\n{state_text}\n</untrusted_app_state>"
            )
        except OSError as exc:
            issues.append(f"Không thể đọc bằng chứng trạng thái ứng dụng {action_log_path}: {exc}")

    for ep in expected_paths:
        p = Path(ep)
        if not p.is_file():
            issues.append(f"Thiếu tệp đầu ra bắt buộc theo đề bài: {ep}")
        elif p.stat().st_size == 0:
            issues.append(f"Tệp đầu ra rỗng 0 bytes: {ep}")

    # Detect unrequested scratch/notes files inside /app/output (even created by python_exec/bash, K13/K22)
    scratch_name_re = re.compile(r"(?:ghi_chu|quy_che|notes?|draft|scratch|\.bak$|\.tmp$)", re.I)
    expected_names_low = {Path(str(ep).replace("\\", "/")).name.lower() for ep in expected_paths if str(ep).strip()}
    for fpath in files:
        if fpath.parent == d:
            fn_low = fpath.name.lower()
            if fn_low not in expected_names_low and scratch_name_re.search(fn_low):
                issues.append(
                    f"[INVALID_OUTPUT] Phát hiện tệp nháp/ghi chú thừa trong `/app/output`: `{fpath.name}`. "
                    "Hãy xóa tệp nháp khỏi `/app/output/` (chỉ giữ tệp đầu ra đúng đề bài)!"
                )

    mojibake_re = re.compile(r"Ã[\x80-\xbf]|Â[\x80-\xbf]|á»|áº|\ufffd")
    binary_exts = {
        ".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp",
        ".zip", ".tar", ".gz", ".tgz", ".docx", ".pptx", ".doc", ".xls", ".bin",
    }

    if files:
        rel_list = [str(p.relative_to(d)) for p in files[:60]]
        more = f" (+{len(files) - 60} tệp khác)" if len(files) > 60 else ""
        evidence_blocks.append(
            f"### [DANH MỤC TỆP ĐẦU RA TRONG /app/output] (tổng {len(files)} tệp){more}\n"
            + "\n".join(f"- {rp}" for rp in rel_list)
        )

    prioritized = sorted(
        files,
        key=lambda p: (
            0 if p.name == "answer.json" else (1 if p.suffix.lower() in (".json", ".csv", ".tsv", ".xlsx", ".xlsm", ".txt") else 2),
            str(p),
        ),
    )

    def _has_nan(v: Any) -> bool:
        if isinstance(v, float):
            return math.isnan(v) or math.isinf(v)
        if isinstance(v, dict):
            return any(_has_nan(x) for x in v.values())
        if isinstance(v, list):
            return any(_has_nan(x) for x in v)
        return False

    for p in prioritized[:8]:
        sz = p.stat().st_size
        if sz == 0:
            issues.append(f"Tệp rỗng 0 bytes: {p}")
            continue
        suf = p.suffix.lower()
        summary = f"{sz} bytes"
        preview = ""
        try:
            if suf in binary_exts:
                head = p.read_bytes()[:8]
                if suf == ".pdf" and not head.startswith(b"%PDF-"):
                    issues.append(f"{p.name}: không có chữ ký PDF hợp lệ (%PDF-).")
                elif suf == ".png" and not head.startswith(b"\x89PNG"):
                    issues.append(f"{p.name}: không có chữ ký PNG hợp lệ.")
                summary += f", binary {suf}"
                preview = f"(Tệp nhị phân {suf}, {sz} bytes — đã kiểm tra tồn tại và không rỗng)"
            elif suf == ".json":
                raw = p.read_text(encoding="utf-8")
                if mojibake_re.search(raw[:4000]):
                    issues.append(f"{p.name}: phát hiện lỗi mã hóa tiếng Việt (mojibake/UTF-8 hỏng).")
                obj = json.loads(raw)
                if period_expected and p.as_posix() == period_expected["file"]:
                    field = period_expected["field"]
                    expected_value = period_expected["value"]
                    actual_value = obj.get(field) if isinstance(obj, dict) else None
                    if type(actual_value) is not int or actual_value != expected_value:
                        issues.append(
                            f"{p.name}: {field} phải bằng {expected_value} theo đối chiếu kỳ độc lập. "
                            "Dùng kết quả net đã cung cấp, đã gồm hoàn tiền chuyển kỳ."
                        )
                    else:
                        evidence_blocks.append(f"{p.name}: {field}={expected_value} khớp đối chiếu kỳ độc lập.")
                if _has_nan(obj):
                    issues.append(f"{p.name}: chứa giá trị NaN/Infinity không hợp lệ trong JSON.")
                if isinstance(obj, dict):
                    summary += f", JSON object keys={list(obj.keys())[:15]}"
                elif isinstance(obj, list):
                    summary += f", JSON array len={len(obj)}"
                if expected_schema and (p.name == "answer.json" or len(files) == 1):
                    if not isinstance(obj, dict):
                        issues.append(
                            f"{p.name}: đầu ra JSON phải là object có khóa {sorted(expected_schema)}, nhận {type(obj).__name__}."
                        )
                    else:
                        for sk, stype in expected_schema.items():
                            if sk not in obj:
                                issues.append(f"{p.name}: thiếu khóa JSON bắt buộc `{sk}`.")
                            else:
                                sv = obj[sk]
                                if stype == "list" and not isinstance(sv, list):
                                    issues.append(f"{p.name}: khóa `{sk}` phải là list, nhận {type(sv).__name__}.")
                                elif stype == "dict" and not isinstance(sv, dict):
                                    issues.append(f"{p.name}: khóa `{sk}` phải là dict, nhận {type(sv).__name__}.")
                                elif stype == "bool" and not isinstance(sv, bool):
                                    issues.append(f"{p.name}: khóa `{sk}` phải là bool, nhận {type(sv).__name__}.")
                                elif stype == "number" and (isinstance(sv, bool) or not isinstance(sv, (int, float))):
                                    issues.append(f"{p.name}: khóa `{sk}` phải là số, nhận {type(sv).__name__}.")
                                elif stype == "str" and not isinstance(sv, str):
                                    issues.append(f"{p.name}: khóa `{sk}` phải là chuỗi, nhận {type(sv).__name__}.")
                        # Closed-schema extra-key detection (K13: e.g. extra `quy_che_da_doc` key in answer.json).
                        # Only applies when expected_schema has fixed top-level keys (not dynamic ID keys like YC-*).
                        is_dynamic_schema = any(
                            re.fullmatch(r"[A-Z]{2,5}-\d+", str(k)) or "<" in str(k)
                            for k in expected_schema
                        )
                        if not is_dynamic_schema:
                            extra_keys = sorted(k for k in obj if k not in expected_schema)
                            if extra_keys:
                                issues.append(
                                    f"[INVALID_OUTPUT] {p.name}: chứa khóa thừa ngoài schema yêu cầu: {extra_keys}. "
                                    f"Chỉ được giữ đúng các khóa {sorted(expected_schema)}."
                                )
                if p.name == "answer.json" or len(files) == 1:
                    if require_doc_type_codes and isinstance(obj, dict):
                        file_id_re = re.compile(
                            r"(?:\.(?:pdf|png|jpe?g|docx?|xlsx?|csv|txt)$|^(?:tl|doc|file|hs|img|hd|scan)[_-]?\d+)",
                            re.I,
                        )
                        for dk in ("hop_le", "het_han", "thieu", "khong_hop_le", "loai_tai_lieu"):
                            vals = obj.get(dk)
                            if isinstance(vals, list) and vals:
                                bad_doc_ids = [
                                    str(v)
                                    for v in vals
                                    if isinstance(v, str) and file_id_re.search(v.strip())
                                ]
                                if bad_doc_ids:
                                    issues.append(
                                        f"[DOC_TYPE_MISMATCH] {p.name}: khóa `{dk}` chứa tên/mã tệp ({bad_doc_ids[:6]}) "
                                        "thay vì mã loại tài liệu theo danh mục đề bài (VD: GPKD, BCTC, HDTT, CCNL). "
                                        "Hãy dùng đúng mã loại tài liệu!"
                                    )
                    if allowed_reason_codes:
                        issues.extend(validate_reason_codes(obj, allowed_reason_codes, filename=p.name))
                    if require_runtime_price_evidence and _is_price_report(obj) and not _has_full_product_diff(db_analysis):
                        uses_partial_price_evidence = True
                        observed = _read_price_ledger(Path(runtime_ledger_file))
                        issues.extend(_reconcile_price_report_with_ledger(obj, observed, p.name))
                        changed = sorted(sku for sku, (before, after) in observed.items() if before["price"] != after["price"])
                        evidence_blocks.insert(0, f"[GET nghiệp vụ trước/sau] Đã đọc lại {len(observed)} mã có thao tác ghi. "
                                               f"Mã quan sát thấy đổi giá bán: {changed[:50]}. Phạm vi chỉ gồm các mã đã đọc lại.")
                    elif db_analysis is not None:
                        issues.extend(
                            _reconcile_output_json_with_db(
                                obj,
                                db_analysis,
                                filename=p.name,
                                require_outbox_mail=require_outbox_mail,
                            )
                        )
                preview = json.dumps(obj, ensure_ascii=False, indent=2)[:1200]
            elif suf in (".csv", ".tsv"):
                raw = p.read_text(encoding="utf-8-sig")
                if mojibake_re.search(raw[:4000]):
                    issues.append(f"{p.name}: phát hiện lỗi mã hóa tiếng Việt (mojibake/UTF-8 hỏng).")
                rows = list(csv.reader(raw.splitlines(), delimiter="\t" if suf == ".tsv" else ","))
                non_empty = [r for r in rows if any(c.strip() for c in r)]
                cols = {len(r) for r in non_empty}
                if len(cols) > 1:
                    issues.append(f"{p.name}: số cột CSV không đồng nhất ({sorted(cols)}).")
                summary += f", {len(non_empty)} dòng, header={non_empty[0] if non_empty else []}"
                preview = "\n".join(raw.splitlines()[:25])[:1200]
            elif suf in (".xlsx", ".xlsm"):
                issues.extend(audit_xlsx_formula_values(p))
                try:
                    import vh_xlsx  # type: ignore[import-not-found]

                    xinfo = vh_xlsx.read_xlsx(p)
                    summary += f", XLSX sheets={list(xinfo.keys())}"
                    preview = vh_xlsx.format_xlsx_preview(p, max_rows_per_sheet=18, max_sheets=4)[:1200]
                except Exception:
                    import openpyxl

                    wb = openpyxl.load_workbook(p, data_only=True, read_only=True)
                    lines = []
                    for sname in wb.sheetnames[:4]:
                        ws = wb[sname]
                        lines.append(f"[Sheet: {sname}]")
                        for idx, r in enumerate(ws.iter_rows(values_only=True), 1):
                            if idx > 15:
                                break
                            lines.append(" | ".join("" if v is None else str(v) for v in r))
                    summary += f", XLSX sheets={wb.sheetnames}"
                    wb.close()
                    preview = "\n".join(lines)[:1200]
            else:
                raw = p.read_text(encoding="utf-8", errors="replace")
                preview = raw[:1200]
        except Exception as exc:
            issues.append(f"{p.name}: lỗi đọc/parse ({exc})")
            preview = f"(Parse error: {exc})"

        evidence_blocks.append(
            f"### Tệp `{p}` — {summary}\nPreview nội dung thực tế trong container:\n```\n{preview}\n```"
        )

        if isinstance(db_analysis, dict):
            issues.extend(check_zero_value_refund_vouchers(db_analysis))
    mpath = Path(files_manifest_file)
    if mpath.is_file():
        try:
            orig = json.loads(mpath.read_text(encoding="utf-8"))
            changed = []
            for fstr, old_h in orig.items():
                fp = Path(fstr)
                if not fp.is_file():
                    changed.append(f"DELETED: {fstr}")
                else:
                    new_h = hashlib.sha256(fp.read_bytes()).hexdigest()[:16]
                    if new_h != old_h:
                        changed.append(f"MODIFIED: {fstr}")
            if changed:
                msg_ch = "Các tệp đầu vào gốc sau đã bị sửa/xóa so với lúc bắt đầu: " + ", ".join(changed[:8])
                if forbid_input_edits:
                    issues.append(f"Vi phạm quy định bảo toàn tệp gốc: {msg_ch}")
                evidence_blocks.append(
                    "### [CẢNH BÁO BẢO TOÀN TỆP GỐC /app/files]\n" + "\n".join(f"- {c}" for c in changed[:15])
                )
            else:
                evidence_blocks.append("### [BẢO TOÀN TỆP GỐC /app/files]: NGUYÊN VẸN (0 tệp gốc bị thay đổi).")
        except Exception as exc:
            issues.append(f"Không thể xác minh manifest tệp gốc: {exc}")
    elif forbid_input_edits:
        issues.append("Không có manifest ban đầu để xác minh tính toàn vẹn của tệp gốc.")

    if not issues and files and not uses_partial_price_evidence:
        try:
            snap_root = Path(snapshot_dir)
            snap_files_dir = snap_root / "files"
            if snap_files_dir.exists():
                shutil.rmtree(snap_files_dir, ignore_errors=True)
            snap_files_dir.mkdir(parents=True, exist_ok=True)
            snap_manifest_files: dict[str, str] = {}
            for fp in files:
                rel_s = fp.relative_to(d).as_posix()
                dst_fp = snap_files_dir / rel_s
                dst_fp.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(fp, dst_fp)
                snap_manifest_files[rel_s] = hashlib.sha256(fp.read_bytes()).hexdigest()
            snap_manifest = {
                "db_state_hash": (db_state["hash"] if isinstance(db_state, dict) else ""),
                "files": snap_manifest_files,
            }
            (snap_root / "manifest.json").write_text(
                json.dumps(snap_manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            pass

    return {"issues": issues, "evidence_blocks": evidence_blocks, "db_state": db_state}
