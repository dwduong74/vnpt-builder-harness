"""Pillow-based GUI coordinate grid overlay and clean zoom crop helpers (0% external ML).

Designed specifically for Track 2 GUI environments:
- `track2-gui-desktop` (1280x720 via HTTP `gui.local:8000`)
- `track2-gui-service` (1280x800 via X11 `DISPLAY=:99`)

Key design principles:
1. Preserve 1:1 native pixel resolution on annotated screenshots so `(x, y)` coordinates
   read by the Vision model map with 0px rounding error to real desktop clicks.
2. Draw subtle 50px minor ticks and 100px major grid lines with edge ruler pills.
3. Highlight the previous click coordinate with a crisp red crosshair reticle so the
   agent gets immediate closed-loop visual feedback if a click missed by a few pixels.
4. Provide `crop_zoom_region` WITHOUT grid lines so Vision can read fine details
   (red stamps, handwritten signatures, small Vietnamese invoice amounts).
"""

from __future__ import annotations

import base64
import io

from PIL import Image, ImageDraw, ImageFont

from vnpt_harness.types import ImageAttachment


def annotate_gui_screenshot(
    png_bytes: bytes,
    *,
    last_xy: tuple[int, int] | None = None,
    label: str = "desktop_grid",
    grid_step: int = 100,
    jpeg_quality: int = 85,
) -> ImageAttachment:
    """Overlay a 1:1 pixel coordinate grid and optional red crosshair on a GUI screenshot."""
    with Image.open(io.BytesIO(png_bytes)) as src:
        base = src.convert("RGBA")

    w, h = base.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = ImageFont.load_default()

    minor_step = max(25, grid_step // 2)
    minor_color = (0, 150, 230, 42)
    major_color = (0, 110, 255, 100)
    pill_bg = (15, 20, 30, 175)
    pill_fg = (255, 245, 120, 255)

    # Minor grid lines every 50px
    for x in range(minor_step, w, minor_step):
        if x % grid_step != 0:
            draw.line([(x, 0), (x, h - 1)], fill=minor_color, width=1)
    for y in range(minor_step, h, minor_step):
        if y % grid_step != 0:
            draw.line([(0, y), (w - 1, y)], fill=minor_color, width=1)

    # Major grid lines + ruler pills every 100px
    for x in range(grid_step, w, grid_step):
        draw.line([(x, 0), (x, h - 1)], fill=major_color, width=1)
        txt = str(x)
        tw = len(txt) * 6 + 6
        px = max(1, min(w - tw - 1, x - tw // 2))
        # Top ruler pill
        draw.rectangle([px, 1, px + tw, 13], fill=pill_bg)
        draw.text((px + 3, 2), txt, fill=pill_fg, font=font)
        # Bottom ruler pill
        draw.rectangle([px, h - 14, px + tw, h - 2], fill=pill_bg)
        draw.text((px + 3, h - 13), txt, fill=pill_fg, font=font)

    for y in range(grid_step, h, grid_step):
        draw.line([(0, y), (w - 1, y)], fill=major_color, width=1)
        txt = str(y)
        tw = len(txt) * 6 + 6
        py = max(1, min(h - 14, y - 6))
        # Left ruler pill
        draw.rectangle([1, py, 1 + tw, py + 12], fill=pill_bg)
        draw.text((4, py + 1), txt, fill=pill_fg, font=font)
        # Right ruler pill
        rx = max(1, w - tw - 2)
        draw.rectangle([rx, py, rx + tw, py + 12], fill=pill_bg)
        draw.text((rx + 3, py + 1), txt, fill=pill_fg, font=font)

    # Draw red reticle at previous click/action location
    if last_xy is not None:
        lx = max(0, min(w - 1, int(last_xy[0])))
        ly = max(0, min(h - 1, int(last_xy[1])))
        red = (255, 30, 30, 235)
        white = (255, 255, 255, 230)
        # Outer white halo + red ring
        draw.ellipse([lx - 15, ly - 15, lx + 15, ly + 15], outline=white, width=3)
        draw.ellipse([lx - 14, ly - 14, lx + 14, ly + 14], outline=red, width=2)
        # Crosshair bars
        draw.line([(lx - 22, ly), (lx - 6, ly)], fill=red, width=2)
        draw.line([(lx + 6, ly), (lx + 22, ly)], fill=red, width=2)
        draw.line([(lx, ly - 22), (lx, ly - 6)], fill=red, width=2)
        draw.line([(lx, ly + 6), (lx, ly + 22)], fill=red, width=2)
        # Center dot
        draw.ellipse([lx - 2, ly - 2, lx + 2, ly + 2], fill=red)
        # Coordinate tag
        tag = f"({lx},{ly})"
        tw = len(tag) * 6 + 6
        tx = lx + 18 if lx + 18 + tw < w - 2 else max(2, lx - 18 - tw)
        ty = max(16, min(h - 28, ly - 16))
        draw.rectangle([tx, ty, tx + tw, ty + 13], fill=(180, 15, 15, 215))
        draw.text((tx + 3, ty + 1), tag, fill=(255, 255, 255, 255), font=font)

    composited = Image.alpha_composite(base, overlay).convert("RGB")
    buf = io.BytesIO()
    composited.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
    return ImageAttachment(
        data_b64=base64.b64encode(buf.getvalue()).decode("ascii"),
        mime_type="image/jpeg",
        label=label,
        width=w,
        height=h,
    )


def crop_zoom_region(
    png_bytes: bytes,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    *,
    upscale: float = 1.5,
    max_dim: int = 1280,
    label: str = "zoom_region",
    jpeg_quality: int = 90,
) -> ImageAttachment:
    """Crop a clean (grid-free) rectangle from the raw GUI screenshot and gently upscale it."""
    with Image.open(io.BytesIO(png_bytes)) as src:
        img = src.convert("RGB")

    w, h = img.size
    left = max(0, min(w - 1, int(min(x1, x2))))
    right = max(0, min(w, int(max(x1, x2))))
    top = max(0, min(h - 1, int(min(y1, y2))))
    bottom = max(0, min(h, int(max(y1, y2))))

    if right - left < 16:
        right = min(w, left + 16)
        left = max(0, right - 16)
    if bottom - top < 16:
        bottom = min(h, top + 16)
        top = max(0, bottom - 16)

    cropped = img.crop((left, top, right, bottom))
    cw, ch = cropped.size
    eff_scale = max(1.0, float(upscale))
    if max(cw, ch) * eff_scale > max_dim:
        eff_scale = max_dim / max(cw, ch, 1)
    if abs(eff_scale - 1.0) > 0.05:
        new_size = (max(1, int(round(cw * eff_scale))), max(1, int(round(ch * eff_scale))))
        cropped = cropped.resize(new_size, Image.Resampling.LANCZOS)

    fw, fh = cropped.size
    buf = io.BytesIO()
    cropped.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
    return ImageAttachment(
        data_b64=base64.b64encode(buf.getvalue()).decode("ascii"),
        mime_type="image/jpeg",
        label=f"{label}_{left}_{top}_{right}_{bottom}",
        width=fw,
        height=fh,
    )
