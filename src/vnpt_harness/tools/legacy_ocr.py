"""Optional, local lab only. No downloads, autodetection or neural fallback."""
from __future__ import annotations

import hashlib
import io
import json
import sys
from pathlib import Path

VIE_SHA256 = "cef5e63747c86e21bcbbd30bb683a1b104f98293b74b2a89174870d5bb4441c9"


def recognize(directory: Path, raw: bytes, layout: str) -> dict:
    from PIL import Image

    data = directory / "vie.traineddata"
    if data.is_symlink() or data.stat().st_size != 6096118 or hashlib.sha256(data.read_bytes()).hexdigest() != VIE_SHA256:
        raise ValueError("Expected the Vietnamese legacy-only data from Tesseract 3.04.00")
    import tesserocr

    psm = {"block": tesserocr.PSM.SINGLE_BLOCK, "auto": tesserocr.PSM.AUTO, "line": tesserocr.PSM.SINGLE_LINE}[layout]
    with Image.open(io.BytesIO(raw)) as img, tesserocr.PyTessBaseAPI(
        path=str(directory.resolve()), lang="vie", oem=tesserocr.OEM.TESSERACT_ONLY, psm=psm
    ) as engine:
        if engine.GetLoadedLanguages() != ["vie"]:
            raise ValueError("Unexpected language data")
        engine.SetImage(img)
        text = engine.GetUTF8Text().strip()
        return {"engine": "Tesseract Legacy vie OEM 0", "text": text[:5000], "requires_visual_check": True,
                "truncated": len(text) > 5000, "confidence": engine.MeanTextConf()}


if __name__ == "__main__":
    print(json.dumps(recognize(Path(sys.argv[1]), sys.stdin.buffer.read(), sys.argv[2])))
