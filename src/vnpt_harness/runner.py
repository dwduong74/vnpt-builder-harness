"""High-level task runner wiring probe, 3-tier router, 4-tier tools, MCP, and BuilderAgentLoop."""

from __future__ import annotations

import logging
from pathlib import Path

from vnpt_harness.config import HarnessConfig
from vnpt_harness.core.loop import BuilderAgentLoop, RunReport
from vnpt_harness.core.plan_state import TaskContract, UpdateTaskPlanTool
from vnpt_harness.core.probe import probe_environment
from vnpt_harness.llm.gateway import OpenAIGatewayProvider
from vnpt_harness.llm.router import ThreeTierRouter
from vnpt_harness.prompts import load_builder_system_prompt
from vnpt_harness.tools.artifact_validator import VerifyArtifactTool
from vnpt_harness.tools.browser_repl import LocalBrowserReplTool
from vnpt_harness.tools.docs_and_vision import InspectDocumentTool, ViewImageTool
from vnpt_harness.tools.mcp_bridge import (
    COMPUTER_USE_LINUX_ESSENTIAL_TOOLS,
    MCPBridgeManager,
    MCPServerSpec,
)
from vnpt_harness.tools.registry import ToolRegistry
from vnpt_harness.tools.shell_and_files import (
    BashTool,
    EditFileTool,
    GlobFilesTool,
    GrepFilesTool,
    PythonExecTool,
    ReadFileTool,
    WriteFileTool,
)

logger = logging.getLogger(__name__)


async def run_task(
    task: str,
    *,
    config: HarnessConfig | None = None,
    trace_file: Path | None = None,
) -> RunReport:
    """Execute a single Track 2 task end-to-end and return its structured RunReport."""
    cfg = config or HarnessConfig.from_env()
    env = probe_environment(cfg.cwd, computer_use_linux_bin=cfg.computer_use_linux_bin)

    gateway = OpenAIGatewayProvider(
        base_url=cfg.base_url,
        api_key=cfg.api_key,
        temperature=cfg.temperature,
    )
    router = ThreeTierRouter(cfg, gateway)
    registry = ToolRegistry()
    contract = TaskContract()

    # Reasoning & Validation Tools (v0.2)
    registry.register(UpdateTaskPlanTool(contract))
    registry.register(VerifyArtifactTool(cfg.cwd))

    # Tier 1: Shell, Python & Files
    registry.register(
        PythonExecTool(
            cfg.cwd,
            cfg.log_dir / "py_spill",
            default_timeout_sec=cfg.bash_default_timeout_sec,
            max_output_chars=cfg.bash_max_output_chars,
        )
    )
    registry.register(
        BashTool(
            cfg.cwd,
            cfg.log_dir / "bash_spill",
            default_timeout_sec=cfg.bash_default_timeout_sec,
            max_output_chars=cfg.bash_max_output_chars,
        )
    )
    registry.register(ReadFileTool(cfg.cwd))
    registry.register(WriteFileTool(cfg.cwd))
    registry.register(EditFileTool(cfg.cwd))
    registry.register(GlobFilesTool(cfg.cwd))
    registry.register(GrepFilesTool(cfg.cwd))

    # Tier 2: Docs & Vision
    registry.register(
        InspectDocumentTool(
            cfg.cwd,
            router=router,
            max_image_dim=cfg.max_image_dim,
            jpeg_quality=cfg.image_jpeg_quality,
        )
    )
    registry.register(
        ViewImageTool(
            cfg.cwd,
            max_image_dim=cfg.max_image_dim,
            jpeg_quality=cfg.image_jpeg_quality,
        )
    )

    # Tier 3: Local Chromium Browser REPL
    if cfg.enable_browser_tool:
        registry.register(
            LocalBrowserReplTool(
                cfg.cwd,
                headless=cfg.browser_headless,
                max_image_dim=cfg.max_image_dim,
                jpeg_quality=cfg.image_jpeg_quality,
            )
        )

    # Tier 4: Desktop GUI MCP (`computer-use-linux`) — loaded ONLY when DISPLAY is active (or forced)
    has_desktop_mcp = False
    should_connect_mcp = (
        cfg.enable_desktop_mcp == "true"
        or (cfg.enable_desktop_mcp == "auto" and env.has_display and env.has_computer_use_linux)
    )
    if should_connect_mcp:
        mcp_mgr = MCPBridgeManager(
            max_image_dim=cfg.max_image_dim,
            jpeg_quality=cfg.image_jpeg_quality,
        )
        try:
            await mcp_mgr.add_server(
                "desktop",
                MCPServerSpec(
                    command=cfg.computer_use_linux_bin,
                    args=["mcp"],
                    allowed_tools=COMPUTER_USE_LINUX_ESSENTIAL_TOOLS,
                ),
            )
            registry.attach_mcp_manager(mcp_mgr)
            has_desktop_mcp = True
        except Exception as exc:
            logger.warning("Could not connect computer-use-linux MCP (%s); continuing without Desktop MCP.", exc)

    system_prompt = load_builder_system_prompt(
        has_desktop_mcp=has_desktop_mcp,
        has_browser=cfg.enable_browser_tool,
    )

    loop = BuilderAgentLoop(
        config=cfg,
        router=router,
        tools=registry,
        system_prompt=system_prompt,
        contract=contract,
        trace_file=trace_file,
    )

    try:
        return await loop.run(task, env_info=env)
    finally:
        await registry.close_all()
