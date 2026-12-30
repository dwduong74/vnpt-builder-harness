"""Compare the three desktop observation modes on the same synthetic frames, with no API or Docker."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import time
from collections import Counter

from PIL import Image, ImageDraw

from vnpt_harness.tools.remote_tools import RemoteUnifiedGuiTool


def frames():
    images = []
    for n in [0, 0, 1, 2, 2, 3, 4, 4]:
        img = Image.new("RGB", (1280, 800), "white" if n < 3 else "#EEEEFF")
        draw = ImageDraw.Draw(img)
        for i in range(1, 13):
            top = i*56
            draw.line((0, top, 1279, top), "#aaaaaa")
            draw.text((80, top+12), "item "+str(i), "#212121")
            draw.rectangle((850, top+10, 960, top+34), "#559955" if i <= n else "#c8c8d5")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        images.append(base64.b64encode(buf.getvalue()).decode("ascii"))
    return images


class FakeDesktop(RemoteUnifiedGuiTool):
    def __init__(self, images, local):
        super().__init__(None, mode="x11_99", local_only=local)
        self.frames = iter(images)

    async def _run_container_actions(self, actions, *, capture_screenshot, timeout_sec):
        assert capture_screenshot and not actions
        return {"image_b64": next(self.frames)}


async def benchmark():
    images = frames()
    for mode in ("full", "auto", "local"):
        gui = FakeDesktop(images, mode == "local")
        # Attempt an explicit full frame even in local mode to test the hard block.
        request = {"action": "screenshot", "observation": "auto" if mode == "auto" else "full"}
        start = time.perf_counter()
        results = [await gui.execute(request) for _ in images]
        elapsed = time.perf_counter() - start
        assert not any(r.is_error for r in results)
        attachments = [i for r in results for i in r.images]
        assert mode != "local" or not attachments
        print(json.dumps({
            "mode": mode, "frames": len(images), "attachments": len(attachments),
            "pixels": sum(i.width*i.height for i in attachments),
            "views": Counter(r.metadata["gui_view"] for r in results), "elapsed_ms": round(elapsed*1000),
        }))
        await gui.close()


if __name__ == "__main__":
    asyncio.run(benchmark())
