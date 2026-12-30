"""Pre-submission batch audit & safe Docker cache pruner for Track 2 batches.

Usage:
    python scripts/analyze_batch.py C:\\project\\VNPT_AI\\track2-kit\\kit\\jobs\\b0001
    python scripts/analyze_batch.py C:\\project\\VNPT_AI\\track2-kit\\kit\\jobs\\b0001 --prune-docker
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

_SECRET_PATTERNS = [
    re.compile(r"sk-v1-[A-Za-z0-9_\-]{12,}"),
    re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),
]


def _safe_prune_docker() -> None:
    """Safely prune stopped containers and dangling build cache without deleting BTC base images."""
    print("\n=== Safe Docker Prune (keeping all BTC base images intact) ===")
    for cmd in (["docker", "container", "prune", "-f"], ["docker", "builder", "prune", "-f"]):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            out = (r.stdout or r.stderr or "").strip().splitlines()
            tail = out[-1] if out else "(ok)"
            print(f"  {' '.join(cmd)} -> rc={r.returncode} | {tail}")
        except Exception as exc:
            print(f"  {' '.join(cmd)} -> skipped ({exc})")

    usage = shutil.disk_usage(Path.cwd().anchor or "/")
    free_gb = usage.free / (1024 ** 3)
    print(f"  Free disk space on {Path.cwd().anchor}: {free_gb:.2f} GB")


def analyze_batch(job_dir: Path) -> int:
    if not job_dir.is_dir():
        print(f"[ERROR] Job directory not found: {job_dir}", file=sys.stderr)
        return 2

    blocking_issues: list[str] = []
    job_total_trials: int | None = None
    job_result_path = job_dir / "result.json"
    if not job_result_path.is_file():
        blocking_issues.append("Missing job-level result.json; cannot confirm the batch is complete.")
    else:
        try:
            job_result = json.loads(job_result_path.read_text(encoding="utf-8"))
            if not isinstance(job_result, dict):
                raise ValueError("Job result must be a JSON object")
            stats = job_result.get("stats") or {}
            if not isinstance(stats, dict):
                raise ValueError("Job result stats must be a JSON object")
            total = job_result.get("n_total_trials")
            if isinstance(total, int) and not isinstance(total, bool):
                job_total_trials = total
            completed = stats.get("n_completed_trials")
            if total is None or completed is None:
                blocking_issues.append("Job result is missing total/completed trial counts.")
            elif completed != total:
                blocking_issues.append(f"Incomplete batch: {completed}/{total} trials completed.")
            for key in ("n_errored_trials", "n_running_trials", "n_pending_trials", "n_cancelled_trials"):
                count = int(stats.get(key) or 0)
                if count:
                    blocking_issues.append(f"Job has {count} trials in {key.removeprefix('n_').replace('_trials', '')} state.")
        except (OSError, json.JSONDecodeError, TypeError, ValueError, AttributeError) as exc:
            blocking_issues.append(f"Could not read job-level result.json: {exc}")

    trial_dirs = sorted(p for p in job_dir.iterdir() if p.is_dir() and (p / "result.json").is_file())
    if not trial_dirs:
        print(f"[WARN] No trial directories with result.json found under {job_dir}")
        return 1
    if job_total_trials is not None and len(trial_dirs) != job_total_trials:
        blocking_issues.append(
            f"Trial result directory count mismatch: {len(trial_dirs)}/{job_total_trials}."
        )

    domain_stats: dict[str, dict[str, float]] = defaultdict(
        lambda: {"count": 0, "scored": 0, "reward_sum": 0.0, "steps": 0, "tokens": 0, "errors": 0}
    )
    missing_traj: list[str] = []
    empty_response_id: list[str] = []
    exceptions: list[tuple[str, str]] = []
    missing_traces: list[str] = []
    unverified_trials: list[tuple[str, str]] = []
    incomplete_trials: list[tuple[str, str]] = []
    secret_hits: list[str] = []
    ver_statuses: dict[str, int] = defaultdict(int)
    pro_fallbacks_total = 0
    total_bytes = 0

    for td in trial_dirs:
        res_path = td / "result.json"
        try:
            res = json.loads(res_path.read_text(encoding="utf-8"))
            if not isinstance(res, dict):
                raise ValueError("Trial result must be a JSON object")
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            exceptions.append((td.name, f"result.json parse error: {exc}"))
            continue

        task_name = str(res.get("task_name") or td.name)
        domain = task_name.split(".")[0] if "." in task_name else "other"
        ds = domain_stats[domain]
        ds["count"] += 1

        exc_info = res.get("exception_info")
        if exc_info:
            ds["errors"] += 1
            etype = exc_info.get("exception_type", "Exception") if isinstance(exc_info, dict) else str(exc_info)
            exceptions.append((task_name, str(etype)))

        ver_res = res.get("verifier_result") or {}
        rewards = ver_res.get("rewards") if isinstance(ver_res, dict) else None
        if isinstance(rewards, dict) and "reward" in rewards and rewards["reward"] is not None:
            ds["scored"] += 1
            ds["reward_sum"] += float(rewards["reward"])

        traj_path = td / "agent" / "trajectory.json"
        trace_path = td / "agent" / "harness_trace.jsonl"
        if trace_path.is_file():
            try:
                run_end_found = False
                for line in trace_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not line.strip():
                        continue
                    ev = json.loads(line)
                    if not isinstance(ev, dict):
                        raise ValueError("Trace event must be a JSON object")
                    if ev.get("event") == "run_end":
                        run_end_found = True
                        rep = ev.get("report") or {}
                        if not isinstance(rep, dict):
                            raise ValueError("run_end report must be a JSON object")
                        vs = str(rep.get("verification_status") or "unknown")
                        stop_reason = str(rep.get("stop_reason") or "unknown")
                        ver_statuses[vs] += 1
                        pro_fallbacks_total += int(rep.get("pro_fallback_count") or 0)
                        if vs != "verified_pass":
                            unverified_trials.append((task_name, vs))
                        if stop_reason != "completed":
                            incomplete_trials.append((task_name, stop_reason))
                if not run_end_found:
                    missing_traces.append(f"{task_name}: missing run_end event")
            except (OSError, json.JSONDecodeError, TypeError, ValueError, AttributeError) as exc:
                missing_traces.append(f"{task_name}: unreadable trace ({exc})")
        else:
            missing_traces.append(f"{task_name}: missing harness_trace.jsonl")
        if not traj_path.is_file():
            missing_traj.append(task_name)
        else:
            raw_traj = traj_path.read_text(encoding="utf-8", errors="replace")
            for pat in _SECRET_PATTERNS:
                if pat.search(raw_traj):
                    secret_hits.append(str(traj_path))
                    break
            try:
                traj = json.loads(raw_traj)
                if not isinstance(traj, dict):
                    raise ValueError("Trajectory must be a JSON object")
                steps = traj.get("steps") or []
                if not isinstance(steps, list):
                    raise ValueError("Trajectory steps must be a list")
                ds["steps"] += len(steps)
                for st in steps:
                    if not isinstance(st, dict):
                        raise ValueError("Trajectory step must be a JSON object")
                    u = st.get("usage") or {}
                    if not isinstance(u, dict):
                        raise ValueError("Trajectory usage must be a JSON object")
                    ds["tokens"] += int(u.get("total_tokens", 0) or 0)
                if steps and not any(st.get("response_id") for st in steps):
                    empty_response_id.append(task_name)
            except (OSError, json.JSONDecodeError, TypeError, ValueError, AttributeError) as exc:
                exceptions.append((task_name, f"trajectory.json parse error: {exc}"))

        for f in td.rglob("*"):
            if f.is_file():
                total_bytes += f.stat().st_size

    total_trials = len(trial_dirs)
    total_tokens = sum(int(d["tokens"]) for d in domain_stats.values())
    total_steps = sum(int(d["steps"]) for d in domain_stats.values())
    est_mb = total_bytes / (1024 ** 2)

    print(f"\n=== Track 2 Batch Audit: {job_dir.name} ===")
    print(f"Trials: {total_trials} | Exceptions: {len(exceptions)} | Missing trajectory: {len(missing_traj)}")
    print(f"Total tokens: {total_tokens:,} (avg {total_tokens / max(1, total_trials):,.0f}/task) | Avg steps: {total_steps / max(1, total_trials):.1f}")
    if ver_statuses:
        print(f"Verification statuses: {dict(sorted(ver_statuses.items()))} | Pro->Swift fallbacks: {pro_fallbacks_total}")
    print(f"Uncompressed job size: {est_mb:.2f} MB (ZIP limit: 200 MB)")

    print("\n--- Domain Breakdown ---")
    print(f"{'Domain':<8} {'Tasks':>6} {'Errs':>6} {'AvgScore':>10} {'AvgSteps':>10} {'AvgTokens':>12}")
    for dom in sorted(domain_stats):
        d = domain_stats[dom]
        cnt = int(d["count"])
        avg_score = f"{d['reward_sum'] / d['scored']:.4f}" if d["scored"] > 0 else "N/A"
        print(
            f"{dom:<8} {cnt:>6} {int(d['errors']):>6} {avg_score:>10} "
            f"{d['steps'] / max(1, cnt):>10.1f} {d['tokens'] / max(1, cnt):>12,.0f}"
        )

    if exceptions:
        print("\n--- Exceptions / Timeouts ---")
        for tname, etype in exceptions[:30]:
            print(f"  - {tname}: {etype}")

    if missing_traj:
        print(f"\n[WARN] Missing agent/trajectory.json ({len(missing_traj)}): {missing_traj[:10]}")
    if empty_response_id:
        print(f"\n[WARN] Trajectories without response_id ({len(empty_response_id)}): {empty_response_id[:10]}")
    if missing_traces:
        print(f"\n[BLOCKED] Missing/unreadable verifier traces ({len(missing_traces)}):")
        for item in missing_traces[:30]:
            print(f"  - {item}")
        blocking_issues.extend(f"Missing/unreadable verifier trace: {item}" for item in missing_traces)
    if unverified_trials:
        print(f"\n[BLOCKED] Trials without verified_pass ({len(unverified_trials)}):")
        for task_name, status in unverified_trials[:30]:
            print(f"  - {task_name}: {status}")
        blocking_issues.extend(
            f"Trial {task_name} has verification_status={status}" for task_name, status in unverified_trials
        )
    if incomplete_trials:
        print(f"\n[BLOCKED] Trials with non-completed stop_reason ({len(incomplete_trials)}):")
        for task_name, reason in incomplete_trials[:30]:
            print(f"  - {task_name}: {reason}")
        blocking_issues.extend(
            f"Trial {task_name} has stop_reason={reason}" for task_name, reason in incomplete_trials
        )
    if secret_hits:
        print(f"\n[CRITICAL] Potential secret leak detected in: {secret_hits}")
        return 3

    if est_mb > 190:
        print("\n[WARN] Job folder approaching 200 MB ZIP limit!")

    if exceptions:
        blocking_issues.extend(f"Trial exception: {task_name}: {etype}" for task_name, etype in exceptions)
    if missing_traj:
        blocking_issues.append(f"{len(missing_traj)} trial(s) missing trajectory.json.")
    if blocking_issues:
        print(f"\n[BLOCKED] Batch is not eligible for packaging/submission ({len(blocking_issues)} issue(s)).")
        for issue in blocking_issues[:30]:
            print(f"  - {issue}")
        return 4

    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit Track 2 Harbor batch results before submission.")
    parser.add_argument("job_dir", type=Path, help="Path to Harbor job/batch directory (e.g. jobs/b0001)")
    parser.add_argument("--prune-docker", action="store_true", help="Run safe docker container/builder prune")
    args = parser.parse_args()

    rc = analyze_batch(args.job_dir)
    if args.prune_docker:
        _safe_prune_docker()
    raise SystemExit(rc)


if __name__ == "__main__":
    main()
