"""Single-task Track2 lab and offline trace audit. Never load job configs or trajectories."""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import subprocess
import sys
import uuid
import zipfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT.parent / "track2-kit" / "kit"
AGENT = "vnpt_harness.harbor_agent:VNPTBuilderHarborAgent"
TASK = re.compile(r"d[1-6]\.[a-z0-9-]+\.s\d+")
TOOLS = {
    "local_workflow", "mailbox_inventory", "gui_ledger", "b2b_orders",
    "doc_index", "doc_search", "doc_preview", "doc_catalog", "doc_crop", "doc_table", "doc_ocr",
    "desktop_gui", "python_exec", "bash", "biz_http", "verify_artifact", "inspect_document",
    "batch_vision_read", "read_file", "view_image", "write_file", "update_task_plan",
}
HINTS = {
    "rate_limit": "Gateway trả 429 sau các lần thử trong cùng bài. Không chạy lại giao dịch tự động.",
    "timeout": "Hết thời gian. Xem các lượt cuối và latency, dành thời gian lưu và đọc lại.",
    "max_turns": "Hết lượt. Gộp các lần đọc, kiểm tra trạng thái trước khi ghi thêm.",
    "readback": "Thiếu bằng chứng đọc lại sau ghi. Kiểm tra đúng bản ghi hoặc ảnh GUI sau lưu.",
    "policy": "Thiếu bằng chứng đã đọc quy định liên quan.",
    "coverage": "Kiểm tra các trang, ảnh hoặc tệp chưa đọc đủ.",
    "format": "Kiểm tra định dạng, tên khóa, kiểu dữ liệu hoặc encoding đầu ra.",
    "output": "Kiểm tra đường dẫn và nội dung tệp bắt buộc.",
    "integrity": "Kiểm tra dữ liệu đầu vào có bị thay đổi.",
    "critic_unresolved": "Critic từng từ chối và chưa có lần xác nhận sau đó.",
    "no_critic": "Chưa có xác nhận cuối của Critic.",
    "stage_a": "Kiểm tra xác định chưa đạt.",
    "interrupted": "Không có run_end. Kiểm tra tiến trình và môi trường.",
    "bad_trace": "Trace lỗi hoặc thiếu dữ liệu, không suy ra PASS.",
    "exception": "Có tệp ngoại lệ của Harbor.",
    "no_trajectory": "Thiếu trajectory của Agent.",
    "no_result": "Chưa có kết quả Harbor.",
    "no_reward": "Chưa nhận được điểm example.",
    "reward_loss": "Bộ chấm example không cho điểm tối đa.",
    "no_confirmation": "Chưa xác nhận hoàn thành theo cả hai tầng.",
    "evidence": "Critic báo thiếu bằng chứng. Kiểm tra bản ghi cuối, tài liệu gốc và ảnh sau thao tác.",
    "mismatch": "Critic nghi ngờ sai giá trị hoặc sai đối tượng. Đối chiếu giá trị đầu ra với đề bài.",
    "critic_format": "Phản hồi Critic sai định dạng. Chưa đủ cơ sở kết luận trạng thái đích.",
    "critic_timeout": "Không đủ thời gian nhận phản hồi Critic. Chưa thể kết luận bài sai.",
    "unexpected_version": "Phiên bản ghi trong trace khác bản nguồn.",
}
PATTERNS = {
    "readback": ("đọc lại trạng thái", "read-back", "readback"),
    "policy": ("chưa ghi nhận lần đọc",),
    "coverage": ("chưa đọc", "decode vision", "mục bị cắt", "không đọc được mục"),
    "format": ("thiếu khóa", "schema", "phải là", "mojibake", "kiểu dữ liệu", "không đồng nhất"),
    "output": ("thiếu tệp", "tệp đầu ra rỗng", "chưa tạo tệp"),
    "integrity": ("bảo toàn tệp", "tính toàn vẹn"),
    "evidence": ("thiếu bằng chứng", "không có bằng chứng", "chưa có bằng chứng", "không đủ bằng chứng"),
    "mismatch": ("không khớp", "sai mã", "sai số", "sai giá", "sai đối tượng", "sai lệch"),
}


def number(value):
    return value if type(value) in (float, int) and math.isfinite(value) else 0


def diagnose(task, lines, *, result=True, trajectory=True, exception=False, trial_id=""):
    """Only export controlled categories and numbers. Never print model or tool payloads."""
    reasons = []
    errors = Counter()
    error_steps = []
    slow = []
    pending = ""
    recent = []
    checks = []
    report = {}
    version = ""
    last_turn = 0
    ended = False
    elapsed = tokens = 0
    for line in lines:
        try:
            event = json.loads(line)
            if not isinstance(event, dict) or ended:
                raise ValueError
        except (ValueError, TypeError):
            reasons.append("bad_trace")
            continue
        kind = event.get("event")
        turn = int(number(event.get("turn")))
        last_turn = max(turn, last_turn)
        if kind == "run_start":
            v = str(event.get("version"))
            version = v if re.fullmatch(r"\d+\.\d+\.\d+", v) else ""
        elif kind == "tool_result":
            tool = event.get("tool")
            tool = tool if isinstance(tool, str) and tool in TOOLS else "other"
            channels = event.get("pending_readback")
            if isinstance(channels, list):
                pending = "+".join(c for c in ("web", "gui") if c in channels)
            if event.get("is_error"):
                errors[tool] += 1
                preview = str(event.get("output_preview", "")).lower()
                category = next((name for name, markers in {
                    "missing_file": ("no such file", "tệp không tồn tại", "filenotfounderror", "not_found:"),
                    "image_decode": ("lỗi giải mã ảnh", "cannot identify image file"),
                    "http_404": ("http 404", "http/1.1 404"),
                    "timeout": ("timeout", "timed out"),
                    "syntax": ("syntaxerror", "indentationerror"),
                    "dependency": ("modulenotfounderror", "importerror"),
                    "late_read": ("khóa đọc cuối vòng", "ngân sách lượt t-2"),
                    "truncated": ("lỗi cắt ngang",),
                }.items() if any(m in preview for m in markers)), "error")
                error_steps.append(f"{turn}.{tool}.{category}")
            recent.append(f"{turn}.{tool}" + ("!" if event.get("is_error") else ""))
        elif kind == "llm_turn":
            seconds = number(event.get("latency_ms")) / 1000
            if seconds >= 30:
                slow.append(f"{turn}.{round(seconds)}s")
        elif kind == "two_stage_verifier":
            checks.append(event)
        elif kind == "run_end":
            ended = True
            report = event.get("report")
            if not isinstance(report, dict):
                reasons.append("bad_trace")
                report = {}
            elapsed = round(number(report.get("elapsed_seconds")), 1)
            usage = report.get("token_summary")
            if isinstance(usage, dict):
                tokens = int(number(usage.get("total_tokens")))
    for condition, code in [(not ended, "interrupted"), (not result, "no_result"),
                            (not trajectory, "no_trajectory"), (exception, "exception")]:
        if condition:
            reasons.append(code)
    last = checks[-1] if checks else {}
    stage = last.get("stage")
    if stage not in ("stage_a", "stage_b", "stage_a_exhausted", "bypassed"):
        stage = "-"
    stop = report.get("stop_reason")
    if stop not in ("max_turns", "timeout", "completed", "verification_incomplete", "rate_limit"):
        stop = "-"
    if stop in ("max_turns", "timeout", "rate_limit"):
        reasons.append(stop)
    status = report.get("verification_status")
    confirmed = stage == "stage_b" and last.get("passed") is True and stop == "completed"
    confirmed = confirmed and (status == "verified_pass" or ("verification_status" not in report and version == "0.6.0"))
    if not confirmed:
        if stage in ("stage_a_exhausted", "stage_a"):
            reasons.append("stage_a")
        if any(c.get("stage") == "stage_b" and c.get("passed") is False for c in checks):
            reasons.append("critic_unresolved")
        elif stage == "bypassed":
            reasons.append("no_critic")
        defects = str(last.get("defects", [])) + str(report.get("missing_evidence_reasons", []))
        if any("Phản hồi Critic không hợp lệ" in str(c.get("defects")) for c in checks):
            reasons.append("critic_format")
        if any("deadline" in str(c.get("defects")).lower() for c in checks):
            reasons.append("critic_timeout")
        if stage in ("bypassed", "stage_b"):
            defects = str([c.get("defects", []) for c in checks if c.get("stage") == "stage_b" and not c.get("passed")])
        reasons.extend(k for k, words in PATTERNS.items() if any(w in defects.lower() for w in words))
        if report.get("post_mutation_readback_verified") is False and number(report.get("mutation_count")) > 0:
            reasons.append("readback")
        if not reasons:
            reasons.append("no_confirmation")
    return dict(task=task, trial=trial_id if re.fullmatch("[a-zA-Z0-9]{7}", trial_id) else "",
                version=version, stop=stop, stage=stage,
                turns=int(number(report.get("turns"))) or last_turn, elapsed_s=elapsed, tokens=tokens,
                reasons=" ".join(dict.fromkeys(reasons)),
                checks=" ".join(f"{int(number(c.get('turn')))}." + {
                    "stage_a": "A", "stage_a_exhausted": "A_END", "stage_b": "B", "bypassed": "SKIP"
                }.get(str(c.get("stage")), "?") + ("+" if c.get("passed") is True else "-") for c in checks),
                tool_errors=" ".join(f"{k}={v}" for k, v in errors.items()),
                error_steps=" ".join(error_steps), slow_turns=" ".join(slow), pending_readback=pending,
                tail=" ".join(recent[-8:]), reward="")


def audit(source):
    """Inspect only trace data and file existence. No extraction, job mutation or config reads."""
    if source.is_dir():
        for trial in sorted(source.iterdir()):
            name = trial.name.split("__")[0]
            if trial.is_dir() and TASK.fullmatch(name):
                trace = trial / "agent/harness_trace.jsonl"
                yield diagnose(name, trace.read_bytes().splitlines() if trace.is_file() else [],
                               trial_id=trial.name.partition("__")[2], result=(trial / "result.json").is_file(),
                               trajectory=(trial / "agent/trajectory.json").is_file(),
                               exception=(trial / "exception.txt").is_file())
    elif source.suffix.lower() == ".zip":
        with zipfile.ZipFile(source) as archive:
            names = set(archive.namelist())
            trials = {n.split("/")[1] for n in names if n.startswith("job/") and n.count("/") >= 2}
            for trial in sorted(trials):
                name = trial.split("__")[0]
                if not TASK.fullmatch(name):
                    continue
                base = f"job/{trial}/"
                trace = base + "agent/harness_trace.jsonl"
                yield diagnose(name, archive.read(trace).splitlines() if trace in names else [],
                               trial_id=trial.partition("__")[2], result=base + "result.json" in names,
                               trajectory=base + "agent/trajectory.json" in names,
                               exception=base + "exception.txt" in names)
    else:
        raise ValueError("Expected job directory or batch ZIP")


def show(rows, csv_path=None):
    if not rows:
        print("Không có trial phù hợp.")
        return 2
    if csv_path:
        with csv_path.open("x", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    for row in rows:
        if row["reasons"] or len(rows) == 1:
            print(row["task"], row["trial"], row["version"], row["stop"], row["checks"], row["elapsed_s"], "s")
            print("  8 tool cuối (! = lỗi)", row["tail"])
            for key in ("error_steps", "slow_turns", "pending_readback"):
                if row[key]:
                    print(" ", key, row[key])
            for code in row["reasons"].split():
                print(" ", code, HINTS[code])
    issues = sum(bool(r["reasons"]) for r in rows)
    print(f"{len(rows)} trial, {issues} cần kiểm tra. Xác nhận nội bộ không phải điểm Public.")
    return int(bool(issues))


def reward(trial):
    for name in ("reward.txt", "reward.json"):
        path = trial / "verifier" / name
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8-sig"))
                value = raw.get("reward") if isinstance(raw, dict) else raw
                if type(value) in (int, float) and math.isfinite(value):
                    return value
            except ValueError:
                continue
    return None


def track2_env():
    return dict(os.environ, PYTHONPATH=str(ROOT / "src"), PYTHONNOUSERSITE="1",
                PYTHONUTF8="1", PYTHONIOENCODING="utf-8")


def run_batch(batch_id, execute=False):
    """Prepare a clean official batch. Starting it always requires an explicit flag."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", batch_id):
        raise ValueError("Invalid batch ID")
    job = KIT / "jobs" / batch_id
    if job.exists() or (KIT / f"batch_{batch_id}.zip").exists():
        print("Mã batch đã dùng. Giữ nguyên job và ZIP cũ.")
        return 2
    tasks = [p for p in (KIT / "tasks/public").iterdir() if p.is_dir() and TASK.fullmatch(p.name)]
    if len(tasks) != 100:
        print("Số bài public không đủ 100.")
        return 2
    exe = KIT / ".venv" / ("Scripts/track2.exe" if os.name == "nt" else "bin/track2")
    lab = KIT / ".task-lab"
    cmd = [str(exe), "batch", "run", "--batch-id", batch_id, "--agent-import-path", AGENT, "-n", "1"]
    print("100 public | tuần tự |", job, flush=True)
    print(subprocess.list2cmdline(cmd), flush=True)
    if not execute:
        print("Chỉ xem cấu hình. Thêm --execute để chạy thật.")
        return 0
    lab.mkdir(exist_ok=True)
    return subprocess.run(cmd, cwd=lab, env=track2_env(), check=False).returncode


def run_one(task, dry_run=False, *, gui_local_only=False):
    if not TASK.fullmatch(task):
        raise ValueError("Cần đúng một mã bài.")
    matches = [KIT / "tasks" / group / task for group in ("public", "examples")]
    matches = [p for p in matches if p.is_dir()]
    if len(matches) != 1:
        raise ValueError("Không tìm thấy đúng một bài trong kit.")
    path = matches[0]
    example = path.parent.name == "examples"
    lab = KIT / ".task-lab"
    job = "single_" + uuid.uuid4().hex[:12]
    jobs = lab / "jobs"
    exe = KIT / ".venv" / ("Scripts/track2.exe" if os.name == "nt" else "bin/track2")
    cmd = [str(exe), "run", "-p", str(path), "--agent-import-path", AGENT,
           "-n", "1", "-k", "1", "-o", str(jobs), "--job-name", job]
    print("Example" if example else "Public", task, jobs / job, flush=True)
    if gui_local_only:
        print("GUI local only. Chặn mọi ảnh đính kèm trong task GUI, kể cả tài liệu.", flush=True)
    if dry_run:
        print(subprocess.list2cmdline(cmd))
        return 0
    # Track2 finds the kit via ancestors and adds cwd first on PYTHONPATH.
    # Keep the kit's older vnpt_harness package out of the import path.
    jobs.mkdir(parents=True, exist_ok=True)
    env = track2_env()
    if gui_local_only:
        env["VNPT_GUI_LOCAL_ONLY"] = "1"
    rc = subprocess.run(cmd, cwd=lab, env=env, check=False).returncode
    if not (jobs / job).is_dir():
        print("Chưa tạo job. Kiểm tra môi trường Track2.")
        return 2
    rows = list(audit(jobs / job))
    if not rows:
        print(f"Harbor đã tạo job nhưng chưa có trial. Mã thoát Track2 {rc}.")
        return 2
    if len(rows) != 1 or not task.startswith(rows[0]["task"]):
        print("Không có đúng một trial phù hợp.")
        return 2
    row = rows[0]
    row["task"] = task
    import tomllib
    expected = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    if expected != row["version"]:
        row["reasons"] += " unexpected_version"
    if example:
        trial, = [d for d in (jobs / job).iterdir() if d.is_dir() and task.startswith(d.name.split("__")[0])]
        score = reward(trial)
        print("Điểm example", score)
        row["reward"] = score
        if score is None:
            row["reasons"] += " no_reward"
        elif score < 1:
            row["reasons"] += " reward_loss"
    status = show(rows, lab / f"{job}.csv")
    return 2 if rc else status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("list")
    batch = sub.add_parser("batch")
    batch.add_argument("batch_id")
    batch.add_argument("--execute", action="store_true")
    run = sub.add_parser("run")
    run.add_argument("task")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--gui-local-only", action="store_true",
                     help="Phân tích screenshot trên CPU và chặn mọi ảnh gửi model trong task GUI.")
    scan = sub.add_parser("audit")
    scan.add_argument("source", type=Path)
    scan.add_argument("--task")
    scan.add_argument("--csv", type=Path)
    args = parser.parse_args()
    if args.mode == "list":
        for group in ("examples", "public"):
            for path in sorted((KIT / "tasks" / group).iterdir()):
                if path.is_dir() and TASK.fullmatch(path.name):
                    print(group, path.name)
        return 0
    if args.mode == "run":
        return run_one(args.task, args.dry_run, gui_local_only=args.gui_local_only)
    if args.mode == "batch":
        return run_batch(args.batch_id, args.execute)
    rows = list(audit(args.source))
    if args.task:
        rows = [r for r in rows if r["task"] == args.task or (len(r["task"]) == 32 and args.task.startswith(r["task"]))]
        if len(rows) > 1:
            print("Harbor đã rút gọn tên bài. Hiển thị các trial có cùng tiền tố, không tự gán kết quả.")
    return show(rows, args.csv)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        raise SystemExit(main())
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        print("Không thể kiểm tra. Xem đường dẫn, tên bài và tệp CSV đích.", type(exc).__name__)
        raise SystemExit(2) from None
