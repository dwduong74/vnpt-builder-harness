"""Discover visible mailbox pages and collect attachments without model calls.

This module also runs inside the task container. Keep dependencies in the stdlib.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
from collections import deque
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

MAX_HTML = 1_000_000
MAX_ATTACHMENT = 8_000_000
MAX_BYTES = 28_000_000
MAX_PAGES = 32
MAX_DOWNLOADS = 36
ALLOWED_EXT = {".csv", ".txt", ".tsv", ".pdf", ".jpg", ".jpeg", ".png", ".webp",
               ".xlsx", ".xls", ".docx", ".odt", ".zip", ".eml"}
LIST_ROUTES = re.compile(r"/(?:admin/|erp/)?(?:mail|mailbox|messages?)(?:/inbox)?/?|/inbox/?", re.I)
MAIL_DETAIL = re.compile(r"/(?:mail|inbox|mailbox|messages?)/(?:view/|read/|detail/|messages?/)?[\w.-]+/?$", re.I)
BAD_ACTION = re.compile(r"(?:^|[/_-])(?:delete|archive|trash|logout|reply|send|compose|mark|star|move|outbox|sent)(?:$|[/_-])", re.I)
DETAIL_KEYS = {"id", "mid", "msg", "msg_id", "mail_id", "message_id", "mail", "message", "open", "view", "email_id"}
PAGER_KEYS = {"page", "offset", "cursor", "p"}
BLOCKS = {"article", "br", "div", "h1", "h2", "h3", "h4", "hr", "li", "p", "pre", "section", "td", "tr"}


def fold(text):
    decomposed = unicodedata.normalize("NFKD", text.lower().replace("đ", "d"))
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def origin(url):
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("invalid mailbox origin")
    return parsed.scheme, parsed.hostname, parsed.port


def mailbox_seeds(task, discovered):
    """Start from user-authorized task URLs and mailbox routes observed by the existing probe."""
    if not re.search(r"\bhop thu\b", fold(task)):
        return []
    urls = [value.rstrip(".") for value in re.findall(r"https?://[A-Za-z0-9.-]+(?::[0-9]+)?(?:/[A-Za-z0-9_./-]*)?", task)]
    allowed = {origin(url) for url in urls if urlsplit(url).hostname in ("shop.local", "mail.local", "erp.local")}
    candidates = [url.removeprefix("LANDING:") for url in discovered]
    explicit = [url for url in dict.fromkeys(urls) if origin(url) in allowed]
    visible = []
    for url in candidates:
        try:
            if origin(url) in allowed and LIST_ROUTES.fullmatch(urlsplit(url).path):
                visible.append(url)
        except ValueError:
            continue
    return list(dict.fromkeys(visible + explicit))[:6]


class MailHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.parts = []
        self.heading = []
        self._in_heading = False
        self._hidden = None
        self._link = None

    def handle_starttag(self, tag, attrs):
        if self._hidden:
            return
        if tag in {"script", "style", "noscript", "template", "svg"}:
            self._hidden = tag
            return
        if tag in BLOCKS:
            self.parts.append("\n")
        if tag in ("title", "h1", "h2"):
            self._in_heading = True
        attrs = dict(attrs)
        if tag == "a" and attrs.get("href"):
            self._link = (attrs, [])

    def handle_endtag(self, tag):
        if self._hidden:
            if tag == self._hidden:
                self._hidden = None
            return
        if tag in ("title", "h1", "h2"):
            self._in_heading = False
        if tag == "a" and self._link:
            attrs, parts = self._link
            label = " ".join("".join(parts).split()) or attrs.get("aria-label") or attrs.get("title") or ""
            self.links.append((attrs, label[:220]))
            self._link = None
        if tag in BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._hidden:
            self.parts.append(data)
            if self._in_heading:
                self.heading.append(data)
            if self._link:
                self._link[1].append(data)

    def body(self):
        return "\n".join(" ".join(line.split()) for line in "".join(self.parts).splitlines() if line.strip())


def link_kind(page, url, attrs, label):
    p = urlsplit(url)
    decoded_path = unquote(p.path).lower()
    if BAD_ACTION.search(decoded_path):
        return ""
    query = {key.lower(): value for key, value in parse_qsl(p.query, keep_blank_values=True)}
    if any(BAD_ACTION.search(key) or (key in ("action", "folder", "tab") and BAD_ACTION.search(value))
           for key, value in query.items()):
        return ""
    label_fold = fold(label).strip(" ‹›»→")
    if ("download" in attrs or "attachment" in decoded_path or "/download/" in decoded_path
            or Path(label).suffix.lower() in ALLOWED_EXT or Path(decoded_path).suffix.lower() in ALLOWED_EXT):
        return "attachment"
    if LIST_ROUTES.fullmatch(decoded_path):
        if DETAIL_KEYS & query.keys():
            return "detail"
        if not query or PAGER_KEYS & query.keys() or any(v == "inbox" for v in query.values()):
            return "list"
    if MAIL_DETAIL.search(decoded_path):
        return "detail"
    if urlsplit(page).path == p.path and (
        "next" in (attrs.get("rel") or "").split() or PAGER_KEYS & query.keys()
        or label_fold in {"tiep", "tiep theo", "trang sau", "next"}
    ):
        return "list"
    if label_fold in {"hop thu", "hop thu den", "thu den", "inbox", "mail"} and not query:
        return "list"
    return ""


def attachment_name(attrs, label, url, mime):
    for value in (attrs.get("download"), label, unquote(urlsplit(url).path.rsplit("/", 1)[-1])):
        if value:
            base = re.sub(r"[^\w.() -]", "_", value.replace("\\", "/").rsplit("/", 1)[-1]).strip(" .")
            if Path(base).suffix.lower() in ALLOWED_EXT and len(base) <= 140:
                return base
    ext = {"application/pdf": ".pdf", "text/csv": ".csv", "text/plain": ".txt", "image/jpeg": ".jpg",
           "image/png": ".png", "image/webp": ".webp",
           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
           "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
           "application/zip": ".zip", "message/rfc822": ".eml"}.get(mime, "")
    return "attachment" + ext if ext else ""


def valid_attachment(name, data):
    if not data:
        return False
    ext = Path(name).suffix.lower()
    if ext == ".pdf":
        return data.startswith(b"%PDF-")
    if ext in (".docx", ".xlsx", ".odt", ".zip"):
        return data.startswith(b"PK\x03\x04")
    if ext in (".jpg", ".jpeg"):
        return data.startswith(b"\xff\xd8\xff")
    if ext == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if ext == ".webp":
        return data.startswith(b"RIFF") and data[8:12] == b"WEBP"
    if ext == ".xls":
        return data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
    head = data[:4096].lstrip(b"\xef\xbb\xbf \n\r\t").lower()
    return (ext in (".csv", ".tsv", ".txt", ".eml") and b"\0" not in head
            and not head.startswith((b"<!doctype html", b"<html", b"<head", b"<body")))


def scan(seeds, fetch, directory, seconds):
    """Follow only links shown in authorized HTML, with bounded jobs and explicit missing coverage."""
    deadline = time.monotonic() + seconds
    queue = deque((url, "entry", "") for url in seeds)
    seen, mail, files, problems = set(), [], {}, []
    downloaded_bytes = downloaded = pages = 0
    listed = False
    directory = Path(directory)
    while queue and pages < MAX_PAGES and deadline - time.monotonic() > 0.8:
        url, kind, label = queue.popleft()
        if url in seen:
            continue
        seen.add(url)
        pages += 1
        try:
            final, mime, body = fetch(url, MAX_HTML, deadline)
            if mime not in ("text/html", "application/xhtml+xml"):
                raise ValueError("not_html")
            parser = MailHTML()
            parser.feed(body.decode("utf-8", errors="replace"))
            parser.close()
        except (HTTPError, URLError, ValueError, OSError, TimeoutError) as exc:
            problems.append({"at": kind, "url": url, "error": getattr(exc, "code", type(exc).__name__)})
            continue
        seen.add(final)
        links = []
        for attrs, text in parser.links:
            target = urljoin(final, attrs["href"]).split("#", 1)[0]
            try:
                if target == final or origin(target) != origin(final):
                    continue
            except ValueError:
                continue
            use = link_kind(final, target, attrs, text)
            if use:
                links.append((target, use, text, attrs))
        if kind == "list" or any(use == "detail" for _, use, _, _ in links):
            listed = True
        if kind != "detail":
            next_pages = [(u, k, text) for u, k, text, _ in links if k in ("detail", "list") and u not in seen]
            # Keep the message details ahead of subsequent list pages.
            queue.extendleft(reversed([p for p in next_pages if p[1] == "detail"]))
            queue.extend(p for p in next_pages if p[1] == "list")
            continue
        content = parser.body()
        item = {"url": final, "subject": label or " ".join(parser.heading)[:220], "body": content[:8500],
                "body_clipped": len(content) > 8500, "attachments": []}
        for target, use, text, attrs in links:
            if use != "attachment":
                continue
            if target in files:
                item["attachments"].append(files[target])
                continue
            attachment = {"url": target, "label": text}
            item["attachments"].append(attachment)
            files[target] = attachment
            if downloaded >= MAX_DOWNLOADS or deadline - time.monotonic() <= 0.8 or downloaded_bytes >= MAX_BYTES:
                attachment["error"] = "budget"
                continue
            downloaded += 1
            try:
                _, mime, data = fetch(target, min(MAX_ATTACHMENT, MAX_BYTES - downloaded_bytes), deadline)
                downloaded_bytes += len(data)
                name = attachment_name(attrs, text, target, mime)
                if not name or mime in ("text/html", "application/xhtml+xml") or not valid_attachment(name, data):
                    attachment["error"] = "unexpected_content"
                    continue
                key = hashlib.sha256(data).hexdigest()
                dest = directory / key[:24] / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                if not dest.is_file():
                    dest.write_bytes(data)
                attachment.update(path=str(dest), size=len(data), sha256=key)
            except (HTTPError, URLError, ValueError, OSError, TimeoutError) as exc:
                attachment["error"] = getattr(exc, "code", type(exc).__name__)
        mail.append(item)

    remaining = len({u for u, _, _ in queue if u not in seen})
    snapshot = {"mail": mail, "pages": pages, "listing_seen": listed, "pending_pages": remaining,
                "files": sum("path" in f for f in files.values()), "attachment_errors": sum("error" in f for f in files.values()),
                "errors": problems[:15]}
    if mail:
        directory.mkdir(parents=True, exist_ok=True)
        manifest = directory / "manifest.json"
        snapshot["manifest_path"] = str(manifest)
        with manifest.open("x", encoding="utf-8") as fp:
            json.dump(snapshot, fp, ensure_ascii=False, separators=(",", ":"))
    return snapshot
