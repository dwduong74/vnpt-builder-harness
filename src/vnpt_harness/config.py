"""Configuration loading for VNPT Builder Harness."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from vnpt_harness.types import ModelTier


def parse_optional_positive_int(env_name: str) -> int | None:
    """Parse an optional positive integer environment variable (unset/empty/<=0 -> None)."""
    raw = (os.getenv(env_name) or "").strip()
    if not raw:
        return None
    try:
        val = int(raw)
    except ValueError:
        return None
    return val if val > 0 else None


@dataclass(slots=True)
class HarnessConfig:
    """All runtime configuration values with Track 2 safe defaults."""

    base_url: str
    api_key: str
    model_flash: str
    model_swift: str
    model_pro: str

    # Context limits matching V Swift/V Pro (64K) and V Flash (128K)
    orchestrator_context_window: int = 64_000
    reader_context_window: int = 128_000
    compaction_trigger_ratio: float = 0.75   # 48K on 64K window
    compaction_target_ratio: float = 0.44    # ~28K after compaction
    compaction_trigger_tokens: int | None = None
    compaction_target_tokens: int | None = None

    # Determinism & output caps
    temperature: float = 0.0
    max_response_tokens: int = 8192
    max_images_in_context: int = 2
    max_turns: int = 45
    gateway_stream: bool = False              # BTC API v1.2 default stream=False
    swift_enable_thinking: bool = True
    default_orchestrator_tier: str = "swift"  # "swift" | "pro"
    pro_routine_effort: str = "off"           # VNPT V Pro routine turns: "off"|"none"|"" disables reasoning (API v1.2 Sec 3.3)
    pro_deep_effort: str = "medium"           # Used on Turn 1, stuck/error recovery, high-stakes vision
    critic_reasoning_effort: str = "off"      # Stage B Critic reasoning effort ("off"|"low"|"medium")

    # Hard 10-minute task budget (Track 2 limit = 600s)
    task_timeout_seconds: float = 600.0
    warn_at_seconds: float = 450.0     # 7m30s: nudge convergence
    wrapup_at_seconds: float = 525.0   # 8m45s: force saving final output

    # Shell & tool guards
    bash_default_timeout_sec: float = 45.0
    bash_max_output_chars: int = 8_000
    max_image_dim: int = 1280
    image_jpeg_quality: int = 80

    # Tool & Verifier enablement
    enable_browser_tool: bool = True
    browser_headless: bool = True
    enable_desktop_mcp: str = "auto"  # "auto" | "true" | "false"
    computer_use_linux_bin: str = "computer-use-linux"
    enable_critic: bool = True
    max_critic_cycles: int = 2

    # Working directory & logging
    cwd: Path = Path(".")
    log_dir: Path = Path("/tmp/vnpt_harness_logs")

    def model_for_tier(self, tier: ModelTier) -> str:
        if tier == ModelTier.FLASH:
            return self.model_flash
        if tier == ModelTier.PRO:
            return self.model_pro
        return self.model_swift

    @classmethod
    def from_env(
        cls,
        *,
        cwd: str | Path | None = None,
        env_file: str | Path | None = None,
    ) -> HarnessConfig:
        if env_file:
            load_dotenv(env_file, override=False)
        else:
            load_dotenv(override=False)

        resolved_cwd = Path(cwd).resolve() if cwd else Path.cwd().resolve()
        default_log = resolved_cwd / ".harness_logs" if os.name == "nt" else Path("/tmp/vnpt_harness_logs")
        raw_pro_routine = os.getenv("VNPT_PRO_ROUTINE_EFFORT")
        if raw_pro_routine is None:
            raw_pro_routine = os.getenv("PRO_ROUTINE_EFFORT", "off")

        return cls(
            base_url=os.getenv(
                "LLM_BASE_URL",
                "https://generativelanguage.googleapis.com/v1beta/openai/",
            ),
            api_key=os.getenv("LLM_API_KEY") or os.getenv("GEMINI_API_KEY", ""),
            model_flash=os.getenv("MODEL_FLASH", "gemini-3.5-flash-lite"),
            model_swift=os.getenv("MODEL_SWIFT", "gemini-3.8-flash"),
            model_pro=os.getenv("MODEL_PRO", "gemini-4-carbon"),
            orchestrator_context_window=int(os.getenv("ORCHESTRATOR_CONTEXT_WINDOW", "64000")),
            reader_context_window=int(os.getenv("READER_CONTEXT_WINDOW", "128000")),
            compaction_trigger_tokens=parse_optional_positive_int("VNPT_COMPACTION_TRIGGER_TOKENS"),
            compaction_target_tokens=parse_optional_positive_int("VNPT_COMPACTION_TARGET_TOKENS"),
            temperature=float(os.getenv("TEMPERATURE", "0.0")),
            max_response_tokens=int(os.getenv("MAX_RESPONSE_TOKENS", "8192")),
            max_images_in_context=int(os.getenv("MAX_IMAGES_IN_CONTEXT", "2")),
            max_turns=int(os.getenv("MAX_TURNS", "45")),
            gateway_stream=os.getenv("VNPT_GATEWAY_STREAM", "false").strip().lower() == "true",
            swift_enable_thinking=os.getenv("SWIFT_ENABLE_THINKING", "true").lower() == "true",
            default_orchestrator_tier=os.getenv("DEFAULT_ORCHESTRATOR_TIER", "swift").lower(),
            pro_routine_effort=raw_pro_routine.strip().lower(),
            pro_deep_effort=os.getenv("PRO_DEEP_EFFORT", "medium").strip().lower(),
            critic_reasoning_effort=os.getenv("VNPT_CRITIC_REASONING_EFFORT", "off").strip().lower(),
            task_timeout_seconds=float(os.getenv("TASK_TIMEOUT_SECONDS", "600")),
            warn_at_seconds=float(os.getenv("WARN_AT_SECONDS", "450")),
            wrapup_at_seconds=float(os.getenv("WRAPUP_AT_SECONDS", "525")),
            bash_default_timeout_sec=float(os.getenv("BASH_DEFAULT_TIMEOUT_SEC", "45")),
            bash_max_output_chars=int(os.getenv("BASH_MAX_OUTPUT_CHARS", "8000")),
            enable_browser_tool=os.getenv("ENABLE_BROWSER_TOOL", "true").lower() == "true",
            browser_headless=os.getenv("BROWSER_HEADLESS", "true").lower() == "true",
            enable_desktop_mcp=os.getenv("ENABLE_DESKTOP_MCP", "auto").lower(),
            computer_use_linux_bin=os.getenv("COMPUTER_USE_LINUX_BIN", "computer-use-linux"),
            enable_critic=os.getenv("ENABLE_CRITIC", "true").lower() == "true",
            max_critic_cycles=int(os.getenv("MAX_CRITIC_CYCLES", "2")),
            cwd=resolved_cwd,
            log_dir=Path(os.getenv("HARNESS_LOG_DIR", str(default_log))),
        )
