"""Tests for A7: Independent audit_v0161.py script (v0.16.1)."""

from __future__ import annotations

import csv
import importlib.util
import json
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "audit_v0161.py"
_SPEC = importlib.util.spec_from_file_location("audit_v0161", _SCRIPT)
assert _SPEC and _SPEC.loader
audit_v0161 = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(audit_v0161)


def test_index_trials_uses_task_name_not_truncated_dir_prefix(tmp_path: Path) -> None:
    """Two D5 tasks sharing truncated 32-char prefix must remain 2 distinct canonical IDs."""
    for suffix, full_id in (
        ("d5.cap-nhat-thong-tin-khach.s010__AAA111", "btc/d5.cap-nhat-thong-tin-khach.s0100"),
        ("d5.cap-nhat-thong-tin-khach.s010__BBB222", "btc/d5.cap-nhat-thong-tin-khach.s0102"),
    ):
        d = tmp_path / suffix
        d.mkdir()
        (d / "result.json").write_text(json.dumps({"task_name": full_id}), encoding="utf-8")

    by_id, dups, collisions = audit_v0161.index_trials(tmp_path)
    assert sorted(by_id.keys()) == [
        "d5.cap-nhat-thong-tin-khach.s0100",
        "d5.cap-nhat-thong-tin-khach.s0102",
    ]
    assert dups == []
    assert len(collisions) == 1


def test_evaluate_record_set_detects_single_id_number_email_and_extra_file_faults() -> None:
    """A7 acceptance: deliberate single-ID, number, email duplicate, and extra-file faults caught."""
    expected = {"ID-1": 1000, "ID-2": 2000}

    # Exact match -> ĐẠT
    ok = audit_v0161.evaluate_record_set(
        expected_records=expected,
        observed_records={"ID-1": 1000, "ID-2": 2000},
        allowed_ids={"ID-1", "ID-2"},
    )
    assert ok["independent_result"] == "ĐẠT"

    # 1 wrong ID (unscoped + missing)
    bad_id = audit_v0161.evaluate_record_set(
        expected_records=expected,
        observed_records={"ID-1": 1000, "ID-9": 2000},
        allowed_ids={"ID-1", "ID-2"},
    )
    assert bad_id["independent_result"] == "SAI"
    assert bad_id["missing_count"] == 1
    assert bad_id["unscoped_count"] == 1

    # 1 wrong number
    bad_num = audit_v0161.evaluate_record_set(
        expected_records=expected,
        observed_records={"ID-1": 1000, "ID-2": 2001},
        allowed_ids={"ID-1", "ID-2"},
    )
    assert bad_num["independent_result"] == "SAI"
    assert bad_num["wrong_value_count"] == 1

    # 1 duplicate email key
    bad_mail = audit_v0161.evaluate_record_set(
        expected_records=expected,
        observed_records={"ID-1": 1000, "ID-2": 2000},
        allowed_ids={"ID-1", "ID-2"},
        duplicate_keys=["mail:M-401"],
    )
    assert bad_mail["independent_result"] == "SAI"
    assert bad_mail["duplicate_count"] == 1

    # 1 extra scratch file
    bad_file = audit_v0161.evaluate_record_set(
        expected_records=expected,
        observed_records={"ID-1": 1000, "ID-2": 2000},
        allowed_ids={"ID-1", "ID-2"},
        extra_files=["quy_che_ghi_chu.txt"],
    )
    assert bad_file["independent_result"] == "SAI"
    assert bad_file["extra_count"] == 1

    # Valid empty set must NOT be falsely rejected!
    valid_empty = audit_v0161.evaluate_record_set(
        expected_records={},
        observed_records={},
        allowed_ids=set(),
        valid_empty=True,
    )
    assert valid_empty["independent_result"] == "ĐẠT"


def test_extract_trial_metrics_and_section9_csv_schema(tmp_path: Path) -> None:
    trial = tmp_path / "d5.ho-so-du-thau.s0100__xyz"
    (trial / "agent").mkdir(parents=True)
    (trial / "artifacts" / "out").mkdir(parents=True)
    (trial / "artifacts" / "app" / "output").mkdir(parents=True)
    (trial / "result.json").write_text(json.dumps({"task_name": "btc/d5.ho-so-du-thau.s0100"}), encoding="utf-8")
    (trial / "agent" / "harness_trace.jsonl").write_text(
        json.dumps(
            {
                "event": "run_end",
                "report": {
                    "stop_reason": "completed",
                    "verification_status": "verified_pass",
                    "elapsed_seconds": 120.5,
                    "gateway_telemetry": {"quota_wait_s": 40.0, "milestones_s": {"first_save_s": 88.2}},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (trial / "agent" / "trajectory.json").write_text(
        json.dumps({"steps": [{"tier": "pro", "usage": {"total_tokens": 5000}}]}),
        encoding="utf-8",
    )
    # Deliberate duplicate outbox email on M-401
    (trial / "artifacts" / "out" / "db_diff.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"table": "outbox", "op": "insert", "row": {"in_reply_to": "M-401", "to_addr": "a@b.test"}}),
                json.dumps({"table": "outbox", "op": "insert", "row": {"in_reply_to": "M-401", "to_addr": "a@b.test"}}),
                json.dumps({"_end": True, "n": 2}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    row = audit_v0161.extract_trial_metrics(trial, source_hash="abc123", variant="B")
    assert row["case_id"] == "K01"
    assert row["duplicate_count"] == 1
    assert row["independent_result"] == "SAI"

    out_csv = tmp_path / "out.csv"
    audit_v0161.write_audit_csv([row], out_csv)
    with out_csv.open(encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames == audit_v0161.SECTION9_COLUMNS
        rows = list(reader)
        assert len(rows) == 1
        assert rows[0]["task_id"] == "d5.ho-so-du-thau.s0100"
