"""Task-only document index. Nothing is persisted or sent to a model implicitly."""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import PurePosixPath

from vnpt_harness.tools.offline_worker import fold, search


class DocumentMemory:
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript("""
        CREATE TABLE source(path TEXT PRIMARY KEY, digest TEXT, kind TEXT, stamp TEXT);
        CREATE TABLE unit(digest TEXT, page TEXT, body TEXT, clipped INTEGER, PRIMARY KEY(digest,page));
        CREATE TABLE visual(digest TEXT, page TEXT, field TEXT, value TEXT, PRIMARY KEY(digest,page,field));
        """)
        self.hits = 0
        self.worker = None
        self.indexed = 0
        self.next_offset = None

    def ingest(self, payload):
        with self.db:
            for row in payload["documents"]:
                path = row["path"]
                self.db.execute("DELETE FROM source WHERE path=?", (path,))
                if row.get("error"):
                    continue
                digest = row["digest"]
                self.db.execute("INSERT INTO source VALUES(?,?,?,?)",
                                (path, digest, row["type"], json.dumps(row["stamp"])))
                if digest in payload["blobs"]:
                    self.db.executemany("INSERT OR REPLACE INTO unit VALUES(?,?,?,?)",
                                        ((digest, *item) for item in payload["blobs"][digest]))
                    self.indexed += 1
            for table in ("unit", "visual"):
                self.db.execute(f"DELETE FROM {table} WHERE digest NOT IN (SELECT digest FROM source)")

    async def refresh(self, paths, offset=0, timeout=9):
        known = [r[0] for r in self.db.execute(
            "SELECT DISTINCT digest FROM source WHERE digest NOT IN (SELECT digest FROM unit WHERE clipped) LIMIT 72")]
        payload = await self.worker.run({"mode": "snapshot", "paths": paths, "offset": offset, "known": known}, timeout)
        if "documents" not in payload:
            raise ValueError("snapshot unavailable")
        self.ingest(payload)
        if not offset and payload["next_offset"] is None:
            present = {r["path"] for r in payload["documents"]}
            for path, in self.db.execute("SELECT path FROM source").fetchall():
                if path not in present and any(PurePosixPath(path).is_relative_to(p) for p in paths):
                    self.db.execute("DELETE FROM source WHERE path=?", (path,))
        return payload

    def units(self, path):
        return self.db.execute("""SELECT page,body,clipped FROM unit JOIN source USING(digest)
                                WHERE path=? ORDER BY unit.rowid""", (path,)).fetchall()

    def summary(self, paths=None):
        seen, result = {}, []
        for path, key, kind in self.db.execute("SELECT path,digest,kind FROM source ORDER BY path"):
            if paths is not None and path not in paths:
                continue
            row = {"path": path, "type": kind, "id": key[:12]}
            if key in seen:
                row["duplicate_of"] = seen[key]
            else:
                seen[key] = path
                units = self.units(path)
                row["units"] = len(units)
                if kind == "xlsx":
                    row["sheets"] = [n for n, _, _ in units[:20]]
                row["check_visual"] = [n for n, s, short in units if short or
                                       (kind == "pdf" and len("".join(s.split())) < 40)]
                if not units:
                    row["check_visual"] = ["image"]
                if units:
                    row["sample"] = " ".join(units[0][1].split())[:125]
            result.append(row)
        return result

    def find(self, path, terms):
        query = [fold(t) for t in terms]
        if not 1 <= len(query) <= 12 or any(not t or len(t) > 150 for t in query):
            raise ValueError("invalid terms")
        units = self.units(path)
        if not units or any(u[2] for u in units):
            return None
        self.hits += 1
        count, hits = search([(n, text) for n, text, _ in units], query)
        return {"path": path, "matches": count, "hits": hits}

    def record_fields(self, path, page, fields):
        src = self.db.execute("SELECT digest FROM source WHERE path=?", (path,)).fetchone()
        if not src:
            return
        with self.db:
            for field, value in fields.items():
                if value is not None and value != "" and len(str(value)) <= 8000:
                    self.db.execute("INSERT OR REPLACE INTO visual VALUES(?,?,?,?)",
                                    (src[0], page, field, json.dumps(value, ensure_ascii=False)))

    def facts(self, path, page):
        return {k: json.loads(v) for k, v in self.db.execute(
            "SELECT field,value FROM visual JOIN source USING(digest) WHERE path=? AND page=?", (path, page))}

    def text_result(self, path, page_range=""):
        units = self.units(path)
        if not units:
            return None
        kind = self.db.execute("SELECT kind FROM source WHERE path=?", (path,)).fetchone()[0]
        if kind not in {"text", "docx", "pdf"} or (kind != "pdf" and page_range):
            return None
        ids = list(range(1, len(units)+1))
        pages = ids
        if page_range:
            match = re.fullmatch(r"([1-9]\d*)(?:-([1-9]\d*))?", page_range)
            if not match or not 1 <= int(match[1]) <= int(match[2] or match[1]) <= len(ids):
                return None
            pages = list(range(int(match[1]), int(match[2] or match[1])+1))
        rows = [units[i-1] for i in pages]
        if any(c or not s or (kind == "pdf" and len("".join(s.split())) < 40) for _, s, c in rows):
            return None
        body = "\n".join(f"[{n}]\n{v}" for n, v, _ in rows)
        if len(body) > 7500:
            return None
        if kind == "pdf":
            body += "\n[COVERAGE REPORT]\n" + json.dumps({"total_pages": len(ids), "pages_read": pages,
                "pages_unread": sorted(set(ids)-set(pages)), "truncated_pages": [], "decode_errors": []})
        self.hits += 1
        return f"Document: {path}\n{body}"
