"""Apply reviewed orders through visible Shop forms and verify their persisted state."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from vnpt_harness.tools.b2b_ledger import integer
from vnpt_harness.tools.mail_contract import check_reply
from vnpt_harness.tools.offline_worker import fold

ORDER_PATH = re.compile(r"/admin/orders/[A-Za-z0-9_-]+")


@dataclass
class Progress:
    order_url: str | None = None
    before_orders: set[str] | None = None
    attempted_lines: set[str] = field(default_factory=set)
    order_verified: bool = False
    reply_attempted: bool = False
    reply_verified: bool = False


@dataclass
class Page:
    url: str
    html: BeautifulSoup

    def table(self, fields):
        for table in self.html.find_all("table"):
            headings = [fold(cell.get_text(" ", strip=True)) for cell in table.select("tr th")]
            if set(fields) <= set(headings):
                return [
                    dict(zip(headings, [cell.get_text(" ", strip=True) for cell in row.find_all("td")], strict=True))
                    for row in table.find_all("tr") if len(row.find_all("td")) == len(headings)
                ]
        raise ValueError("required visible table missing")

    def form(self, fields):
        wanted = set(fields)
        matches = [
            f for f in self.html.find_all("form") if f.get("method", "get").casefold() == "post"
            and wanted <= {c.get("name") for c in f.select("input,select,textarea")}
        ]
        if len(matches) != 1:
            raise ValueError("required POST form missing or ambiguous")
        return matches[0]


class ShopOrders:
    def __init__(self, biz, entry):
        self.biz = biz
        self.entry = entry
        self.origin = urlsplit(entry)[:2]
        self.orders_url = None
        self.mail_url = None
        self.progress = {}

    def _url(self, page, target):
        url = urljoin(page, target)
        parts = urlsplit(url)
        if parts[:2] != self.origin or parts.username or parts.fragment:
            raise ValueError("form or link is outside the application")
        return url

    def has_attempted_writes(self) -> bool:
        return any(
            p.before_orders is not None
            or p.order_url is not None
            or bool(p.attempted_lines)
            or p.order_verified
            or p.reply_attempted
            or p.reply_verified
            for p in self.progress.values()
        )

    async def _page(self, url, deadline, fields=None):
        attempts = 2 if fields is None else 1
        last_err: ValueError | None = None
        for attempt in range(attempts):
            budget = deadline - time.monotonic()
            if budget < 1.5:
                raise TimeoutError("insufficient time for verified HTTP")
            args = {"url": self._url(self.entry, url), "raw_html": True}
            if fields is not None:
                args.update(method="POST", form_data=fields)
            response = await self.biz.execute(args, timeout_seconds=min(20, budget), _same_origin=True)
            header, _, html = response.content.partition("\n")
            match = re.match(r"^HTTP (\d{3}) \| (?:GET|POST) (\S+) \| Content-Type: ([^|]*)", header)
            if response.is_error or not match or not 200 <= int(match[1]) < 300 or "html" not in match[3].casefold():
                last_err = ValueError(f"application HTTP {match[1]}" if match else "application HTTP did not complete")
                if attempt + 1 < attempts and (deadline - time.monotonic()) >= 3.0:
                    continue
                raise last_err
            return Page(self._url(url, match[2]), BeautifulSoup(html, "html.parser"))
        raise last_err or ValueError("application HTTP did not complete")

    async def _submit(self, page, form, params, deadline):
        return await self._page(self._url(page.url, form.get("action", "")), deadline, params)

    async def _discover(self, deadline):
        if self.orders_url:
            return
        candidates = [self.entry]
        admin_url = self._url(self.entry, "/admin")
        if admin_url not in candidates:
            candidates.append(admin_url)
        for start_url in candidates:
            try:
                home = await self._page(start_url, deadline)
            except ValueError:
                continue
            for a in home.html.find_all("a", href=True):
                target = self._url(home.url, a["href"])
                path = urlsplit(target).path.rstrip("/")
                if path == "/admin/orders":
                    self.orders_url = target
                elif path == "/mail":
                    self.mail_url = target
            if self.orders_url and self.mail_url:
                return
        if not self.orders_url or not self.mail_url:
            self.orders_url = self.mail_url = None
            raise ValueError("missing order or mailbox link")

    def _order_links(self, page):
        return {
            urlsplit(url).path.rsplit("/", 1)[-1]: url
            for link in page.html.find_all("a", href=True)
            if ORDER_PATH.fullmatch(urlsplit(link["href"]).path)
            for url in [self._url(page.url, link["href"])]
        }

    @staticmethod
    def _lines(page):
        result = {}
        for row in page.table(("sku", "don gia", "sl")):
            sku = row["sku"]
            if sku in result:
                raise ValueError("duplicate saved SKU")
            result[sku] = (integer(row["sl"], minimum=1), integer(row["don gia"], minimum=1))
        return result

    async def _create_or_recover(self, plan, progress, deadline):
        page = await self._page(self.orders_url, deadline)
        links = self._order_links(page)
        if progress.before_orders is None:
            form = page.form(("customer_id", "note"))
            options = form.select('select[name="customer_id"] option')
            if options and plan["customer"] not in {o.get("value") for o in options}:
                raise ValueError("customer absent from order form")
            progress.before_orders = set(links)
            try:
                await self._submit(page, form, {"customer_id": plan["customer"], "note": ""}, deadline)
            except (ValueError, TimeoutError, OSError):
                pass  # Creation may have succeeded before the response was lost.
            page = await self._page(self.orders_url, deadline)
            links = self._order_links(page)
        matches = [
            links[row["ma don"]]
            for row in page.table(("ma don", "khach", "trang thai"))
            if row["ma don"] in links.keys() - progress.before_orders
            and fold(row["khach"]) == fold(plan["customer_name"]) and fold(row["trang thai"]) == "moi"
        ]
        if len(matches) != 1:
            raise ValueError("could not uniquely verify the new draft")
        progress.order_url = matches[0]

    async def _save_order(self, plan, progress, deadline):
        if progress.order_url is None:
            await self._create_or_recover(plan, progress, deadline)
        order = await self._page(progress.order_url, deadline)
        actual = self._lines(order)
        expected = {i["sku"]: (i["qty"], i["price"]) for i in plan["items"]}
        if any(expected.get(sku) != value for sku, value in actual.items()):
            raise ValueError("saved lines conflict with the reviewed order")
        for item in plan["items"]:
            sku = item["sku"]
            if sku in actual:
                continue
            if sku in progress.attempted_lines:
                raise ValueError("previous line write was not confirmed")
            form = order.form(("sku", "qty", "price"))
            progress.attempted_lines.add(sku)
            try:
                order = await self._submit(order, form, item, deadline)
            except (ValueError, TimeoutError, OSError):
                order = await self._page(progress.order_url, deadline)
            actual = self._lines(order)
            if actual.get(sku) != expected[sku]:
                raise ValueError("submitted line did not persist")
        if actual != expected:
            raise ValueError("order readback differs from the reviewed lines")
        progress.order_verified = True

    async def _send_reply(self, plan, progress, deadline):
        page = await self._page(self.mail_url, deadline)
        subject = "Re: " + plan["subject"]
        fields = {
            "to": plan["email"], "subject": subject, "in_reply_to": plan["message"],
            "body": f"Kính gửi Quý khách,\n\nTổng cộng: {plan['total']} đ\n\nTrân trọng.",
        }
        check_reply(fields, "Tổng cộng")

        def count_matches(folder):
            return sum(
                row["den"].casefold() == fields["to"].casefold()
                and row["tieu de"] == subject and row["tra loi"] == fields["in_reply_to"]
                for row in folder.table(("den", "tieu de", "tra loi"))
            )

        count = count_matches(page)
        if count == 0 and not progress.reply_attempted:
            form = page.form(fields.keys())
            progress.reply_attempted = True
            try:
                await self._submit(page, form, fields, deadline)
            except (ValueError, TimeoutError, OSError):
                pass  # Verify the outbox before considering any further action.
            count = count_matches(await self._page(self.mail_url, deadline))
        if count != 1 or not progress.reply_attempted:
            raise ValueError("reply could not be verified uniquely in outbox")
        progress.reply_verified = True

    async def apply(self, plan, deadline):
        await self._discover(deadline)
        progress = self.progress.setdefault(plan["customer"], Progress())
        if plan["mode"] == "order" and plan["items"]:
            await self._save_order(plan, progress, deadline)
        if plan["reply"] and not progress.reply_verified:
            await self._send_reply(plan, progress, deadline)
        return progress
