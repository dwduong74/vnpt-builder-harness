"""Geometry hints from visible pixels. Never classify, select or operate a control."""
from __future__ import annotations

from itertools import groupby

from PIL import Image, ImageChops


def row_centers(roi: Image.Image, y_offset: int) -> list[int]:
    """Estimate text baselines' midpoints from horizontal contrast in the selected panel."""
    w, h = roi.size
    if w < 20 or h < 6:
        return []
    gray = roi.convert("L")
    contrast = ImageChops.difference(gray.crop((1, 0, w, h)), gray.crop((0, 0, w-1, h)))
    mask = contrast.point(lambda d: 255 if d >= 45 else 0)
    ratios = mask.resize((1, h), Image.Resampling.BOX).tobytes()
    # Use the quiet rows to discount stationary column borders.
    floor = sorted(ratios)[h//6]
    hits = [y for y, r in enumerate(ratios) if r >= floor + max(1, round(3*255/w))]
    centers = []
    for _, run in groupby(enumerate(hits), lambda pair: pair[1]-pair[0]):
        ys = [y for _, y in run]
        if 4 <= len(ys) <= 36:
            centers.append(y_offset + (ys[0]+ys[-1])//2)
    return centers[:40]


def color_blocks(roi: Image.Image, x_offset: int, y_offset: int) -> list[tuple[int, int, int, int]]:
    """Find up to 10 rectangular saturated areas. Positions have a few pixels of uncertainty."""
    w, h = roi.size
    if min(w, h) < 8:
        return []
    step = 4 if w*h > 120_000 else 2
    width, height = w//step, h//step
    reduced = roi.resize((width, height), Image.Resampling.BOX)
    _, saturation, value = reduced.convert("HSV").split()
    mask = ImageChops.darker(saturation.point(lambda v: 255 if v > 90 else 0),
                             value.point(lambda v: 255 if v > 75 else 0))
    # A zero border keeps 4-connected expansion inside each scan line.
    padded = Image.new("L", (width+2, height+2))
    padded.paste(mask, (1, 1))
    bits = bytearray(padded.tobytes())
    stride = width+2
    found = []
    for seed, marked in enumerate(bits):
        if not marked:
            continue
        bits[seed] = 0
        stack = [seed]
        x0, y0, x1, y1, area = width, height, 0, 0, 0
        while stack:
            p = stack.pop()
            y, x = divmod(p, stride)
            x0, y0 = min(x0, x-1), min(y0, y-1)
            x1, y1 = max(x1, x), max(y1, y)
            area += 1
            for q in (p-1, p+1, p-stride, p+stride):
                if bits[q]:
                    bits[q] = 0
                    stack.append(q)
        if min(x1-x0, y1-y0)*step < 8 or area < 0.65*(x1-x0)*(y1-y0) or area > width*height*0.65:
            continue
        bounds = (x_offset + round(x0*w/width), y_offset + round(y0*h/height),
                  x_offset + round(x1*w/width), y_offset + round(y1*h/height))
        found.append((area, bounds))
    return [box for _, box in sorted(found, reverse=True)[:10]]


def matching_icons(screen: Image.Image, roi: Image.Image) -> list[tuple[int, int]]:
    """Search exact RGB templates. Results are centers, never guesses about the UI's meaning."""
    w, h = roi.size
    if not (6 <= w <= 160 and 6 <= h <= 90):
        return []
    gray = roi.convert("L")
    # Use a high-contrast scanline as a fast prefilter, then verify every RGB pixel.
    spread = []
    for y in range(h):
        lo, hi = gray.crop((0, y, w, y+1)).getextrema()
        spread.append(hi-lo)
    if max(spread) < 40:
        return []
    anchor = spread.index(max(spread))
    needle = roi.crop((0, anchor, w, anchor+1)).tobytes()
    source, sample = screen.tobytes(), roi.tobytes()
    start = 0
    centers = []
    for _ in range(384):
        pos = source.find(needle, start)
        if pos < 0:
            break
        start = pos+1
        if pos % 3:
            continue
        row, x = divmod(pos//3, screen.width)
        y = row-anchor
        if y < 0 or y+h > screen.height or x+w > screen.width:
            continue
        if screen.crop((x, y, x+w, y+h)).tobytes() == sample:
            centers.append((x+w//2, y+h//2))
            if len(centers) == 24:
                break
    return centers
