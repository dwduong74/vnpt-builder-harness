"""Exercise Harbor document tools directly with a network-isolated Docker task."""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT.parent / "track2-kit" / "kit"
TOOLS = ROOT / "src/vnpt_harness/tools"
sys.path.insert(0, str(ROOT / "src"))

from vnpt_harness.core.task_profiler import prepare  # noqa: E402
from vnpt_harness.core.task_state import TaskState  # noqa: E402
from vnpt_harness.core.workflow_executor import LocalWorkflow  # noqa: E402
from vnpt_harness.tools.offline_documents import register_offline_tools  # noqa: E402
from vnpt_harness.tools.registry import ToolRegistry  # noqa: E402
from vnpt_harness.tools.remote_tools import (  # noqa: E402
    RemoteInspectDocumentTool,
    RemoteVerifyArtifactTool,
    RemoteViewImageTool,  # noqa: E402
)
from vnpt_harness.tools.xlsx_stdlib import write_new_xlsx  # noqa: E402

SAMPLE = "Tổng tiền hóa đơn 123456 đồng"


def docker(*cmd):
    p = subprocess.run(["docker", *cmd], capture_output=True, timeout=45, check=True)
    return p.stdout.decode().strip()


class DockerEnv:
    def __init__(self, cid):
        self.cid = cid

    async def upload_file(self, source_path, target_path):
        docker("cp", str(source_path), self.cid + ":" + target_path)

    async def exec(self, command, timeout_sec):
        proc = subprocess.run(["docker", "exec", self.cid, "sh", "-c", command],
                              capture_output=True, timeout=timeout_sec + 3)
        return SimpleNamespace(return_code=proc.returncode, stdout=proc.stdout.decode(), stderr=proc.stderr.decode())


def fixtures(folder):
    source = KIT / "tasks/public/d5.don-hang-b2b.s0101/environment/files"
    for name in ("quy_che_ban_hang.pdf", "bang_gia.xlsx"):
        shutil.copyfile(source / name, folder / name)
    img = Image.new("RGB", (1500, 166), "white")
    font = ImageFont.truetype("arial.ttf" if sys.platform == "win32" else "DejaVuSans.ttf", 76)
    ImageDraw.Draw(img).text((45, 25), SAMPLE, fill="black", font=font)
    img.save(folder / "sample.png")
    for name, formula in (("good", "=SUM(C2:C3)"), ("bad", "=SUM(C2:C2)")):
        rows = [["SL", "Giá", "Tiền"], [2, 500, "=A2*B2"], [3, 100, "=A3*B3"], ["Tổng", None, formula]]
        write_new_xlsx(folder / (name + ".xlsx"), {"Hàng": rows})


async def check(env, legacy_dir, root):
    await env.upload_file(TOOLS / "xlsx_stdlib.py", "/tmp/vh_xlsx.py")
    registry = ToolRegistry()
    registry.register(RemoteVerifyArtifactTool(env))
    start = time.monotonic()
    state = TaskState(start + 585)
    register_offline_tools(registry, env, readers=(RemoteInspectDocumentTool(env), RemoteViewImageTool(env)),
                           legacy_dir=legacy_dir, state=state)
    registry.register(LocalWorkflow(state, registry, None))
    await prepare(state, "Inspect /app/files", SimpleNamespace(biz_hosts=[], has_session=False, gui_mode=None), start)
    print("profile seconds", state.prep_s, "documents", len(state.memory.summary()))
    assert len(state.memory.summary()) == 5 and state.prep_s <= 15

    async def call(name, args, *, error=False, cached=False):
        start = time.monotonic()
        answer = await registry.execute(name, args)
        print(name, round((time.monotonic()-start)*1000), "ms", "cache", bool(answer.metadata.get("cache_hit")),
              "error", answer.is_error, flush=True)
        assert answer.is_error == error, answer.content[:250]
        assert bool(answer.metadata.get("cache_hit")) == cached
        return answer

    pdf = {"path": "/app/files/quy_che_ban_hang.pdf", "page": 1}
    auto = await call("view_image", {"path": pdf["path"]})
    assert auto.metadata.get("recovered") and auto.images
    table = await call("local_workflow", {"steps": [
        {"id": "a", "tool": "read_table", "args": {"path": "/app/files/bang_gia.xlsx", "sheet": "Sổ giao hàng"}},
    ]})
    assert "rows" in table.content
    crop = {**pdf, "box": [0, 0, 1000, 330]}
    first = await call("doc_crop", crop)
    assert first.images[0].width == 1500
    (ROOT / "build/check-crop.jpg").write_bytes(base64.b64decode(first.images[0].data_b64))
    second = await call("doc_crop", crop, cached=True)
    assert first.images[0].data_b64 == second.images[0].data_b64
    await call("doc_crop", {**pdf, "box": [100, 400, 50, 500]}, error=True)
    if legacy_dir:
        sample = {"path": "/app/files/sample.png", "layout": "line"}
        answer = await call("doc_ocr", sample)
        data = json.loads(answer.content.split("\n", 1)[1])
        print("known text:", SAMPLE, "OCR:", data["text"], "confidence", data["confidence"])
        assert "123456" in data["text"]
        await call("doc_ocr", sample, cached=True)
        result = await call("doc_ocr", {**pdf, "layout": "block"})
        data = json.loads(result.content.split("\n", 1)[1])
        print("PDF OCR chars", len(data["text"]), "confidence", data["confidence"], "title", data["text"][:60])
        assert len(data["text"]) > 80
    req = {"paths": ["/app/files"], "terms": ["giá"]}
    await call("doc_search", req)
    await call("doc_search", req, cached=True)
    (root / "new.txt").write_text("Giá", encoding="utf-8")
    changed = await call("doc_search", req)
    assert "new.txt" in changed.content
    await call("inspect_document", {"path": pdf["path"]})
    await call("inspect_document", {"path": pdf["path"]}, cached=True)
    for name in ("good", "bad"):
        result = await call("verify_artifact", {
            "path": "/app/files/" + name + ".xlsx", "expected_columns": ["SL", "Giá", "Tiền"],
            "excel_checks": [{"sheet": "Hàng", "range": "C2:C3", "total_cell": "C4",
                              "require_formula": True, "expected": 1300}]}, error=name == "bad")
        assert ('"formulas_checked": 3' in result.content and
                ("[VALID]" in result.content if name == "good" else "khác tổng" in result.content))
    await registry.close_all()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--legacy-dir", type=Path)
    args = parser.parse_args()
    image = next(x for x in (KIT / "IMAGES.txt").read_text().splitlines() if "env-base" in x)
    (ROOT / "build").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ROOT / "build") as tmp:
        root = Path(tmp).absolute()
        fixtures(root)
        cid = docker("run", "--rm", "--pull=never", "-d", "--network", "none", "--cpus=1", "--memory=512m",
                     "--mount", f"type=bind,src={root},dst=/app/files,readonly", "--entrypoint", "sleep", image, "180")
        try:
            asyncio.run(check(DockerEnv(cid), args.legacy_dir, root))
            print("PASS")
        finally:
            docker("stop", "-t", "1", cid)


if __name__ == "__main__":
    main()
