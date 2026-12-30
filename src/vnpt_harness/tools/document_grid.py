"""Locate ruled table cells and render a compact, indexed reading sheet."""
from __future__ import annotations

import base64
import io
import re
from math import ceil, floor

from PIL import Image, ImageDraw

from vnpt_harness.tools.image_utils import encode_image_bytes

ROWS_PER_SHEET = 8


def _line_centers(projection, minimum):
    import numpy as np

    pixels = np.flatnonzero(projection >= minimum)
    if not pixels.size:
        return []
    groups = np.split(pixels, np.flatnonzero(np.diff(pixels) > 2) + 1)
    return [int(round(np.mean(group))) for group in groups]


def _grids(gray):
    import cv2
    import numpy as np

    height, width = gray.shape
    _, ink = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    horizontal = cv2.morphologyEx(
        ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (max(25, width // 12), 1)),
    )
    vertical = cv2.morphologyEx(
        ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(18, height // 30))),
    )
    connected = cv2.dilate(cv2.bitwise_or(horizontal, vertical), np.ones((3, 3), dtype=np.uint8))
    _, _, components, _ = cv2.connectedComponentsWithStats(connected)
    grids = []
    for x, y, w, h, _ in components[1:]:
        if w < 80 or h < 42:
            continue
        region = np.s_[y:y + h, x:x + w]
        rows = _line_centers(np.count_nonzero(horizontal[region], axis=1), w * 0.65)
        cols = _line_centers(np.count_nonzero(vertical[region], axis=0), h * 0.65)
        if not (3 <= len(rows) <= 121 and 3 <= len(cols) <= 21):
            continue
        if min(np.diff(rows)) < 8 or min(np.diff(cols)) < 8:
            continue
        # On a merged or broken grid, a projected line can cross an empty
        # cell. Require each separator to span the detected table.
        if any(np.count_nonzero(np.any(horizontal[y+r-1:y+r+2, x+cols[0]:x+cols[-1]] != 0, axis=0))
               < (cols[-1] - cols[0]) * 0.85 for r in rows if y+r > 0):
            continue
        if any(np.count_nonzero(np.any(vertical[y+rows[0]:y+rows[-1], x+c-1:x+c+2] != 0, axis=1))
               < (rows[-1] - rows[0]) * 0.85 for c in cols if x+c > 0):
            continue
        grids.append(([int(y + r) for r in rows], [int(x + c) for c in cols]))
    return sorted(grids, key=lambda grid: (grid[0][0], grid[1][0]))


def _checkbox(cell):
    import cv2
    import numpy as np

    threshold, _ = cv2.threshold(cell, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    _, ink = cv2.threshold(cell, min(threshold, 180), 255, cv2.THRESH_BINARY_INV)
    contours, _ = cv2.findContours(ink, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    boxes = []
    for outline in contours:
        x, y, w, h = cv2.boundingRect(outline)
        if (min(w, h) >= 8 and 0.75 <= w / h <= 1.30 and h < cell.shape[0] - 1
                and cv2.contourArea(outline) >= w * h * 0.67):
            boxes.append((x, y, w, h))
    if len(boxes) != 1:
        return None
    x, y, w, h = boxes[0]
    inset = max(2, round(min(w, h) * 0.17))
    center = ink[y + inset:y + h - inset, x + inset:x + w - inset] != 0
    height, width = center.shape
    upper, lower = round(height * 0.42), round(height * 0.58)
    left, right = round(width * 0.42), round(width * 0.58)
    nw = np.mean(center[:upper, :left])
    ne = np.mean(center[:upper, right:])
    sw = np.mean(center[lower:, :left])
    se = np.mean(center[lower:, right:])
    if min(nw, ne, sw, se) >= 0.20:
        return "cross"
    if min(ne, sw) >= 0.16 and max(nw, se) < min(0.16, min(ne, sw) / 2):
        return "tick"
    return None


def _columns(requested, count):
    if not isinstance(requested, list) or len(requested) > count:
        raise ValueError("invalid_columns")
    if any(type(c) is not int or not 1 <= c <= count for c in requested):
        raise ValueError("invalid_columns")
    if len(set(requested)) != len(requested):
        raise ValueError("duplicate_columns")
    return sorted(requested)


def _sheet(image, rows, columns):
    first_cells = rows[0]["cells"]
    widths = [min(540, max(70, 2 * (c["pixels"][2] - c["pixels"][0]))) for c in first_cells]
    ratio = min(1, 1420 / sum(widths))
    widths = [int(w * ratio) for w in widths]
    heights = [min(130, max(40, 2 * (r["cells"][0]["pixels"][3] - r["cells"][0]["pixels"][1]))) for r in rows]
    sheet = Image.new("RGB", (sum(widths) + 40, sum(heights) + 25), "white")
    draw = ImageDraw.Draw(sheet)
    x = 40
    for col, width in zip(columns, widths, strict=True):
        draw.text((x + 4, 4), f"C{col}", fill="#215267", font_size=15)
        x += width
    y = 25
    for row, height in zip(rows, heights, strict=True):
        draw.text((3, y + 4), f"R{row['row']}", fill="#215267", font_size=15)
        x = 40
        for cell, width in zip(row["cells"], widths, strict=True):
            crop = image.crop(cell["pixels"])
            scale = min((width - 8) / crop.width, (height - 8) / crop.height, 3)
            crop = crop.resize((max(1, round(crop.width * scale)), max(1, round(crop.height * scale))),
                               Image.Resampling.LANCZOS)
            sheet.paste(crop, (x + 4, y + (height - crop.height) // 2))
            draw.rectangle((x, y, x + width - 1, y + height - 1), outline="#bbcbd3")
            x += width
        y += height
    return sheet


def _attachment(image, label, max_dim):
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return encode_image_bytes(buf.getvalue(), label=label, max_dim=max_dim, prefer_png=True)


def batch_table_view(raw, label, max_dim):
    """Use a single image for source context and magnified cells on a small ruled page."""
    import numpy as np

    with Image.open(io.BytesIO(raw)) as opened:
        opened.thumbnail((1500, 1500), Image.Resampling.LANCZOS)
        source = opened.convert("RGB")
    grids = _grids(np.asarray(source.convert("L")))
    if len(grids) != 1:
        return None
    row_lines, col_lines = grids[0]
    if len(row_lines) > ROWS_PER_SHEET + 1 or len(col_lines) > 11:
        return None
    columns = list(range(1, len(col_lines)))
    rows = []
    for i, (top, bottom) in enumerate(zip(row_lines, row_lines[1:]), 1):
        cells = [{"pixels": [left + 2, top + 2, right - 1, bottom - 1]}
                 for left, right in zip(col_lines, col_lines[1:])]
        rows.append({"row": i, "cells": cells})
    sheet = _sheet(source, rows, columns)
    source.thumbnail((round(max_dim * 0.34), max_dim - 23), Image.Resampling.LANCZOS)
    sheet.thumbnail((max_dim - source.width - 10, max_dim - 23), Image.Resampling.LANCZOS)
    card = Image.new("RGB", (source.width + sheet.width + 10, max(source.height, sheet.height) + 23), "white")
    draw = ImageDraw.Draw(card)
    draw.text((4, 3), "SOURCE PAGE", fill="#215267", font_size=14)
    draw.text((source.width + 10, 3), "TABLE CELLS", fill="#215267", font_size=14)
    card.paste(source, (0, 23))
    card.paste(sheet, (source.width + 10, 23))
    return _attachment(card, label, max_dim)


def group_short_pdf_pages(items, max_dim):
    """Keep consecutive short pages from a document in one labelled image."""
    groups = []
    page_ref = re.compile(r"(.+\.pdf)#page([1-9]\d*)$", re.I)
    for label, attachment in items:
        ref = page_ref.fullmatch(label)
        if ref and attachment.width >= 2 * attachment.height and groups and len(groups[-1]) < 4:
            previous, image = groups[-1][-1]
            other = page_ref.fullmatch(previous)
            if (other and image.width >= 2 * image.height and ref[1] == other[1]
                    and int(ref[2]) == int(other[2]) + 1):
                groups[-1].append((label, attachment))
                continue
        groups.append([(label, attachment)])
    results = []
    for group in groups:
        labels = [label for label, _ in group]
        if len(group) == 1:
            results.append((labels, group[0][1]))
            continue
        image = Image.new("RGB", (max(a.width for _, a in group), sum(22 + a.height for _, a in group)), "white")
        draw = ImageDraw.Draw(image)
        y = 0
        for label, attachment in group:
            draw.text((5, y + 3), "PAGE " + page_ref.fullmatch(label)[2], fill="#215267", font_size=15)
            with Image.open(io.BytesIO(base64.b64decode(attachment.data_b64))) as page:
                image.paste(page.convert("RGB"), (0, y + 22))
            y += 22 + attachment.height
        results.append((labels, _attachment(image, labels[0], max_dim)))
    return results


def _rotate_image(image: Image.Image, angle_deg: float) -> Image.Image:
    return image.rotate(angle_deg, resample=Image.Resampling.BICUBIC, expand=False, fillcolor="white")


def read_grid(raw, raster, args, *, ocr_dir=None):
    import numpy as np

    with Image.open(io.BytesIO(raw)) as opened:
        image = opened.convert("RGB")
    gray = np.asarray(image.convert("L"))
    grids = _grids(gray)
    # Handle slightly skewed scans (±1.5° / ±3.0°) before giving up on ruled grid detection
    if not grids:
        for angle in (-1.5, 1.5, -3.0, 3.0):
            cand_img = _rotate_image(image, angle)
            cand_gray = np.asarray(cand_img.convert("L"))
            cand_grids = _grids(cand_gray)
            if cand_grids:
                image = cand_img
                gray = cand_gray
                grids = cand_grids
                break
    if not grids:
        raise ValueError("no_ruled_grid")
    table = args.get("table", 1)
    if type(table) is not int or not 1 <= table <= len(grids):
        raise ValueError("invalid_table")
    row_lines, col_lines = grids[table - 1]
    count = len(col_lines) - 1
    columns = _columns(args.get("columns", list(range(1, count + 1))), count)
    if not columns:
        raise ValueError("empty_columns")
    marker_columns = set(_columns(args.get("checkbox_columns", []), count))
    if marker_columns - set(columns):
        raise ValueError("checkbox_columns_not_selected")
    offset = args.get("row_offset", 0)
    total = len(row_lines) - 1
    if type(offset) is not int or not 0 <= offset < total:
        raise ValueError("invalid_row_offset")
    src_x, src_y, src_right, src_bottom = raster["source_region"]
    source_width, source_height = raster["source_size"]
    scale_x = (src_right - src_x) / image.width
    scale_y = (src_bottom - src_y) / image.height
    end = min(total, offset + ROWS_PER_SHEET)

    # Official CPU OCR (Tesseract 5 LSTM) on table cells when available (0 LLM tokens!)
    cell_ocr_fn = None
    if ocr_dir is not None:
        from vnpt_harness.tools.cpu_ocr import recognize_cell

        cell_ocr_fn = recognize_cell

    rows = []
    ocr_applied = False
    for i in range(offset, end):
        top, bottom = row_lines[i:i + 2]
        cells = []
        for col in columns:
            left, right = col_lines[col - 1:col + 1]
            x0, y0, x1, y1 = left + 2, top + 2, right - 1, bottom - 1
            cell = {
                "column": col, "pixels": [x0, y0, x1, y1],
                "box": [
                    floor((src_x + x0 * scale_x) * 1000 / source_width),
                    floor((src_y + y0 * scale_y) * 1000 / source_height),
                    min(1000, ceil((src_x + x1 * scale_x) * 1000 / source_width)),
                    min(1000, ceil((src_y + y1 * scale_y) * 1000 / source_height)),
                ],
            }
            if col in marker_columns:
                cell["mark"] = _checkbox(gray[y0:y1, x0:x1])
            elif cell_ocr_fn is not None:
                ocr_res = cell_ocr_fn(gray[y0:y1, x0:x1], tessdata_dir=ocr_dir)
                if ocr_res is not None:
                    cell["text"], cell["conf"] = ocr_res
                    ocr_applied = True
            cells.append(cell)
        rows.append({"row": i + 1, "cells": cells})
    payload = {
        "path": raster["path"], "page": raster["page"], "table": table, "tables_found": len(grids),
        "total_rows": total, "total_columns": count, "raster_size": [image.width, image.height],
        "ocr_engine": "Tesseract 5 LSTM (vie)" if ocr_applied else None,
        "rows": rows, "next_row_offset": end if end < total else None,
    }
    return payload, _attachment(_sheet(image, rows, columns), "doc_table R/C", 1500)
