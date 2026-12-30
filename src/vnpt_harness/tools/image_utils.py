"""Pillow image resizing and base64 encoding helpers to minimize vision token usage."""

from __future__ import annotations

import base64
import io
from pathlib import Path

from PIL import Image

from vnpt_harness.types import ImageAttachment


def encode_image_bytes(
    raw_bytes: bytes,
    *,
    label: str = "image",
    max_dim: int = 1280,
    jpeg_quality: int = 80,
    prefer_png: bool = False,
) -> ImageAttachment:
    """Decode raw PNG/JPEG/WebP bytes, downscale to max_dim, and return a compact ImageAttachment."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        orig_w, orig_h = img.size
        scale = min(1.0, max_dim / max(orig_w, orig_h, 1))
        if scale < 1.0:
            new_size = (max(1, int(orig_w * scale)), max(1, int(orig_h * scale)))
            img = img.resize(new_size, Image.Resampling.LANCZOS)

        final_w, final_h = img.size
        buf = io.BytesIO()
        if prefer_png:
            img.save(buf, format="PNG", optimize=True)
            mime = "image/png"
        else:
            if img.mode in ("RGBA", "LA", "P"):
                bg = Image.new("RGB", img.size, (255, 255, 255))
                converted = img.convert("RGBA")
                bg.paste(converted, mask=converted.split()[-1])
                img = bg
            elif img.mode != "RGB":
                img = img.convert("RGB")
            img.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
            mime = "image/jpeg"

    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return ImageAttachment(
        data_b64=encoded,
        mime_type=mime,
        label=label,
        width=final_w,
        height=final_h,
    )


def encode_image_file(
    path: Path,
    *,
    max_dim: int = 1280,
    jpeg_quality: int = 80,
    prefer_png: bool = False,
) -> ImageAttachment:
    return encode_image_bytes(
        path.read_bytes(),
        label=path.name,
        max_dim=max_dim,
        jpeg_quality=jpeg_quality,
        prefer_png=prefer_png,
    )
