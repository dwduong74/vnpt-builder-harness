"""Turn-0 deterministic Environment Probe (zero LLM tokens).

Inspects the container/workspace in < 1s to detect:
- Working directory files & /app/output status
- X11 / Wayland GUI availability (decides whether to load computer-use-linux MCP)
- Listening localhost web servers (hints that a local Web App task is present)
- Available CLI tools (python3, chromium, computer-use-linux, xdotool, libreoffice)
"""

from __future__ import annotations

import os
import platform
import shutil
import socket
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(slots=True)
class EnvironmentInfo:
    os_name: str
    cwd: str
    has_display: bool
    display_value: str
    has_computer_use_linux: bool
    has_chromium: bool
    output_dir_exists: bool
    output_dir_path: str
    top_level_files: list[str] = field(default_factory=list)
    listening_ports: list[int] = field(default_factory=list)
    available_tools: list[str] = field(default_factory=list)

    def to_prompt_block(self) -> str:
        lines = [
            "[THÔNG TIN MÔI TRƯỜNG TỰ ĐỘNG - TURN 0]",
            f"- Hệ điều hành: {self.os_name} | Thư mục làm việc: {self.cwd}",
            f"- Thư mục đầu ra: {self.output_dir_path} ({'đã tồn tại' if self.output_dir_exists else 'chưa tồn tại'})",
            f"- Giao diện đồ họa (DISPLAY): {'CÓ (' + self.display_value + ')' if self.has_display else 'KHÔNG (headless)'}",
            f"- Web App cục bộ đang lắng nghe (localhost ports): {self.listening_ports if self.listening_ports else 'không phát hiện trên các cổng phổ biến'}",
            f"- Công cụ hệ thống sẵn có: {', '.join(self.available_tools) if self.available_tools else 'cơ bản'}",
        ]
        if self.top_level_files:
            preview = ", ".join(self.top_level_files[:40])
            suffix = f" ... (+{len(self.top_level_files) - 40} mục)" if len(self.top_level_files) > 40 else ""
            lines.append(f"- Tệp trong {self.cwd}: {preview}{suffix}")
        return "\n".join(lines)


def _scan_common_localhost_ports(ports: tuple[int, ...]) -> list[int]:
    found: list[int] = []
    for port in ports:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.05)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                found.append(port)
    return found


def probe_environment(
    cwd: Path,
    computer_use_linux_bin: str = "computer-use-linux",
) -> EnvironmentInfo:
    display_val = os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY") or ""
    has_display = bool(display_val.strip())

    has_cul = shutil.which(computer_use_linux_bin) is not None
    chromium_bins = ("chromium", "chromium-browser", "google-chrome", "chrome")
    has_chromium = any(shutil.which(b) is not None for b in chromium_bins)

    candidates = (
        "python3",
        "python",
        "jq",
        "curl",
        "ffmpeg",
        "libreoffice",
        "pdftotext",
        "xdotool",
        "scrot",
        computer_use_linux_bin,
    )
    available = [c for c in candidates if shutil.which(c) is not None]

    # Prefer /app/output on Linux containers when /app exists
    if os.name != "nt" and Path("/app").exists():
        out_path = Path("/app/output")
    else:
        out_path = cwd / "output"

    top_files: list[str] = []
    try:
        for entry in sorted(cwd.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if entry.name.startswith("."):
                continue
            label = f"{entry.name}/" if entry.is_dir() else entry.name
            top_files.append(label)
    except OSError:
        pass

    common_ports = (80, 3000, 3001, 4000, 5000, 5173, 7860, 8000, 8080, 8081, 8501, 8888, 9000)
    open_ports = _scan_common_localhost_ports(common_ports)

    return EnvironmentInfo(
        os_name=platform.system(),
        cwd=str(cwd),
        has_display=has_display,
        display_value=display_val,
        has_computer_use_linux=has_cul,
        has_chromium=has_chromium,
        output_dir_exists=out_path.exists(),
        output_dir_path=str(out_path),
        top_level_files=top_files,
        listening_ports=open_ports,
        available_tools=available,
    )
