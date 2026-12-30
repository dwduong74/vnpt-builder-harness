"""Read only aggregate metrics from known trial traces. No API or implicit batch."""
from __future__ import annotations

import argparse
import csv
import json
import re
from pathlib import Path

import task_lab

HARD = ("d5.don-hang-b2b.s0101", "d2.duyet-chi-quy.s0100", "d5.ho-so-du-thau.s0101",
        "d5.doi-chieu-ba-ben.s0100", "d1.duyet-phieu-chi-gui.s0104", "d6.cong-tac-phi.s0100")


def suite(name):
    base = task_lab.KIT / "tasks" / ("examples" if name == "examples" else "public")
    tasks = sorted(p.name for p in base.iterdir() if p.is_dir() and task_lab.TASK.fullmatch(p.name))
    if name == "examples":
        return tasks
    if not set(HARD).issubset(tasks):
        raise ValueError("Check public task catalog")
    if name == "hard":
        return list(HARD)
    chosen = {}
    for item in [*HARD, *tasks]:
        chosen.setdefault(item.rsplit(".", 1)[0], item)
    return sorted(chosen.values())


def metric(job):
    if not re.fullmatch("single_[a-f0-9]{12}", job):
        raise ValueError("invalid single job")
    path = task_lab.KIT / ".task-lab/jobs" / job
    rows = list(task_lab.audit(path))
    if len(rows) != 1:
        raise ValueError("expected one trial")
    base = rows[0]
    trial = next(d for d in path.iterdir() if d.name.startswith(base["task"] + "__"))
    report = {}
    gui = {"gui_calls": 0, "gui_attachments": 0, "gui_errors": 0, "all_tool_attachments": 0}
    activity = {"vision_batches": 0, "vision_covered_items": 0, "biz_http_reads": 0, "biz_http_writes": 0,
                "answer_write_turn": None, "answer_check_turn": None}
    trace = trial / "agent/harness_trace.jsonl"
    if trace.exists():
        for raw in trace.read_bytes().splitlines():
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if event.get("event") == "tool_result":
                gui["all_tool_attachments"] += int(event.get("images", 0))
                tool = event.get("tool")
                preview = str(event.get("output_preview") or "")
                if tool == "batch_vision_read":
                    activity["vision_batches"] += 1
                    coverage = re.search(r"\bcoverage: (\d+)/\d+\b", preview, re.I)
                    if coverage:
                        activity["vision_covered_items"] += int(coverage[1])
                if tool == "biz_http":
                    # Match the response header. HTML lower in the preview can describe POST forms.
                    header = re.match(r"^HTTP [1-5]\d\d \| (GET|POST|PUT|PATCH|DELETE)\b", preview)
                    if header:
                        counter = "biz_http_reads" if header[1] == "GET" else "biz_http_writes"
                        activity[counter] += 1
                if "answer.json" in preview and not event.get("is_error"):
                    if tool == "write_file" and activity["answer_write_turn"] is None:
                        activity["answer_write_turn"] = event.get("turn")
                    if tool == "verify_artifact" and activity["answer_check_turn"] is None:
                        activity["answer_check_turn"] = event.get("turn")
            if event.get("event") == "tool_result" and event.get("tool") == "desktop_gui":
                gui["gui_calls"] += 1
                gui["gui_attachments"] += int(event.get("images", 0))
                gui["gui_errors"] += int(bool(event.get("is_error")))
            if event.get("event") == "run_end":
                report = event.get("report", {})
    local = report.get("local_first", {})
    gateway, counts = local.get("gateway", {}), local.get("counters", {})
    usage = report.get("token_summary", {})
    def values(src, fields):
        return {k: src[k] if type(src.get(k)) in (int, float, bool) else "" for k in fields.split()}
    score = task_lab.reward(trial) if (task_lab.KIT / "tasks/examples" / base["task"]).is_dir() else None
    return {"job": job, **{k: base[k] for k in ("task", "version", "stop", "turns", "elapsed_s", "tokens",
                                                "checks", "error_steps", "reasons")},
            "reward": score, **values(usage, "total_calls total_input_tokens total_output_tokens"),
            **values(gateway, "requests retries timeouts rate_limits gateway_s quota_wait_s backoff_s"),
            **values(local, "preparation_s host_cpu_s documents_extracted memory_hits validated_files"),
            **{k: counts.get(k, 0) if type(counts.get(k, 0)) is int and local else "" for k in
               ("cache_hits", "vision_reused", "workflow_steps", "workflow_stops", "recovered", "decision_timeouts")},
            **values(report, "mutation_count readback_count post_mutation_readback_verified"),
            **gui, **activity, **values(counts, "gui_full gui_delta gui_unchanged gui_local gui_skipped gui_zoom gui_panel gui_pixels gui_source_pixels "
                          "gui_ledger_scope gui_ledger_verified period_helper_ready period_ledger_reports "
                          "period_audit_ready period_audit_adjustments period_audit_unavailable"),
            **values(counts, "mail_prefetch_runs mail_prefetch_ms mail_prefetch_pages mail_prefetch_messages "
                     "mail_prefetch_files mail_prefetch_pending_pages mail_prefetch_failed_pages "
                     "mail_prefetch_failed_files mail_prefetch_errors mail_inventory_calls")}


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--suite", choices=("examples", "hard", "representative"))
    group.add_argument("--jobs", nargs="+")
    parser.add_argument("--csv", type=Path)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    if args.suite:
        tasks = suite(args.suite)
        print(len(tasks), "tasks", flush=True)
        for name in tasks:
            if args.execute:
                if task_lab.run_one(name) == 2:
                    raise SystemExit("Infrastructure failure, inspect the last job")
            else:
                print(name)
        return
    if args.execute:
        parser.error("use --execute only for a suite")
    rows = [metric(job) for job in args.jobs]
    if args.csv:
        with args.csv.open("x", newline="", encoding="utf-8-sig") as out:
            writer = csv.DictWriter(out, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    for row in rows:
        print(json.dumps(row, ensure_ascii=False))


if __name__ == "__main__":
    main()
