"""Bounded archive and mail readers used inside the task container."""
from __future__ import annotations

import gzip
import hashlib
import io
import re
import tarfile
import zipfile
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import PurePosixPath

LIMIT = 20 * 1024**2


def safe_member(name):
    path = PurePosixPath(name)
    if not name or path.is_absolute() or ":" in name or "\\" in name or any(
        x.startswith(".") or re.search(r"(?i)(?:^|[._ -])(key[s]?|auth|token|session|secret|passw\w*|credential\w*|cookie\w*)(?:$|[._ -])", x)
        for x in path.parts
    ):
        raise ValueError("unsafe member")
    return str(path)


def archive_inspect(raw, expected=None):
    remaining = LIMIT
    entries, seen = {}, {}

    def add(name, stream):
        nonlocal remaining
        name = safe_member(name)
        if name in entries or len(entries) >= 300:
            raise ValueError("duplicate name or count limit")
        data = stream.read(remaining+1)
        remaining -= len(data)
        if remaining < 0:
            raise ValueError("expanded size limit")
        digest = hashlib.sha256(data).hexdigest()
        entries[name] = {"size": len(data), "sha256": digest, "duplicate_of": seen.get(digest)}
        seen[digest] = name

    if zipfile.is_zipfile(io.BytesIO(raw)):
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            for info in archive.infolist():
                safe_member(info.filename)
                if info.external_attr >> 28 == 10 or info.flag_bits & 1:
                    raise ValueError("link/encrypted")
                if not info.is_dir():
                    with archive.open(info) as stream:
                        add(info.filename, stream)
    else:
        if raw[:2] == b"\x1f\x8b":
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                raw = gz.read(LIMIT+1)
            if len(raw) > LIMIT:
                raise ValueError("expanded size limit")
            if raw[257:262] != b"ustar":
                add("payload", io.BytesIO(raw))
        if not entries:
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
                for info in archive:
                    safe_member(info.name)
                    if not info.isdir():
                        if not info.isfile() or info.issparse():
                            raise ValueError("unsafe tar entry")
                        with archive.extractfile(info) as stream:
                            add(info.name, stream)
    return {"entries": entries, "missing": sorted(set(expected or [])-entries.keys())}


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.ignore = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.ignore = True

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.ignore = False

    def handle_data(self, data):
        if not self.ignore:
            self.parts.append(data.strip())


def email_extract(raw, suffix=".eml"):
    meta = {}
    if suffix == ".eml":
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        meta.update(sender=str(msg.get("From", "")), subject=str(msg.get("Subject", "")),
                    thread=str(msg.get("References") or msg.get("In-Reply-To") or msg.get("Message-ID") or ""))
        if msg["Date"]:
            meta["date"] = parsedate_to_datetime(str(msg["Date"])).isoformat()
        meta["attachments"] = [safe_member(x.get_filename()) for x in msg.iter_attachments() if x.get_filename()]
        part = msg.get_body(preferencelist=("plain", "html"))
        text = part.get_content() if part else ""
        html = bool(part and part.get_content_subtype() == "html")
    else:
        text, html = raw.decode("utf-8-sig"), suffix == ".html"
    if html:
        parser = PlainText()
        parser.feed(text)
        text = " ".join(s for s in parser.parts if s)
    content = meta.get("subject", "") + "\n" + text
    return {**meta, "body": text[:9000], "clipped": len(text) > 9000,
            "codes": sorted(set(re.findall(r"\b[A-Z]{2,}[-_]?\d+\b", content)))[:100],
            "revision_candidate": bool(re.search("đính chính|sửa đổi|cập nhật|thay thế", content, re.I))}
