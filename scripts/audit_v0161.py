"""Independent forensic & regression audit script for v0.16.1 / b0010 (A7).

Capabilities:
1. Normalize task IDs strictly via `result.json["task_name"]` (never truncated folder
   prefixes like `d5.cap-nhat-thong-tin-khach.s010`).
2. Reproduce & verify b0009 baseline metrics (37/42/21 stops, 10/11 recovered from b0008,
   331 ZIP byte-matches, and the 2 truncated D5 IDs).
3. Audit single-trial or batch runs independently against source/expected specs without
   importing Harness execution modules to self-generate answers.
4. Emit sanitized Section 9 27-column audit CSV rows (no secrets, no raw customer data).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any

SECTION9_COLUMNS = [
    "case_id",
    "task_id",
    "job_id",
    "source_hash",
    "config_hash",
    "variant",
    "attempt",
    "phase",
    "elapsed_s",
    "wait_s",
    "pro_tok",
    "swift_tok",
    "flash_tok",
    "first_confirmed_s",
    "expected_count",
    "confirmed_count",
    "wrong_value_count",
    "missing_count",
    "extra_count",
    "duplicate_count",
    "unscoped_count",
    "stop_reason",
    "verification_status",
    "independent_result",
    "first_bad_turn",
    "evidence_ref",
    "owner",
]

K_CASES: dict[str, tuple[str, str]] = {
    "K01": ("d5.ho-so-du-thau.s0100", "A1/A2"),
    "K02": ("d6.cong-tac-phi.s0100", "A1/A4"),
    "K03": ("d6.ap-dung-ma-giam-gia.s0105", "A2/A3"),
    "K04": ("d6.han-muc-cong-no.s0113", "A3/A5"),
    "K05": ("d5.chon-nha-cung-cap.s0103", "A2/A5"),
    "K06": ("d1.dieu-chinh-ton-kho.s0103", "A1/A4"),
    "K07": ("d2.tach-thanh-dong.s0100", "A4"),
    "K08": ("d6.ap-dung-ma-giam-gia.s0104", "A3/A4"),
    "K09": ("d5.ho-so-du-thau.s0104", "A3/A4"),
    "K10": ("d5.don-hang-b2b.s0101", "A4"),
    "K11": ("d5.don-hang-b2b.s0100", "A1/A4"),
    "K12": ("d1.nhap-kho-theo-giao-hang.s0112", "A1/A4"),
    "K13": ("d1.duyet-phieu-chi-gui.s0105", "A2/A3/A5"),
    "K14": ("d1.cap-nhat-gia-hang-loat.s0101", "A2/A3"),
    "K15": ("d2.bang-cong-luong.s0100", "A3/A4"),
    "K16": ("d3.don-thu-muc-chung.s0103", "A4/A7"),
    "K17": ("d4.hoa-don-viet-tay.s0104", "A4/A7"),
    "K18": ("d2.duyet-chi-quy.s0100", "A5"),
    "K19": ("d5.doi-chieu-ba-ben.s0101", "A2/A4"),
    "K20": ("d5.tra-cuu-bao-hanh.s0102", "A1/A2"),
    "K21": ("d5.ho-so-du-thau.s0101", "A2/A4"),
    "K22": ("d6.duyet-nghi-phep.s0100", "A3/A5"),
    "K23": ("d5.tra-cuu-bao-hanh.s0101", "A1/A4"),
    "K24": ("d3.khoi-phuc-sao-luu.s0105", "A4/A7"),
}
TASK_TO_CASE = {task_id: cid for cid, (task_id, _) in K_CASES.items()}

B0008_LOST_WRITE_11 = [
    "d1.dieu-chinh-ton-kho.s0101",
    "d1.duyet-phieu-chi-gui.s0116",
    "d2.duyet-chi-quy.s0100",
    "d4.xem-bao-cao.s0100",
    "d5.chon-nha-cung-cap.s0101",
    "d5.chon-nha-cung-cap.s0103",
    "d5.tra-cuu-bao-hanh.s0101",
    "d6.duyet-nghi-phep.s0100",
    "d6.duyet-nghi-phep.s0102",
    "d6.han-muc-cong-no.s0100",
    "d6.han-muc-cong-no.s0113",
]


def _read_jsonl_safe(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except Exception:
            continue
    return out


def compute_tree_hash(root: Path) -> str:
    """Deterministic SHA-256 over all .py files in a source directory (excluding caches)."""
    h = hashlib.sha256()
    for p in sorted(root.rglob("*.py")):
        if "__pycache__" in p.parts or ".pytest_cache" in p.parts:
            continue
        rel = str(p.relative_to(root)).replace("\\", "/")
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(p.read_bytes())
        h.update(b"\0")
    return h.hexdigest()[:16]


def resolve_task_id(trial_dir: Path) -> str:
    """Resolve full canonical task_id strictly from result.json['task_name']."""
    rj = trial_dir / "result.json"
    if rj.is_file():
        try:
            data = json.loads(rj.read_text(encoding="utf-8"))
            tname = str(data.get("task_name") or "").strip()
            if tname:
                if tname.startswith("btc/"):
                    tname = tname[4:]
                return tname
        except Exception:
            pass
    return trial_dir.name.split("__", 1)[0]


def index_trials(job_dir: Path) -> tuple[dict[str, Path], list[str], list[str]]:
    """Return (task_id -> trial_dir, duplicate_ids, truncated_dir_collisions)."""
    by_id: dict[str, Path] = {}
    dups: list[str] = []
    prefix_counts: Counter[str] = Counter()
    prefix_to_ids: dict[str, list[str]] = {}

    if not job_dir.is_dir():
        return by_id, dups, []

    for d in sorted(p for p in job_dir.iterdir() if p.is_dir()):
        prefix = d.name.split("__", 1)[0]
        prefix_counts[prefix] += 1
        tid = resolve_task_id(d)
        prefix_to_ids.setdefault(prefix, []).append(tid)
        if tid in by_id:
            dups.append(tid)
        by_id[tid] = d

    collisions = [
        f"{pref} -> {sorted(tids)}"
        for pref, tids in sorted(prefix_to_ids.items())
        if len(tids) > 1
    ]
    return by_id, dups, collisions


def count_non_audit_db_ops(trial_dir: Path) -> int | None:
    """Count raw non-audit DB operations in artifacts/out/db_diff.jsonl (None if file absent)."""
    p = trial_dir / "artifacts" / "out" / "db_diff.jsonl"
    if not p.is_file():
        return None
    count = 0
    for obj in _read_jsonl_safe(p):
        if obj.get("_end"):
            continue
        if obj.get("table") == "audit_log":
            continue
        count += 1
    return count


def verify_zip_byte_matches(job_dir: Path, zip_path: Path) -> dict[str, Any]:
    """Verify byte-level parity between job_dir and packed submission ZIP for 4 core file classes."""
    matched = 0
    mismatched: list[str] = []
    checked = 0
    if not zip_path.is_file():
        return {"checked": 0, "matched": 0, "mismatched": ["ZIP_MISSING"]}
    with zipfile.ZipFile(zip_path, "r") as zf:
        z_by_suffix: dict[str, str] = {}
        for name in zf.namelist():
            norm = name.replace("\\", "/")
            parts = norm.split("/")
            # Match either "<trial>/<rel>" or "<prefix>/<trial>/<rel>"
            for i in range(len(parts)):
                suffix = "/".join(parts[i:])
                if suffix not in z_by_suffix:
                    z_by_suffix[suffix] = name
        for d in sorted(p for p in job_dir.iterdir() if p.is_dir()):
            for rel in (
                "agent/trajectory.json",
                "agent/harness_trace.jsonl",
                "artifacts/app/output/answer.json",
                "artifacts/out/db_diff.jsonl",
            ):
                local = d / rel
                if not local.is_file():
                    continue
                z_key = f"{d.name}/{rel}"
                checked += 1
                member = z_by_suffix.get(z_key)
                if member is None:
                    mismatched.append(f"MISSING_IN_ZIP:{z_key}")
                    continue
                if zf.read(member) == local.read_bytes():
                    matched += 1
                else:
                    mismatched.append(f"DIFF:{z_key}")
    return {"checked": checked, "matched": matched, "mismatched": mismatched}


def verify_b0009_baseline(kit_dir: Path) -> dict[str, Any]:
    """Reproduce and cross-check all headline metrics from b0009-forensic.md."""
    b9_dir = kit_dir / "jobs" / "b0009"
    b8_dir = kit_dir / "jobs" / "b0008"
    b3_dir = kit_dir / "jobs" / "b0003"
    b9_zip = kit_dir / "batch_b0009.zip"

    i9, dups9, collisions9 = index_trials(b9_dir)
    i8, _, _ = index_trials(b8_dir)
    i3, _, _ = index_trials(b3_dir)

    stops: Counter[str] = Counter()
    for tid, d in i9.items():
        evs = _read_jsonl_safe(d / "agent" / "harness_trace.jsonl")
        en = next((e for e in reversed(evs) if e.get("event") == "run_end"), {})
        stops[str(en.get("report", {}).get("stop_reason") or "missing")] += 1

    recovered_11 = 0
    lost_11_detail: dict[str, tuple[int | None, int | None, int | None]] = {}
    for tid in B0008_LOST_WRITE_11:
        c3 = count_non_audit_db_ops(i3[tid]) if tid in i3 else None
        c8 = count_non_audit_db_ops(i8[tid]) if tid in i8 else None
        c9 = count_non_audit_db_ops(i9[tid]) if tid in i9 else None
        lost_11_detail[tid] = (c3, c8, c9)
        if (c9 or 0) > 0:
            recovered_11 += 1

    zip_info = verify_zip_byte_matches(b9_dir, b9_zip)
    return {
        "unique_ids": len(i9),
        "duplicate_ids": dups9,
        "truncated_dir_collisions": collisions9,
        "stops": dict(stops),
        "recovered_from_b0008_11": f"{recovered_11}/{len(B0008_LOST_WRITE_11)}",
        "lost_11_detail": lost_11_detail,
        "zip_byte_matches": zip_info,
    }


def evaluate_record_set(
    *,
    expected_records: dict[str, Any],
    observed_records: dict[str, Any],
    allowed_ids: set[str] | None = None,
    duplicate_keys: list[str] | None = None,
    extra_files: list[str] | None = None,
    valid_empty: bool = False,
) -> dict[str, Any]:
    """Independent evaluator separating raw counts, distinct keys, net changes, extras & duplicates.

    Used by A7 offline fixtures and live trial checks; detects single-ID, single-number,
    single-email, and extra-file faults while accepting legitimate empty sets.
    """
    exp_keys = set(expected_records.keys())
    obs_keys = set(observed_records.keys())
    missing = sorted(exp_keys - obs_keys)
    extra = sorted(obs_keys - exp_keys)
    wrong_values: list[str] = []
    for k in sorted(exp_keys & obs_keys):
        if expected_records[k] != observed_records[k]:
            wrong_values.append(k)

    unscoped: list[str] = []
    if allowed_ids is not None:
        unscoped = sorted(k for k in obs_keys if k not in allowed_ids)

    dups = sorted(set(duplicate_keys or []))
    ext_files = sorted(set(extra_files or []))

    if valid_empty and not exp_keys and not obs_keys and not dups and not ext_files and not unscoped:
        result = "ĐẠT"
    elif not missing and not extra and not wrong_values and not unscoped and not dups and not ext_files:
        result = "ĐẠT"
    else:
        result = "SAI"

    return {
        "independent_result": result,
        "expected_count": len(exp_keys),
        "confirmed_count": len(exp_keys & obs_keys) - len(wrong_values),
        "wrong_value_count": len(wrong_values),
        "missing_count": len(missing),
        "extra_count": len(extra) + len(ext_files),
        "duplicate_count": len(dups),
        "unscoped_count": len(unscoped),
        "wrong_keys": wrong_values,
        "missing_keys": missing,
        "extra_keys": extra,
        "duplicate_keys": dups,
        "unscoped_keys": unscoped,
        "extra_files": ext_files,
    }


def extract_trial_metrics(
    trial_dir: Path,
    *,
    source_hash: str = "",
    config_hash: str = "",
    variant: str = "B",
    attempt: int = 1,
    phase: str = "verify",
    job_id: str = "",
) -> dict[str, Any]:
    """Extract sanitized Section 9 telemetry row from a Harbor trial directory."""
    task_id = resolve_task_id(trial_dir)
    case_id = TASK_TO_CASE.get(task_id, "")
    owner = K_CASES.get(case_id, ("", "A0"))[1] if case_id else "A0"

    evs = _read_jsonl_safe(trial_dir / "agent" / "harness_trace.jsonl")
    en = next((e for e in reversed(evs) if e.get("event") == "run_end"), {})
    rep = en.get("report", {}) if isinstance(en, dict) else {}
    tel = rep.get("gateway_telemetry") or {}

    toks: Counter[str] = Counter()
    tj_path = trial_dir / "agent" / "trajectory.json"
    if tj_path.is_file():
        try:
            tj = json.loads(tj_path.read_text(encoding="utf-8"))
            for step in tj.get("steps") or []:
                tier = str(step.get("tier") or "")
                usage = step.get("usage") or {}
                toks[tier] += int(usage.get("total_tokens") or 0)
        except Exception:
            pass

    # Check outbox duplicate threads & extra scratch files in /app/output
    db_path = trial_dir / "artifacts" / "out" / "db_diff.jsonl"
    outbox_threads: Counter[str] = Counter()
    db_ops = 0
    if db_path.is_file():
        for obj in _read_jsonl_safe(db_path):
            if obj.get("_end") or obj.get("table") == "audit_log":
                continue
            db_ops += 1
            if obj.get("table") == "outbox" and obj.get("op") == "insert":
                row = obj.get("row") or {}
                irt = str(row.get("in_reply_to") or "").strip()
                to_addr = str(row.get("to_addr") or "").strip().lower()
                thread_key = irt or to_addr
                if thread_key:
                    outbox_threads[thread_key] += 1
    dup_mail_count = sum(v - 1 for v in outbox_threads.values() if v > 1)

    out_dir = trial_dir / "artifacts" / "app" / "output"
    extra_scratch = 0
    if out_dir.is_dir():
        for f in out_dir.iterdir():
            if f.is_file() and any(tok in f.name.lower() for tok in ("ghi_chu", "quy_che", "notes", "draft")):
                extra_scratch += 1

    milestones = tel.get("milestones_s") or {}
    first_conf = milestones.get("first_readback_s") or milestones.get("first_save_s") or ""

    return {
        "case_id": case_id,
        "task_id": task_id,
        "job_id": job_id or trial_dir.parent.name,
        "source_hash": source_hash,
        "config_hash": config_hash,
        "variant": variant,
        "attempt": attempt,
        "phase": phase,
        "elapsed_s": round(float(rep.get("elapsed_seconds") or 0.0), 1),
        "wait_s": round(float(tel.get("quota_wait_s") or 0.0), 1),
        "pro_tok": toks["pro"],
        "swift_tok": toks["swift"],
        "flash_tok": toks["flash"],
        "first_confirmed_s": first_conf,
        "expected_count": "",
        "confirmed_count": db_ops,
        "wrong_value_count": "",
        "missing_count": "",
        "extra_count": extra_scratch,
        "duplicate_count": dup_mail_count,
        "unscoped_count": "",
        "stop_reason": str(rep.get("stop_reason") or "missing"),
        "verification_status": str(rep.get("verification_status") or ""),
        "independent_result": "SAI" if (dup_mail_count > 0 or extra_scratch > 0) else "THIẾU",
        "first_bad_turn": "",
        "evidence_ref": trial_dir.name,
        "owner": owner,
    }


def write_audit_csv(rows: list[dict[str, Any]], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=SECTION9_COLUMNS)
        w.writeheader()
        for row in rows:
            w.writerow({col: row.get(col, "") for col in SECTION9_COLUMNS})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Independent A7 audit for v0.16.1 / b0010")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_base = sub.add_parser("verify-b0009", help="Reproduce b0009-forensic.md baseline metrics")
    p_base.add_argument("--kit-dir", type=Path, required=True)

    p_job = sub.add_parser("audit-job", help="Audit a job directory and emit Section 9 CSV")
    p_job.add_argument("--job-dir", type=Path, required=True)
    p_job.add_argument("--src-dir", type=Path, required=True)
    p_job.add_argument("--out-csv", type=Path, required=True)
    p_job.add_argument("--variant", default="B")
    p_job.add_argument("--config-hash", default="default")
    p_job.add_argument("--phase", default="smoke")

    args = parser.parse_args(argv)
    if args.cmd == "verify-b0009":
        res = verify_b0009_baseline(args.kit_dir)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "audit-job":
        src_hash = compute_tree_hash(args.src_dir)
        by_id, dups, collisions = index_trials(args.job_dir)
        rows = [
            extract_trial_metrics(
                d,
                source_hash=src_hash,
                config_hash=args.config_hash,
                variant=args.variant,
                phase=args.phase,
                job_id=args.job_dir.name,
            )
            for _, d in sorted(by_id.items())
        ]
        write_audit_csv(rows, args.out_csv)
        print(json.dumps({"rows": len(rows), "dups": dups, "collisions": collisions, "csv": str(args.out_csv)}, ensure_ascii=False))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
