"""Derive priced B2B order lines from the current catalogue and delivery ledger."""
from __future__ import annotations

import csv
import io
import re
from collections import Counter, defaultdict
from datetime import date

from vnpt_harness.tools.offline_worker import fold

PRICE_COLUMNS = {"le": "gia niem yet", "dai ly": "gia dai ly", "du an": "gia du an"}
REVISION_FIELDS = {"sku", "kho", "lan", "hieu_luc", "duyet", "so_luong_chot"}


def integer(value, *, minimum=0):
    if isinstance(value, str):
        value = re.sub(r"\s*(đồng|đ|₫|vnd)$", "", value.strip(), flags=re.I)
    if type(value) is int:
        result = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+|[0-9]{1,3}(?:[., ][0-9]{3})+", value):
        result = int(re.sub(r"[., ]", "", value))
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+\.[0-9]*0", value) and set(value.split(".")[1]) == {"0"}:
        result = int(value.split(".")[0])
    else:
        raise ValueError("expected whole quantity or price")
    if not minimum <= result <= 10**12:
        raise ValueError("quantity or price out of bounds")
    return result


def _date(value):
    return date.fromisoformat(str(value).strip().replace("T", " ").split(" ", 1)[0])


def _records(sheet, keys):
    rows = csv.reader(io.StringIO(sheet), delimiter="\t")
    for row in rows:
        names = [fold(col) for col in row]
        if keys <= set(names):
            break
    else:
        raise ValueError("workbook header not found")
    if len(names) != len(set(names)):
        raise ValueError("duplicate workbook header")
    return [dict(zip(names, row, strict=True)) for row in rows if any(row)]


def catalogue(units):
    sheets = {fold(name): text for name, text, clipped in units if not clipped}
    prices = _records(sheets["bang gia hien hanh"], {"ma hang", "ten hang", "trang thai", *PRICE_COLUMNS.values()})
    buyers = _records(sheets["khach hang"], {"ma kh", "ten khach hang", "email", "nhom gia"})
    products = {}
    customers = {}
    for row in prices:
        sku = row["ma hang"]
        status = fold(row["trang thai"])
        if not sku or sku in products or status not in {"dang ban", "tam ngung", "tam ngung ban", "ngung ban"}:
            raise ValueError("unexpected SKU or catalogue status")
        products[sku] = {"name": row["ten hang"], "available": status == "dang ban",
                         "prices": {group: integer(row[field], minimum=1) for group, field in PRICE_COLUMNS.items()}}
    for row in buyers:
        customer = row["ma kh"]
        group = fold(row["nhom gia"])
        if not customer or customer in customers or group not in PRICE_COLUMNS:
            raise ValueError("unexpected customer or price group")
        customers[customer] = {"name": row["ten khach hang"], "email": row["email"].strip().casefold(),
                               "group": group}
    if not products or not customers:
        raise ValueError("empty catalogue")
    return {
        "products": products,
        "customers": customers,
        "deliveries": _records(sheets["so giao hang"], {"don goc", "ma hang", "kho", "trang thai", "ngay", "so luong"})
        if "so giao hang" in sheets else [],
        "has_delivery_ledger": "so giao hang" in sheets,
    }


def revision_rows(text):
    rows = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if set(rows.fieldnames or []) != REVISION_FIELDS:
        raise ValueError("unsupported revision columns")
    return list(rows)


def remaining(lines, revisions, deliveries, *, reference, base_warehouse, cutoff):
    """Replay each SKU/warehouse revision independently, then subtract received deliveries."""
    if not reference or not base_warehouse:
        raise ValueError("order reference and original warehouse are required")
    day = _date(cutoff)
    latest = defaultdict(list)
    history = set()
    base = {(sku, base_warehouse): qty for sku, qty in lines.items()}
    for row in sorted(revisions, key=lambda r: integer(r["lan"], minimum=1)):
        status = row["duyet"]
        if status == "DU_THAO" or _date(row["hieu_luc"]) > day:
            continue
        pair = (row["sku"], row["kho"])
        key = (*pair, integer(row["lan"], minimum=1))
        if not all(pair) or key in history:
            raise ValueError("ambiguous revision for SKU and warehouse")
        history.add(key)
        if status == "DA_CHOT":
            latest[pair].append(integer(row["so_luong_chot"]))
        elif status == "HUY_DIEU_CHINH":
            if latest[pair]:
                latest[pair].pop()
        else:
            raise ValueError("unknown revision status")
    received = Counter()
    for row in deliveries:
        if row["don goc"] == reference and row["trang thai"] == "DA_NHAN" and _date(row["ngay"]) <= day:
            received[row["ma hang"], row["kho"]] += integer(row["so luong"])
    by_sku = Counter()
    for sku, wh in base.keys() | latest.keys():
        last = latest.get((sku, wh), [])
        adjusted = last[-1] if last else base.get((sku, wh), 0)
        by_sku[sku] += max(0, adjusted - received[sku, wh])
    return {sku: qty for sku, qty in sorted(by_sku.items()) if qty}


def price_order(lines, quantities, products, group, availability, *, quote_only=False):
    quoted = {}
    for item in lines:
        sku = item["sku"]
        if sku in quoted or sku not in products:
            raise ValueError("duplicate or unknown SKU")
        value = item.get("quoted_price")
        quoted[sku] = integer(value, minimum=1) if value is not None else None
    items, different, rejected = [], [], []
    for sku, amount in sorted(quantities.items()):
        product = products[sku]
        price = product["prices"][group]
        if not quote_only and quoted.get(sku) not in (None, price):
            different.append(sku)
        if availability.get(sku, product["available"]):
            items.append({"sku": sku, "qty": amount, "price": price})
        elif not quote_only:
            rejected.append(sku)
    return items, different, rejected
