"""Tier-3 Local Browser CDP/Playwright Persistent Python REPL Tool.

Inspired by browser-use v1.0's `browser_exec` + accessibility-tree-first design,
but engineered cleanly with ZERO cloud calls, ZERO telemetry, ZERO auto-login,
and ZERO hidden LLM/judge requests — 100% compliant with VNPT AI Track 2 rules.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import traceback
from pathlib import Path
from typing import Any

from vnpt_harness.tools.image_utils import encode_image_bytes
from vnpt_harness.tools.registry import BaseTool
from vnpt_harness.types import ImageAttachment, ToolResult, ToolSpec

logger = logging.getLogger(__name__)


_AX_SNAPSHOT_JS = """() => {
  const INTERACTIVE = 'a, button, input, textarea, select, [role="button"], [role="link"], [role="tab"], [role="checkbox"], [role="radio"], [role="combobox"], [role="menuitem"], [contenteditable="true"]';
  const els = Array.from(document.querySelectorAll(INTERACTIVE));
  const items = [];
  let nextId = 1;
  for (const el of els) {
    const rect = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    if (rect.width < 2 || rect.height < 2 || style.visibility === 'hidden' || style.display === 'none') {
      continue;
    }
    const id = nextId++;
    el.setAttribute('data-vh-id', String(id));
    const tag = el.tagName.toLowerCase();
    const type = el.getAttribute('type') || '';
    const role = el.getAttribute('role') || '';
    const label = (
      el.getAttribute('aria-label') ||
      el.getAttribute('placeholder') ||
      el.getAttribute('name') ||
      el.innerText ||
      el.value ||
      ''
    ).replace(/\\s+/g, ' ').trim().slice(0, 80);
    const val = (tag === 'input' || tag === 'textarea' || tag === 'select') ? String(el.value || '').slice(0, 60) : '';
    const checked = (type === 'checkbox' || type === 'radio') ? ` checked=${Boolean(el.checked)}` : '';
    items.push(`[${id}] <${tag}${type ? ' type=' + type : ''}${role ? ' role=' + role : ''}> "${label}"${val ? ' val="' + val + '"' : ''}${checked}`);
    if (items.length >= 160) break;
  }
  const bodyText = (document.body ? document.body.innerText : '').replace(/\\s+\\n/g, '\\n').trim().slice(0, 3500);
  return {
    url: window.location.href,
    title: document.title,
    elements: items,
    text_preview: bodyText,
  };
}"""


class LocalBrowserReplTool(BaseTool):
    """Persistent async Python REPL driving a local Chromium instance via Playwright."""

    def __init__(
        self,
        cwd: Path,
        *,
        headless: bool = True,
        max_image_dim: int = 1280,
        jpeg_quality: int = 80,
        max_output_chars: int = 8_000,
    ) -> None:
        self._cwd = cwd
        self._headless = headless
        self._max_image_dim = max_image_dim
        self._jpeg_quality = jpeg_quality
        self._max_output_chars = max_output_chars
        self._downloads_dir = cwd / ".browser_downloads"

        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._downloads: list[str] = []
        self._pending_images: list[ImageAttachment] = []
        self._ns: dict[str, Any] = {}
        self._initialized = False

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="browser_exec",
            description=(
                "Chạy mã Python (async/await) trong một phiên trình duyệt Chromium cục bộ liên tục "
                "(hoàn toàn offline/local, không telemetry). Biến và hàm có sẵn: "
                "`page`, `goto(url)`, `snapshot()` (trả về URL, tiêu đề, danh sách phần tử tương tác đánh số `[id]` và text trang), "
                "`click_id(id)`, `fill_id(id, text)`, `select_id(id, value)`, `press(key)`, "
                "`upload_file(selector, path)`, `js(expr)`, `wait_idle()`, `screenshot()` (gửi ảnh cho Vision), "
                "`get_downloads()`. Luôn ưu tiên `snapshot()` + `click_id`/`fill_id` trước khi chụp ảnh."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": (
                            "Đoạn mã Python có thể dùng `await` ở top-level, ví dụ:\n"
                            "await goto('http://localhost:8000')\nprint(await snapshot())"
                        ),
                    }
                },
                "required": ["code"],
            },
        )

    async def _ensure_browser(self) -> None:
        if self._initialized:
            return
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise RuntimeError(
                "Playwright chưa được cài đặt. Cài bằng `pip install playwright && playwright install chromium`."
            ) from exc

        self._downloads_dir.mkdir(parents=True, exist_ok=True)
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(
            headless=self._headless,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
            ],
        )
        self._context = await self._browser.new_context(
            accept_downloads=True,
            viewport={"width": 1280, "height": 800},
            locale="vi-VN",
        )
        self._page = await self._context.new_page()
        self._page.set_default_timeout(15_000)

        def _on_download(download: Any) -> None:
            async def _save() -> None:
                dest = self._downloads_dir / download.suggested_filename
                await download.save_as(str(dest))
                self._downloads.append(str(dest))

            asyncio.create_task(_save())

        self._page.on("download", _on_download)
        self._ns = self._build_namespace()
        self._initialized = True

    def _build_namespace(self) -> dict[str, Any]:
        async def goto(url: str, wait_until: str = "domcontentloaded") -> str:
            await self._page.goto(url, wait_until=wait_until, timeout=25_000)
            with contextlib.suppress(Exception):
                await self._page.wait_for_load_state("networkidle", timeout=4_000)
            return f"Navigated to {self._page.url} | Title: {await self._page.title()}"

        async def snapshot() -> str:
            data = await self._page.evaluate(_AX_SNAPSHOT_JS)
            lines = [
                f"URL: {data['url']}",
                f"Title: {data['title']}",
                f"Interactive Elements ({len(data['elements'])}):",
                *data["elements"],
                "\nVisible Text Preview:",
                data["text_preview"],
            ]
            return "\n".join(lines)

        async def click_id(el_id: int) -> str:
            loc = self._page.locator(f'[data-vh-id="{el_id}"]').first
            await loc.click(timeout=10_000)
            with contextlib.suppress(Exception):
                await self._page.wait_for_load_state("networkidle", timeout=3_000)
            return f"Clicked [{el_id}]. Current URL: {self._page.url}"

        async def fill_id(el_id: int, value: str) -> str:
            loc = self._page.locator(f'[data-vh-id="{el_id}"]').first
            await loc.fill(str(value), timeout=10_000)
            return f"Filled [{el_id}] with {len(str(value))} chars."

        async def select_id(el_id: int, value: str) -> str:
            loc = self._page.locator(f'[data-vh-id="{el_id}"]').first
            await loc.select_option(value, timeout=10_000)
            return f"Selected `{value}` on [{el_id}]."

        async def press(key: str) -> str:
            await self._page.keyboard.press(key)
            return f"Pressed `{key}`."

        async def upload_file(selector: str, path: str) -> str:
            p = Path(path)
            resolved = p if p.is_absolute() else (self._cwd / p)
            await self._page.set_input_files(selector, str(resolved))
            return f"Uploaded `{resolved}` to `{selector}`."

        async def js(expression: str) -> Any:
            return await self._page.evaluate(expression)

        async def wait_idle(ms: int = 1500) -> None:
            with contextlib.suppress(Exception):
                await self._page.wait_for_load_state("networkidle", timeout=ms)
            await self._page.wait_for_timeout(min(ms, 2000))

        async def screenshot(full_page: bool = False) -> str:
            raw = await self._page.screenshot(full_page=full_page, type="png")
            att = encode_image_bytes(
                raw,
                label="browser_screenshot",
                max_dim=self._max_image_dim,
                jpeg_quality=self._jpeg_quality,
            )
            self._pending_images.append(att)
            return f"Captured screenshot ({att.width}x{att.height})."

        def get_downloads() -> list[str]:
            return list(self._downloads)

        return {
            "page": self._page,
            "context": self._context,
            "goto": goto,
            "snapshot": snapshot,
            "click_id": click_id,
            "fill_id": fill_id,
            "select_id": select_id,
            "press": press,
            "upload_file": upload_file,
            "js": js,
            "wait_idle": wait_idle,
            "screenshot": screenshot,
            "get_downloads": get_downloads,
            "asyncio": asyncio,
            "Path": Path,
        }

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        code = str(args.get("code", "")).strip()
        if not code:
            return ToolResult(content="Thiếu tham số `code`.", is_error=True)

        try:
            await self._ensure_browser()
        except Exception as exc:
            return ToolResult(content=f"Không thể khởi tạo Chromium cục bộ: {exc}", is_error=True)

        self._pending_images.clear()
        stdout_buf = io.StringIO()

        # Wrap user code inside an async function so top-level `await` works cleanly
        indented = "\n".join(f"    {line}" for line in code.splitlines())
        wrapper_src = f"async def __vh_cell__():\n{indented}\n"

        try:
            exec(compile(wrapper_src, "<browser_exec>", "exec"), self._ns)
            with contextlib.redirect_stdout(stdout_buf):
                ret = await asyncio.wait_for(self._ns["__vh_cell__"](), timeout=timeout_seconds)
        except TimeoutError:
            return ToolResult(
                content=f"`browser_exec` quá thời gian ({timeout_seconds:.0f}s).",
                is_error=True,
                images=list(self._pending_images),
            )
        except Exception:
            tb = traceback.format_exc(limit=6)
            out = stdout_buf.getvalue()
            combined = f"{out}\n{tb}".strip()
            return ToolResult(
                content=combined[: self._max_output_chars],
                is_error=True,
                images=list(self._pending_images),
            )

        out = stdout_buf.getvalue()
        if ret is not None:
            out = f"{out}\n{ret}".strip() if out else str(ret)
        if not out:
            out = f"(Hoàn tất. URL hiện tại: {self._page.url})"

        if len(out) > self._max_output_chars:
            out = out[: self._max_output_chars] + "\n[... cắt bớt output browser_exec ...]"

        return ToolResult(content=out, images=list(self._pending_images))

    async def close(self) -> None:
        self._initialized = False
        for obj in (self._context, self._browser):
            if obj is not None:
                with contextlib.suppress(Exception):
                    await obj.close()
        if self._pw is not None:
            with contextlib.suppress(Exception):
                await self._pw.stop()
        self._page = None
        self._context = None
        self._browser = None
        self._pw = None
