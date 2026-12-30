"""CPU-only analysis of a task's raw desktop. No OCR, network, or disk cache."""
from __future__ import annotations

import base64
import io
from dataclasses import dataclass
from itertools import groupby

from PIL import Image, ImageChops

from vnpt_harness.tools.gui_patterns import color_blocks, matching_icons, row_centers
from vnpt_harness.types import ImageAttachment

Box = tuple[int, int, int, int]


def valid_box(box, width: int, height: int) -> bool:
    return (
        isinstance(box, (list, tuple)) and len(box) == 4 and all(type(v) is int for v in box)
        and 0 <= box[0] < box[2] <= width and 0 <= box[1] < box[3] <= height
    )


def _bands(gray: Image.Image, *, horizontal: bool, offset: int) -> list[int]:
    """Project edge coverage along each line. Only long, thin edges are candidates."""
    if not horizontal:
        gray = gray.transpose(Image.Transpose.TRANSPOSE)
    w, h = gray.size
    if h < 2 or w < 24:
        return []
    edges = ImageChops.difference(gray.crop((0, 0, w, h-1)), gray.crop((0, 1, w, h)))
    mask = edges.point(lambda v: 255 if v >= 20 else 0)
    coverage = mask.resize((1, h-1), Image.Resampling.BOX).tobytes()
    hits = [y+1 for y, strength in enumerate(coverage) if strength >= 140]
    groups = groupby(enumerate(hits), lambda p: p[1]-p[0])
    return [offset + group[0][1] for _, g in groups if len(group := list(g)) <= 5][:48]


@dataclass(slots=True)
class Frame:
    png: bytes
    rgb: Image.Image
    change: Box | None
    comparable: bool

    @classmethod
    def read(cls, png: bytes, previous: Frame | None = None) -> Frame:
        with Image.open(io.BytesIO(png)) as src:
            if src.width * src.height > 8_000_000:
                raise ValueError("oversize GUI frame")
            rgb = src.convert("RGB")
        same_size = previous is not None and previous.rgb.size == rgb.size
        # Compare all channels, before annotation. Even a single new digit matters.
        change = ImageChops.difference(rgb, previous.rgb).getbbox() if same_size else None
        return cls(png, rgb, change, same_size)

    @property
    def unchanged(self) -> bool:
        return self.comparable and self.change is None

    @property
    def pixels(self) -> int:
        return self.rgb.width * self.rgb.height

    def view(self, mode: str, anchored: bool) -> tuple[str, Box | None]:
        if mode == "local":
            return "local", None
        if mode == "full" or not anchored or not self.comparable:
            return "full", None
        if self.unchanged:
            return "unchanged", None
        x, y, r, b = self.change
        # Keep nearby labels and controls. Avoid a context-free patch for a single tick.
        left, top = max(0, x-144), max(0, y-76)
        right, bottom = min(self.rgb.width, r+144), min(self.rgb.height, b+76)
        if (right-left)*(bottom-top) <= self.pixels * 0.60:
            return "delta", (left, top, right, bottom)
        return "full", None

    def delta_image(self, box: Box) -> ImageAttachment:
        """Lossless, 1:1 crop. The grid and click marker must not cover the changed field."""
        if not valid_box(box, *self.rgb.size):
            raise ValueError("invalid delta region")
        crop = self.rgb.crop(box)
        buf = io.BytesIO()
        crop.save(buf, format="PNG", compress_level=3)
        return ImageAttachment(data_b64=base64.b64encode(buf.getvalue()).decode("ascii"),
                               mime_type="image/png", label="gui_delta_" + "_".join(map(str, box)),
                               width=crop.width, height=crop.height)

    def layout(self, box: Box | None, previous: Frame | None) -> dict:
        w, h = self.rgb.size
        box = box or (0, 0, w, h)
        if not valid_box(box, w, h):
            raise ValueError("invalid GUI region")
        roi = self.rgb.crop(box)
        gray = roi.convert("L")
        colors = roi.resize((min(96, roi.width), min(96, roi.height)), Image.Resampling.NEAREST)
        swatches = sorted(colors.getcolors(96*96), reverse=True)[:3]
        info = {
            "width": w, "height": h, "region": box, "changed_bbox": self.change,
            "comparable": self.comparable,
            "separator_candidates": _bands(gray, horizontal=True, offset=box[1]),
            "column_candidates": _bands(gray, horizontal=False, offset=box[0]),
            "row_center_candidates": row_centers(roi, box[1]),
            "color_blocks": color_blocks(roi, box[0], box[1]),
            "matching_icon_centers": matching_icons(self.rgb, roi),
            "center_rgb": roi.getpixel((roi.width//2, roi.height//2)),
            "top_rgb": [color for _, color in swatches],
        }
        if self.comparable and previous is not None:
            diff = ImageChops.difference(roi, previous.rgb.crop(box))
            r, g, b = diff.split()
            info["changed_pixels"] = roi.width * roi.height - ImageChops.lighter(ImageChops.lighter(r, g), b).histogram()[0]
        return info
