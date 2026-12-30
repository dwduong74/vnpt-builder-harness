"""CLI entrypoint for VNPT Builder Harness (compatible with BTC container invocation)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

from vnpt_harness.config import HarnessConfig
from vnpt_harness.runner import run_task


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="vnpt-harness",
        description="VNPT Builder Harness (Track 2 - The Builder) autonomous task runner.",
    )
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--task", type=str, help="Vietnamese task instruction string.")
    group.add_argument("--task-file", type=Path, help="Path to UTF-8 file containing the task prompt.")

    p.add_argument("--cwd", type=Path, default=Path.cwd(), help="Working directory (e.g. /app).")
    p.add_argument("--env-file", type=Path, default=None, help="Optional .env file path.")
    p.add_argument("--trace", type=Path, default=None, help="Optional JSONL trace output path.")
    p.add_argument("--report", type=Path, default=None, help="Optional JSON run report output path.")
    p.add_argument("--timeout", type=float, default=None, help="Override task timeout seconds (default 600).")
    p.add_argument("--max-turns", type=int, default=None, help="Override max loop turns (default 45).")
    p.add_argument("--verbose", action="store_true", help="Enable INFO logging to stderr.")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )

    task_text = (
        args.task_file.read_text(encoding="utf-8").strip()
        if args.task_file
        else args.task.strip()
    )
    cfg = HarnessConfig.from_env(cwd=args.cwd, env_file=args.env_file)
    if args.timeout is not None:
        cfg.task_timeout_seconds = args.timeout
        cfg.warn_at_seconds = args.timeout * 0.75
        cfg.wrapup_at_seconds = args.timeout * 0.875
    if args.max_turns is not None:
        cfg.max_turns = args.max_turns

    report = asyncio.run(run_task(task_text, config=cfg, trace_file=args.trace))

    summary_payload = {
        "success_exit": report.success_exit,
        "stop_reason": report.stop_reason,
        "turns": report.turns,
        "tool_calls": report.tool_calls,
        "elapsed_seconds": report.elapsed_seconds,
        "compactions": report.compactions,
        "pro_escalations": report.pro_escalations,
        "critic_rejections": report.critic_rejections,
        "semantic_stalls": report.semantic_stalls,
        "token_summary": report.token_summary,
    }
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(summary_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps(summary_payload, ensure_ascii=False, indent=2))
    return 0 if report.success_exit else 1


if __name__ == "__main__":
    raise SystemExit(main())
