"""Locate classic beveled scrollbars and build a contact sheet from visible GUI crops."""
from __future__ import annotations

import base64
import io
from dataclasses import dataclass
from statistics import median

from PIL import Image, ImageDraw

from vnpt_harness.types import ImageAttachment


@dataclass(frozen=True, slots=True)
class Scrollbar:
    axis: str
    fixed: int
    lo: int
    hi: int
    thumb: int

    def drag(self, end: bool):
        dst = self.hi if end else self.lo
        if self.axis == "x":
            return dict(type="drag", x=self.thumb, y=self.fixed, to_x=dst, to_y=self.fixed)
        return dict(type="drag", x=self.fixed, y=self.thumb, to_x=self.fixed, to_y=dst)


def classic_scrollbar(image, box, axis):
    """A candidate needs two bevel edges and a contiguous thumb distinct from its track."""
    gray = image.convert("L")
    left, top, right, bottom = box
    if axis == "y":
        gray = gray.transpose(Image.Transpose.TRANSPOSE)
        left, top, right, bottom = top, left, bottom, right
    lo, hi = left+15, right-16
    if hi-lo < 65 or bottom-top < 45:
        return None
    r0, r1 = max(top+8, bottom-29), min(gray.height-1, bottom+22)
    sample = gray.crop((lo, r0, hi+1, r1+1))
    spans = [sample.crop((0, y, sample.width, y+1)).tobytes() for y in range(sample.height)]
    mid = [median(row) for row in spans]
    edges = [i for i in range(len(mid)-1) if 65 <= mid[i] <= 165 and mid[i+1] >= 230
             and sum(a < 180 and b > 218 for a, b in zip(spans[i], spans[i+1], strict=True)) >= sample.width*.50]
    candidates = []
    for start in edges:
        for stop in edges:
            if not 8 <= stop-start <= 17:
                continue
            center_y = (start+stop)//2
            levels = spans[center_y]
            dark, bright = sorted(levels)[sample.width//10], sorted(levels)[9*sample.width//10]
            if not (110 <= dark < bright <= 240 and bright-dark >= 19):
                continue
            threshold = (dark+bright)/2
            # Median across neighbors keeps a fine bevel or one dark pixel from splitting the thumb.
            live = [i for i in range(3, len(levels)-3) if median(levels[i-2:i+3]) > threshold]
            runs = []
            for i in live:
                if not runs or i-runs[-1][-1] > 5:
                    runs.append([i])
                else:
                    runs[-1].append(i)
            possible = [run for run in runs if len(run) >= 24]
            if len(possible) != 1:
                continue
            thumb_run = possible[0]
            fixed = center_y+r0
            thumb = lo + (thumb_run[0]+thumb_run[-1])//2
            candidates.append((abs(bottom-fixed), Scrollbar(axis, fixed, lo+1, hi-1, thumb)))
    return min(candidates, key=lambda item: item[0])[1] if candidates else None


def panel_sheet(panels):
    """Four views maximum, with overlap retained and no resampling unless an edge exceeds 1600 px."""
    w, h = panels[0][1].size
    cols = 1 if len(panels) == 1 else 2
    rows = (len(panels)+cols-1)//cols
    sheet = Image.new("RGB", (w*cols, (h+18)*rows), "#fafafa")
    draw = ImageDraw.Draw(sheet)
    for i, (label, pic) in enumerate(panels):
        x, y = i % cols*w, i//cols*(h+18)
        draw.text((x+4, y+2), label, fill="#141414")
        sheet.paste(pic, (x, y+18))
    if max(sheet.size) > 1600:
        sheet.thumbnail((1600,1600), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    sheet.save(buf, format="JPEG", quality=92, optimize=True)
    return ImageAttachment(base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg",
                           "gui_panel", sheet.width, sheet.height)
