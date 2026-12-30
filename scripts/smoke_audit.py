"""Smoke-task verification reporter for Track 2 jobs (JSON summary + state/output audit)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any


def audit_smoke_job(job_dir: Path) -> list[dict[str, Any]]:
    reports: list[dict[str, Any]] = []
    for trial_dir in sorted(p for p in job_dir.iterdir() if p.is_dir()):
        trace_path = trial_dir / "agent" / "harness_trace.jsonl"
        traj_path = trial_dir / "agent" / "trajectory.json"
        if not trace_path.is_file():
            continue

        events = [
            json.loads(line)
            for line in trace_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.strip()
        ]
        run_start = next((e for e in events if e.get("event") == "run_start"), {})
        run_end = next((e for e in reversed(events) if e.get("event") == "run_end"), {})
        rep = run_end.get("report", {})

        out_dir = trial_dir / "artifacts" / "app" / "output"
        output_files: list[dict[str, Any]] = []
        answer_valid = False
        answer_preview: Any = None
        if out_dir.is_dir():
            for fp in sorted(f for f in out_dir.rglob("*") if f.is_file()):
                sz = fp.stat().st_size
                item: dict[str, Any] = {"path": str(fp.relative_to(out_dir)), "bytes": sz}
                if fp.name == "answer.json" and sz > 0:
                    try:
                        parsed = json.loads(fp.read_text(encoding="utf-8"))
                        answer_valid = isinstance(parsed, (dict, list)) and bool(parsed)
                        answer_preview = parsed
                    except Exception as exc:
                        item["parse_error"] = str(exc)
                output_files.append(item)

        coverage_list: list[Any] = []
        for e in events:
            if e.get("event") == "tool_result" and e.get("tool") in ("inspect_document", "batch_vision_read"):
                prev = str(e.get("output_preview") or "")
                coverage_list.append(
                    {
                        "turn": e.get("turn"),
                        "tool": e.get("tool"),
                        "is_error": e.get("is_error"),
                        "preview": prev[:260],
                    }
                )

        # Pull mutation and readback call previews from trajectory steps if available
        mutations: list[str] = []
        readbacks: list[str] = []
        if traj_path.is_file():
            try:
                traj = json.loads(traj_path.read_text(encoding="utf-8"))
                for step in traj.get("steps", []):
                    for tc in step.get("tool_calls", []):
                        nm = tc.get("name")
                        args = tc.get("arguments") or {}
                        if isinstance(args, str):
                            try:
                                args = json.loads(args)
                            except Exception:
                                args = {}
                        if nm == "biz_http":
                            m = str(args.get("method") or "GET").upper()
                            u = str(args.get("url") or "")
                            if m in ("POST", "PUT", "PATCH", "DELETE"):
                                mutations.append(f"{m} {u}")
                            else:
                                readbacks.append(f"{m} {u}")
                        elif nm == "desktop_gui":
                            act = str(args.get("action") or "")
                            if act in ("click", "double_click", "type", "key", "batch"):
                                mutations.append(f"gui:{act}")
                            elif act in ("screenshot", "zoom_region"):
                                readbacks.append(f"gui:{act}")
            except Exception:
                pass

        reports.append(
            {
                "trial": trial_dir.name,
                "version": run_start.get("version"),
                "persona": (run_start.get("probe") or {}).get("persona"),
                "stop_reason": rep.get("stop_reason"),
                "verification_status": rep.get("verification_status"),
                "missing_evidence_reasons": rep.get("missing_evidence_reasons", []),
                "max_turn_reached": rep.get("stop_reason") == "max_turns",
                "turns": rep.get("turns"),
                "elapsed_seconds": rep.get("elapsed_seconds"),
                "answer_valid": answer_valid,
                "output_files": output_files,
                "answer_content": answer_preview,
                "mutation_count": rep.get("mutation_count", len(mutations)),
                "readback_count": rep.get("readback_count", len(readbacks)),
                "post_mutation_readback_verified": rep.get("post_mutation_readback_verified"),
                "pro_fallback_count": rep.get("pro_fallback_count", 0),
                "pro_fallbacks": rep.get("pro_fallbacks", []),
                "mutations_sample": mutations[-10:],
                "readbacks_sample": readbacks[-10:],
                "coverage": coverage_list,
            }
        )
    return reports


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    all_reports: list[dict[str, Any]] = []
    for arg in sys.argv[1:]:
        p = Path(arg)
        if p.is_dir():
            all_reports.extend(audit_smoke_job(p))
    print(json.dumps(all_reports, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
