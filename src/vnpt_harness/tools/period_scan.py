"""Build a read-only period audit from complete, visibly linked web tables."""
from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit


def profile(task, documents, outputs, fold):
    """Enable only for an unambiguous JSON field and a supported explicit accounting policy."""
    if len(outputs) != 1 or not outputs[0].startswith("/app/output/") or not outputs[0].endswith(".json"):
        return None
    targets = re.findall(
        r"\(\s*[\x60']?([a-z]\w{0,31})[\x60']?\s*\)\s*doanh so thuan\s+thang\s+"
        r"(0?[1-9]|1[0-2])[/.-](\d{4})\b", fold(task),
    )
    urls = re.findall(r"http://(?:shop|erp|mail)\.local:8080(?:/[a-zA-Z0-9_/-]*)?", task)
    if len(targets) != 1 or len(set(urls)) != 1:
        return None
    close_days = set()
    for doc in documents:
        words = " ".join(fold(doc).split())
        if not all(term in words for term in ("ngay giao", "da giao", "tien hang",
                                               "khong gom phi van chuyen", "lap sau ngay khoa so",
                                               "thang chua ngay lap phieu")):
            continue
        close_days.update(re.findall(r"khoa so (?:het )?ngay\s*(\d{1,2})\s+cua thang ke tiep", words))
    if len(close_days) != 1 or not 1 <= (close_day := int(close_days.pop())) <= 31:
        return None
    key, mon, year = targets[0]
    return {"url": urls[0], "file": outputs[0], "field": key,
            "period": f"{year}-{int(mon):02d}", "close_day": close_day}


def _integer(display):
    if not re.fullmatch(r"[0-9][0-9., \u00a0]*[ \u00a0]*[đ₫]?", display):
        raise ValueError("ambiguous source amount")
    return int(re.sub(r"\D", "", display))


def audit(spec, read, fold, reconcile):
    # Paths come from visible anchor links and never from inferred IDs or private app endpoints.
    root = spec["url"]
    def same_origin(path):
        return urlsplit(path)[:2] == urlsplit(root)[:2]

    def link(page, href):
        url = urljoin(page, href)
        if not same_origin(url):
            raise ValueError("source link outside app")
        return url

    def page(url):
        p, resolved = read(url)
        if not same_origin(resolved):
            raise ValueError("source redirect outside app")
        if any(re.search(r"(?:[?&](?:page|offset|cursor)=)", href) and
               urlsplit(urljoin(resolved, href)).path == urlsplit(resolved).path
               for _, href in p.links):
            raise ValueError("pagination requires explicit coverage")
        return p, resolved

    def table(p, columns):
        tables = [t for t in p.tables if t and set(columns).issubset(fold(c) for c in t[0])]
        if len(tables) != 1:
            raise ValueError("source table schema missing or ambiguous")
        header, *entries = tables[0]
        keys = [fold(c) for c in header]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate source column")
        return [dict(zip(keys, row, strict=True)) for row in entries]

    home, home_url = page(root)
    def nav(label):
        candidates = {link(home_url, url) for text, url in home.links if fold(text) == label}
        if len(candidates) != 1:
            raise ValueError("visible navigation unavailable")
        return candidates.pop()

    order_page, order_url = page(nav("don hang"))
    refund_page, _ = page(nav("phieu hoan tien"))
    raw_orders = table(order_page, ("ma don", "ma khach", "trang thai", "ngay giao"))
    raw_refunds = table(refund_page, ("ma phieu", "don", "so tien", "tao luc"))
    if not raw_orders:
        raise ValueError("empty source orders")
    alternatives = {}
    for label, href in order_page.links:
        if label not in alternatives:
            alternatives[label] = set()
        alternatives[label].add(href)
    orders = [{"id": r["ma don"], "date": r["ngay giao"], "group": r["ma khach"],
               "eligible": fold(r["trang thai"]) == "da giao"} for r in raw_orders]
    scoped = [r for r in orders if r["eligible"] and r["date"].startswith(spec["period"]+"-")]
    if len(scoped) > 120:
        raise ValueError("period exceeds automatic audit budget")
    for order in scoped:
        hrefs = alternatives.get(order["id"], set())
        if len(hrefs) != 1:
            raise ValueError("order detail link missing or ambiguous")
        details, _ = page(link(order_url, next(iter(hrefs))))
        lines = table(details, ("sku", "don gia", "sl"))
        if not lines:
            raise ValueError("missing order lines")
        order["gross"] = sum(_integer(row["don gia"])*_integer(row["sl"]) for row in lines)
    refunds = [{"id": r["ma phieu"], "order_id": r["don"], "posted_at": r["tao luc"],
                "amount": _integer(r["so tien"])} for r in raw_refunds]
    ledger = reconcile(orders, refunds, spec["period"], spec["close_day"],
                       expected_adjustments=len(raw_refunds))
    return {**{k: ledger[k] for k in ("gross","adjustments","net","adjustments_checked","carry_in","carry_out")},
            "order_count": len(scoped)}
