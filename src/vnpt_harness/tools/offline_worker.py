"""CPU-only helper uploaded to /tmp in a task container. No network, no model SDK."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

ROOTS = (Path("/app"), Path("/tmp"))
EXT = {".pdf", ".docx", ".xlsx", ".csv", ".tsv", ".txt", ".png", ".jpg", ".jpeg", ".webp"}
PRIVATE = re.compile(r"(?:^|[._ -])(?:api[-_ ]?keys?|apm[-_ ]?keys?|keys?|secrets?|credentials?|tokens?|passwords?|session|cookies?|auth|env)(?:[._ -]|$)", re.I)
MAX_BYTES = 20 * 1024 * 1024
MAX_PAGES = 100


def safe_path(raw):
    if not isinstance(raw, str) or not raw or len(raw) > 512 or any(ord(c) < 32 for c in raw):
        raise ValueError("invalid_path")
    p = Path(raw)
    if not p.is_absolute():
        p = Path("/app") / p
    if not any(p.is_relative_to(root) for root in ROOTS) or any(
        x.startswith(".") or PRIVATE.search(x) for x in p.parts
    ):
        raise ValueError("restricted_path")
    if any(x.is_symlink() for x in (p, *p.parents)) or p.resolve() != p:
        raise ValueError("symlink_not_allowed")
    return p


def files(paths):
    if not isinstance(paths, list) or not 1 <= len(paths) <= 32:
        raise ValueError("expected_1_to_32_paths")
    result = set()
    errors = []
    for i, raw in enumerate(paths):
        try:
            p = safe_path(raw)
            if p.is_dir():
                if (p == Path("/app") and Path("/app") in ROOTS) or (
                    p.is_relative_to(Path("/tmp")) and Path("/tmp") in ROOTS
                ):
                    raise ValueError("select_specific_downloads")
                for folder, dirs, names in os.walk(p, followlinks=False):
                    dirs[:] = sorted(n for n in dirs if not n.startswith(".") and not PRIVATE.search(n))
                    for name in sorted(names):
                        if Path(name).suffix.lower() not in EXT:
                            continue
                        try:
                            result.add(safe_path(str(Path(folder) / name)))
                        except ValueError:
                            continue
                        if len(result) > 300:
                            raise ValueError("select_smaller_folder")
            elif p.is_file() and p.suffix.lower() in EXT:
                result.add(p)
            else:
                raise ValueError("not_found_or_unsupported")
        except ValueError as exc:
            errors.append({"input": i + 1, "error": str(exc)})
    return sorted(result), errors


def kind(p):
    if not p.is_file() or p.suffix.lower() not in EXT or not 0 < p.stat().st_size <= MAX_BYTES:
        raise ValueError("missing_empty_unsupported_or_large")
    with p.open("rb") as f:
        header = f.read(512)
    if header.startswith(b"%PDF-"):
        return "pdf"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if header.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return "webp"
    if header.startswith(b"PK"):
        with zipfile.ZipFile(p) as archive:
            if len(archive.infolist()) > 3000 or sum(f.file_size for f in archive.infolist()) > 32 * 1024**2:
                raise ValueError("office_size_limit")
            if "word/document.xml" in archive.namelist():
                return "docx"
            if "xl/workbook.xml" in archive.namelist():
                return "xlsx"
    if p.suffix.lower() in {".csv", ".tsv", ".txt"} and b"\0" not in header:
        return "text"
    raise ValueError("invalid_signature")


def run_cpu(args):
    return subprocess.run(args, capture_output=True, timeout=6, check=True).stdout


def extract(p, fmt):
    if fmt == "pdf":
        info = run_cpu(["pdfinfo", str(p)]).decode(errors="replace")
        count = int(re.search(r"(?m)^Pages:\s*(\d+)", info)[1])
        if count > MAX_PAGES:
            raise ValueError("pdf_over_100_pages_use_inspect_document")
        text = run_cpu(["pdftotext", "-layout", "-enc", "UTF-8", str(p), "-"]).decode("utf-8", "replace")
        parts = text.split("\f")
        if len(parts) < count:
            raise ValueError("missing_page_boundaries")
        return [(f"p{i+1}", body.strip()) for i, body in enumerate(parts[:count])]
    if fmt == "docx":
        with zipfile.ZipFile(p) as archive:
            root = ET.fromstring(archive.read("word/document.xml"))
        paragraphs = ["".join(n.text or "" for n in para.iter() if n.tag.endswith("}t"))
                      for para in root.iter() if para.tag.endswith("}p")]
        return [("paragraphs", "\n".join(paragraphs))]
    if fmt == "xlsx":
        import vh_xlsx
        book = vh_xlsx.read_xlsx(p)
        return [(name, "\n".join("\t".join("" if cell is None else str(cell) for cell in row)
                                  for row in sheet["rows"])) for name, sheet in book.items()]
    if fmt == "text":
        return [("text", p.read_text(encoding="utf-8-sig"))]
    return []


def fold(s):
    s = unicodedata.normalize("NFD", s.casefold().replace("đ", "d"))
    return " ".join("".join(c for c in s if not unicodedata.combining(c)).split())


def search(units, terms):
    hits = []
    count = 0
    for source, text in units:
        for n, line in enumerate(text.splitlines(), 1):
            value = fold(line)
            pos = min((value.find(t) for t in terms if t in value), default=-1)
            if pos >= 0:
                count += 1
                if len(hits) < 6:
                    start = max(0, pos - 70)
                    hits.append([source, n, " ".join(line.split())[start:start+230]])
    return count, hits


def scan(args):
    start = time.monotonic()
    documents, errors = files(args.get("paths"))
    offset = max(0, int(args.get("offset", 0)))
    query = args.get("terms", [])
    if not isinstance(query, list) or len(query) > 12 or any(
        not isinstance(t, str) or not fold(t) or len(t) > 150 for t in query
    ):
        raise ValueError("invalid_terms")
    terms = [fold(t) for t in query]
    searching = args["mode"] == "doc_search"
    if searching and not terms:
        raise ValueError("empty_search")
    rows = []
    seen = {}
    size = 0
    for p in documents[offset:offset + 32]:
        if size >= 6500 or (rows and time.monotonic() - start >= 12):
            break
        item = {"path": str(p)}
        try:
            fmt = kind(p)
            item["type"] = fmt
            suffix = p.suffix[1:].lower()
            if suffix.replace("jpg", "jpeg") != fmt and fmt != "text":
                item["wrong_extension"] = True
            with p.open("rb") as f:
                digest = hashlib.file_digest(f, "sha256").hexdigest()
            item["id"] = digest[:12]
            if digest in seen:
                item["duplicate_of"] = seen[digest]
            else:
                units = extract(p, fmt)
                if fmt == "pdf":
                    item["pages"] = len(units)
                    item["check_visual"] = [k for k, v in units if len("".join(v.split())) < 40]
                elif not units:
                    item["check_visual"] = True
                if searching:
                    item["matches"], item["hits"] = search(units, terms)
                elif units:
                    item["sample"] = " ".join(units[0][1].split())[:95]
                seen[digest] = str(p)
        except (OSError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile, ET.ParseError,
                ImportError, TypeError, KeyError, IndexError, RuntimeError) as exc:
            item["error"] = str(exc) if type(exc) is ValueError and re.fullmatch("[a-z_0-9]+", str(exc)) else type(exc).__name__
        rows.append(item)
        size += len(json.dumps(item, ensure_ascii=False))
    end = offset + len(rows)
    return {"total": len(documents), "next_offset": end if end < len(documents) else None,
            "errors": errors, "documents": rows}


def catalog(args):
    """Single CPU raster pass over PDF headers. Never assume equal headings imply equal documents."""
    start = time.monotonic()
    documents, errors = files(args.get("paths"))
    pdfs = [p for p in documents if p.suffix.lower() == ".pdf"]
    offset = max(0, int(args.get("offset", 0)))
    rows = []
    for i, path in enumerate(pdfs[offset:offset + 32], 1):
        if rows and time.monotonic() - start >= 15:
            break
        row = {"slot": i, "path": str(path)}
        try:
            if kind(path) != "pdf":
                raise ValueError("not_pdf")
            thumb = run_cpu(["pdftoppm", "-singlefile", "-f", "1", "-l", "1",
                             "-scale-to-x", "640", "-scale-to-y", "-1", "-H", "104",
                             "-jpeg", "-jpegopt", "quality=90", str(path)])
            if not thumb.startswith(b"\xff\xd8"):
                raise ValueError("invalid_render")
            row["jpeg"] = base64.b64encode(thumb).decode()
        except (OSError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
            row["error"] = type(exc).__name__
        rows.append(row)
    end = offset + len(rows)
    return {"items": rows, "errors": errors, "total_pdfs": len(pdfs),
            "next_offset": end if end < len(pdfs) else None}


def preview(args):
    targets = args.get("items")
    if not isinstance(targets, list) or not 1 <= len(targets) <= 6:
        raise ValueError("expected_1_to_6_previews")
    rows = []
    with tempfile.TemporaryDirectory(prefix="vhpreview-") as folder:
        for i, item in enumerate(targets, 1):
            try:
                p = safe_path(item["path"])
                fmt = kind(p)
                page = int(item.get("page", 1))
                if not 1 <= page <= 500:
                    raise ValueError("invalid_page")
                if fmt == "pdf":
                    prefix = str(Path(folder) / str(i))
                    run_cpu(["pdftoppm", "-png", "-scale-to", "600", "-singlefile", "-f", str(page),
                             "-l", str(page), str(p), prefix])
                    source = "png:" + prefix + ".png"
                elif fmt in {"png", "jpeg", "webp"} and page == 1:
                    # Read only the selected file, never expand ImageMagick filename patterns.
                    local = Path(folder) / f"{i}.{fmt}"
                    local.write_bytes(p.read_bytes())
                    source = f"{fmt}:{local}[0]"
                else:
                    raise ValueError("not_visual")
                raw = run_cpu(["convert", "-limit", "thread", "1", "-limit", "memory", "64MiB",
                               "-limit", "map", "96MiB", "-limit", "disk", "0", source, "-auto-orient",
                               "-thumbnail", "500x550>", "-background", "white", "-alpha", "remove",
                               "-quality", "78", "jpeg:-"])
                rows.append({"slot": i, "path": str(p), "page": page, "jpeg": base64.b64encode(raw).decode()})
            except (OSError, TypeError, ValueError, KeyError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
                rows.append({"slot": i, "error": type(exc).__name__})
    return {"items": rows}


def fingerprint(args):
    """Content-aware change detector for one task so same-name different-content files never collide."""
    if args.get("reader") == "batch_vision_read" and any(safe_path(p).is_dir() for p in args["paths"]):
        # The batch reader expands extra formats (including BMP) and directory patterns.
        return {}
    entries, errors = files(args["paths"])
    if errors or not entries:
        return {}
    digest = hashlib.sha256()
    stats = []
    for p in entries:
        s = p.stat()
        content_hash = ""
        if p.is_file() and s.st_size <= 20 * 1024 * 1024:
            try:
                with p.open("rb") as fh:
                    content_hash = hashlib.file_digest(fh, "sha256").hexdigest()
            except OSError:
                content_hash = ""
        digest.update(repr((str(p), s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns, content_hash)).encode())
        stats.append([str(p), [s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns, content_hash]])
    return {"stamp": digest.hexdigest(), "stats": stats}


def source_inspect(args):
    import vh_sources

    p = safe_path(args["path"])
    suffix = p.suffix.lower()
    archive = args["mode"] == "archive_inspect"
    if suffix not in ({".zip", ".gz", ".tar", ".tgz"} if archive else {".eml", ".html", ".txt"}):
        raise ValueError("unsupported input")
    if not p.is_file() or p.stat().st_size > MAX_BYTES:
        raise ValueError("missing or too large")
    if archive:
        return vh_sources.archive_inspect(p.read_bytes(), args.get("expected"))
    return vh_sources.email_extract(p.read_bytes(), suffix)


def snapshot(args):
    """Bound extraction to one page of the inventory. Reuse units on matching full hashes."""
    paths, errors = files(args["paths"])
    start = time.monotonic()
    offset = max(0, int(args.get("offset", 0)))
    records, blobs = [], {}
    known = set(args.get("known", []))
    available = 800_000
    for path in paths[offset:offset + 32]:
        if records and (time.monotonic() - start > 8 or available < 1):
            break
        row = {"path": str(path)}
        try:
            fmt = kind(path)
            with path.open("rb") as stream:
                key = hashlib.file_digest(stream, "sha256").hexdigest()
            stat = path.stat()
            row.update(type=fmt, digest=key, stamp=[stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns])
            if key not in known and key not in blobs:
                units = extract(path, fmt)
                clipped = []
                for name, text in units:
                    limit = min(available, 160_000)
                    clipped.append([name, text[:limit], len(text) > limit])
                    available -= min(limit, len(text))
                blobs[key] = clipped
        except Exception as exc:
            row["error"] = type(exc).__name__
        records.append(row)
    end = offset + len(records)
    return {"documents": records, "blobs": blobs, "errors": errors, "total": len(paths),
            "next_offset": end if end < len(paths) else None}


def raster(args):
    p = safe_path(args["path"])
    fmt = kind(p)
    page = args.get("page", 1)
    box = args.get("box", [0, 0, 1000, 1000])
    if type(page) is not int or not 1 <= page <= 500:
        raise ValueError("invalid_page")
    if not isinstance(box, list) or len(box) != 4 or any(type(v) is not int for v in box):
        raise ValueError("invalid_box")
    left, top, right, bottom = box
    if not (0 <= left < right <= 1000 and 0 <= top < bottom <= 1000):
        raise ValueError("invalid_box")
    with tempfile.TemporaryDirectory(prefix="vhregion-") as tmp:
        source = Path(tmp) / "page"
        if fmt == "pdf":
            run_cpu(["pdftoppm", "-png", "-singlefile", "-scale-to", "2400", "-f", str(page),
                     "-l", str(page), str(p), str(source)])
            src = "png:" + str(source) + ".png"
        elif fmt in {"png", "jpeg", "webp"} and page == 1:
            source.write_bytes(p.read_bytes())
            src = f"{fmt}:{source}[0]"
        else:
            raise ValueError("expected_image_or_pdf")
        limits = ["-limit", "thread", "1", "-limit", "memory", "144MiB",
                  "-limit", "map", "144MiB", "-limit", "disk", "0"]
        convert = ["convert", *limits, src, "-auto-orient", "+repage"]
        w, h = map(int, run_cpu([*convert, "-format", "%w %h", "info:"]).split())
        x, y = w * left // 1000, h * top // 1000
        cw, ch = (right*w+999)//1000 - x, (bottom*h+999)//1000 - y
        ocr = args["mode"] == "doc_ocr"
        table = args["mode"] == "doc_table"
        edge = min(2200, max(cw, ch)) if table else min(2200 if ocr else 1500, max(cw, ch) * 3)
        opts = ["-colorspace", "Gray", "-contrast-stretch", "0.2%x0.2%"] if ocr else []
        fmt_opts = ["PNG24:-"] if table else ["-quality", "92", "jpeg:-"]
        raw = run_cpu([*convert, "-crop", f"{cw}x{ch}+{x}+{y}", "+repage", "-background", "white",
                       "-alpha", "remove", "-resize", f"{edge}x{edge}", *opts, *fmt_opts])
        signature = b"\x89PNG\r\n\x1a\n" if table else b"\xff\xd8"
        if not raw.startswith(signature) or len(raw) > 4_000_000:
            raise ValueError("invalid_render")
        payload = {"path": str(p), "page": page, "box": box, "source_size": [w, h]}
        if table:
            return {**payload, "source_region": [x, y, x + cw, y + ch], "png": base64.b64encode(raw).decode()}
        return {**payload, "jpeg": base64.b64encode(raw).decode()}


if __name__ == "__main__":
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (384 * 1024**2, 384 * 1024**2))
    os.environ.update(LC_ALL="C", OMP_NUM_THREADS="1")
    try:
        request = json.loads(base64.b64decode(sys.argv[1]))
        result = {"doc_preview": preview, "doc_catalog": catalog, "doc_crop": raster, "snapshot": snapshot,
                  "archive_inspect": source_inspect, "email_extract": source_inspect,
                  "doc_table": raster, "doc_ocr": raster, "stamp": fingerprint}.get(request["mode"], scan)(request)
        print(json.dumps(result, ensure_ascii=True))
    except Exception as exc:
        print(json.dumps({"error": type(exc).__name__}))
