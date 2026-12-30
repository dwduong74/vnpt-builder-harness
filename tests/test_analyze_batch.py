from __future__ import annotations

import json
from pathlib import Path

from scripts.analyze_batch import analyze_batch


def _write_job(job_dir: Path, *, total: int = 1, completed: int = 1, pending: int = 0) -> Path:
    job_dir.mkdir()
    (job_dir / "result.json").write_text(
        json.dumps(
            {
                "n_total_trials": total,
                "stats": {
                    "n_completed_trials": completed,
                    "n_errored_trials": 0,
                    "n_running_trials": 0,
                    "n_pending_trials": pending,
                    "n_cancelled_trials": 0,
                },
            }
        ),
        encoding="utf-8",
    )
    trial = job_dir / "task.s0100__trial"
    (trial / "agent").mkdir(parents=True)
    (trial / "result.json").write_text(
        json.dumps({"task_name": "task.s0100", "verifier_result": {}}),
        encoding="utf-8",
    )
    (trial / "agent" / "trajectory.json").write_text(
        json.dumps({"steps": [{"response_id": "response-1", "usage": {"total_tokens": 1}}]}),
        encoding="utf-8",
    )
    return trial


def test_analyze_batch_allows_only_complete_verified_batch(tmp_path: Path) -> None:
    job = tmp_path / "verified"
    trial = _write_job(job)
    (trial / "agent" / "harness_trace.jsonl").write_text(
        json.dumps(
            {
                "event": "run_end",
                "report": {
                    "verification_status": "verified_pass",
                    "stop_reason": "completed",
                    "pro_fallback_count": 0,
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    assert analyze_batch(job) == 0


def test_analyze_batch_blocks_completed_but_unverified_trial(tmp_path: Path) -> None:
    job = tmp_path / "unverified"
    trial = _write_job(job)
    (trial / "agent" / "harness_trace.jsonl").write_text(
        json.dumps(
            {
                "event": "run_end",
                "report": {
                    "verification_status": "missing_evidence",
                    "stop_reason": "completed",
                    "pro_fallback_count": 0,
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    assert analyze_batch(job) != 0


def test_analyze_batch_blocks_pending_trials_even_if_finished_trial_passed(tmp_path: Path) -> None:
    job = tmp_path / "incomplete"
    trial = _write_job(job, total=2, completed=1, pending=1)
    (trial / "agent" / "harness_trace.jsonl").write_text(
        json.dumps(
            {
                "event": "run_end",
                "report": {
                    "verification_status": "verified_pass",
                    "stop_reason": "completed",
                    "pro_fallback_count": 0,
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    assert analyze_batch(job) != 0


def test_analyze_batch_blocks_timeouts_and_trial_exceptions(tmp_path: Path) -> None:
    job = tmp_path / "timeout"
    trial = _write_job(job)
    trial_result = json.loads((trial / "result.json").read_text(encoding="utf-8"))
    trial_result["exception_info"] = {"exception_type": "AgentTimeoutError"}
    (trial / "result.json").write_text(json.dumps(trial_result), encoding="utf-8")
    (trial / "agent" / "harness_trace.jsonl").write_text(
        json.dumps(
            {
                "event": "run_end",
                "report": {
                    "verification_status": "missing_evidence",
                    "stop_reason": "timeout",
                    "pro_fallback_count": 0,
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    assert analyze_batch(job) != 0
