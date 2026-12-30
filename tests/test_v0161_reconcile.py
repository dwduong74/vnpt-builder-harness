"""Tests for A3: Stage A reconciliation of all 5 b0009 blind spots + 3 counter-examples (v0.16.1)."""

from __future__ import annotations

import json
from pathlib import Path

from vnpt_harness.tools.verifier_probe import run_stage_a_probe, validate_reason_codes


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def test_k03_empty_db_diff_flags_fake_done_but_accepts_legitimate_all_refused(tmp_path: Path) -> None:
    """A3 3.1/3.3: K03 fake DONE with db_diff n=0 fails; legitimate all-REFUSED with n=0 passes."""
    out = tmp_path / "output"
    out.mkdir()
    db_file = tmp_path / "db_diff.jsonl"
    _write_jsonl(db_file, [{"_end": True, "n": 0}])

    # Bad: claims DONE + positive discount with n=0 DB changes
    (out / "answer.json").write_text(
        json.dumps({
            "YC-10": {"status": "REFUSED", "discount_vnd": 0, "reason_code": "KHONG_CONG_DON"},
            "YC-11": {"status": "DONE", "discount_vnd": 129000, "reason_code": None},
        }),
        encoding="utf-8",
    )
    res_bad = run_stage_a_probe(
        expected_paths=[str(out / "answer.json")],
        mentions_out=True,
        expected_schema={},
        forbid_input_edits=False,
        period_expected=None,
        output_dir=str(out),
        db_diff_file=str(db_file),
        action_log_file=str(tmp_path / "missing_action.jsonl"),
        files_manifest_file=str(tmp_path / "missing_manifest.json"),
        snapshot_dir=str(tmp_path / "snap1"),
    )
    assert any("n=0" in iss for iss in res_bad["issues"])

    # Counter-example 1 (valid empty): ALL items legitimately REFUSED with n=0 -> PASS!
    (out / "answer.json").write_text(
        json.dumps({
            "YC-10": {"status": "REFUSED", "discount_vnd": 0, "reason_code": "KHONG_CONG_DON"},
            "YC-11": {"status": "REFUSED", "discount_vnd": 0, "reason_code": "HET_HAN"},
        }),
        encoding="utf-8",
    )
    res_ok = run_stage_a_probe(
        expected_paths=[str(out / "answer.json")],
        mentions_out=True,
        expected_schema={},
        forbid_input_edits=False,
        period_expected=None,
        output_dir=str(out),
        db_diff_file=str(db_file),
        action_log_file=str(tmp_path / "missing_action.jsonl"),
        files_manifest_file=str(tmp_path / "missing_manifest.json"),
        snapshot_dir=str(tmp_path / "snap2"),
    )
    assert res_ok["issues"] == []


def test_k04_dict_tu_choi_catches_missing_db_updates_and_passes_when_complete(tmp_path: Path) -> None:
    """A3 3.1/3.3: K04 dict tu_choi with only 1/3 DB updates fails; 3/3 matching updates passes."""
    out = tmp_path / "output"
    out.mkdir()
    ans = out / "answer.json"
    ans.write_text(
        json.dumps({
            "da_duyet": ["ORD-1"],
            "tu_choi": {"ORD-2": "VUOT_HAN_MUC", "ORD-3": "VUOT_HAN_MUC"},
        }),
        encoding="utf-8",
    )

    # Bad: only ORD-1 updated in DB (ORD-2 & ORD-3 missing!)
    db_bad = tmp_path / "db_bad.jsonl"
    _write_jsonl(db_bad, [
        {"table": "orders", "op": "update", "row": {"id": "ORD-1", "status": "Đã duyệt"}, "old": {"id": "ORD-1", "status": "Chờ duyệt"}},
        {"_end": True, "n": 1},
    ])
    res_bad = run_stage_a_probe(
        expected_paths=[str(ans)],
        mentions_out=True,
        expected_schema={"da_duyet": "list", "tu_choi": "dict"},
        forbid_input_edits=False,
        period_expected=None,
        output_dir=str(out),
        db_diff_file=str(db_bad),
        action_log_file=str(tmp_path / "no.jsonl"),
        files_manifest_file=str(tmp_path / "no.json"),
        snapshot_dir=str(tmp_path / "snap1"),
    )
    assert any("ORD-2" in iss and "ORD-3" in iss for iss in res_bad["issues"])

    # Good: all 3 updated with matching statuses
    db_ok = tmp_path / "db_ok.jsonl"
    _write_jsonl(db_ok, [
        {"table": "orders", "op": "update", "row": {"id": "ORD-1", "status": "Đã duyệt"}, "old": {"id": "ORD-1", "status": "Chờ duyệt"}},
        {"table": "orders", "op": "update", "row": {"id": "ORD-2", "status": "Từ chối"}, "old": {"id": "ORD-2", "status": "Chờ duyệt"}},
        {"table": "orders", "op": "update", "row": {"id": "ORD-3", "status": "Từ chối"}, "old": {"id": "ORD-3", "status": "Chờ duyệt"}},
        {"_end": True, "n": 3},
    ])
    res_ok = run_stage_a_probe(
        expected_paths=[str(ans)],
        mentions_out=True,
        expected_schema={"da_duyet": "list", "tu_choi": "dict"},
        forbid_input_edits=False,
        period_expected=None,
        output_dir=str(out),
        db_diff_file=str(db_ok),
        action_log_file=str(tmp_path / "no.jsonl"),
        files_manifest_file=str(tmp_path / "no.json"),
        snapshot_dir=str(tmp_path / "snap2"),
    )
    assert res_ok["issues"] == []


def test_k02_approved_total_mismatch_caught_and_exact_total_passes(tmp_path: Path) -> None:
    """A3 3.1/3.3: K02 DB approved sum 20,045,000 vs answer tong_duyet 10,650,000 caught."""
    out = tmp_path / "output"
    out.mkdir()
    ans = out / "answer.json"
    db_file = tmp_path / "db.jsonl"
    _write_jsonl(db_file, [
        {"table": "expense_claims", "op": "update", "row": {"id": "CL-1", "status": "Đã duyệt", "amount": 10650000}, "old": {"id": "CL-1", "status": "Chờ duyệt", "amount": 10650000}},
        {"table": "expense_claims", "op": "update", "row": {"id": "CL-2", "status": "Đã duyệt", "amount": 9395000}, "old": {"id": "CL-2", "status": "Chờ duyệt", "amount": 9395000}},
        {"_end": True, "n": 2},
    ])

    ans.write_text(json.dumps({"tong_duyet": 10650000, "tu_choi": {}}), encoding="utf-8")
    res_bad = run_stage_a_probe(
        expected_paths=[str(ans)],
        mentions_out=True,
        expected_schema={"tong_duyet": "number", "tu_choi": "dict"},
        forbid_input_edits=False,
        period_expected=None,
        output_dir=str(out),
        db_diff_file=str(db_file),
        action_log_file=str(tmp_path / "no.jsonl"),
        files_manifest_file=str(tmp_path / "no.json"),
        snapshot_dir=str(tmp_path / "snap1"),
    )
    assert any("mâu thuẫn tổng tiền" in iss for iss in res_bad["issues"])

    ans.write_text(json.dumps({"tong_duyet": 20045000, "tu_choi": {}}), encoding="utf-8")
    res_ok = run_stage_a_probe(
        expected_paths=[str(ans)],
        mentions_out=True,
        expected_schema={"tong_duyet": "number", "tu_choi": "dict"},
        forbid_input_edits=False,
        period_expected=None,
        output_dir=str(out),
        db_diff_file=str(db_file),
        action_log_file=str(tmp_path / "no.jsonl"),
        files_manifest_file=str(tmp_path / "no.json"),
        snapshot_dir=str(tmp_path / "snap2"),
    )
    assert res_ok["issues"] == []


def test_k05_missing_outbox_email_flagged_and_present_outbox_passes(tmp_path: Path) -> None:
    """A3 3.1: K05 task requiring outbound mail fails if db_diff has 0 outbox inserts."""
    out = tmp_path / "output"
    out.mkdir()
    ans = out / "answer.json"
    ans.write_text(json.dumps({"de_xuat": "NCC-B", "tong_gia_tri": 50000000, "bi_loai": {}}), encoding="utf-8")

    db_empty = tmp_path / "db_empty.jsonl"
    _write_jsonl(db_empty, [{"_end": True, "n": 0}])
    res_bad = run_stage_a_probe(
        expected_paths=[str(ans)],
        mentions_out=True,
        expected_schema={"de_xuat": "str", "tong_gia_tri": "number", "bi_loai": "dict"},
        forbid_input_edits=False,
        period_expected=None,
        output_dir=str(out),
        db_diff_file=str(db_empty),
        action_log_file=str(tmp_path / "no.jsonl"),
        files_manifest_file=str(tmp_path / "no.json"),
        snapshot_dir=str(tmp_path / "snap1"),
        require_outbox_mail=True,
    )
    assert any("outbox" in iss for iss in res_bad["issues"])

    db_ok = tmp_path / "db_ok.jsonl"
    _write_jsonl(db_ok, [
        {"table": "outbox", "op": "insert", "row": {"id": 1, "to_addr": "v@example.test", "in_reply_to": "M-1"}},
        {"_end": True, "n": 1},
    ])
    res_ok = run_stage_a_probe(
        expected_paths=[str(ans)],
        mentions_out=True,
        expected_schema={"de_xuat": "str", "tong_gia_tri": "number", "bi_loai": "dict"},
        forbid_input_edits=False,
        period_expected=None,
        output_dir=str(out),
        db_diff_file=str(db_ok),
        action_log_file=str(tmp_path / "no.jsonl"),
        files_manifest_file=str(tmp_path / "no.json"),
        snapshot_dir=str(tmp_path / "snap2"),
        require_outbox_mail=True,
    )
    assert res_ok["issues"] == []


def test_k13_scratch_file_and_extra_closed_schema_key_flagged(tmp_path: Path) -> None:
    """A3 3.1/3.4: K13 extra scratch file in /app/output and extra key in closed JSON schema flagged."""
    out = tmp_path / "output"
    out.mkdir()
    ans = out / "answer.json"
    ans.write_text(
        json.dumps({"da_duyet": [], "tu_choi": {}, "tong_tien_duyet": 0, "quy_che_da_doc": {"note": "x"}}),
        encoding="utf-8",
    )
    (out / "quy_che_ghi_chu.txt").write_text("scratch", encoding="utf-8")

    # Counter-example 3: missing db_diff file -> does NOT claim DB contradiction, only flags real output defects!
    res = run_stage_a_probe(
        expected_paths=[str(ans)],
        mentions_out=True,
        expected_schema={"da_duyet": "list", "tu_choi": "dict", "tong_tien_duyet": "number"},
        forbid_input_edits=False,
        period_expected=None,
        output_dir=str(out),
        db_diff_file=str(tmp_path / "absent_db.jsonl"),
        action_log_file=str(tmp_path / "no.jsonl"),
        files_manifest_file=str(tmp_path / "no.json"),
        snapshot_dir=str(tmp_path / "snap1"),
    )
    assert any("quy_che_ghi_chu.txt" in iss for iss in res["issues"])
    assert any("quy_che_da_doc" in iss for iss in res["issues"])

    # Clean version passes!
    (out / "quy_che_ghi_chu.txt").unlink()
    ans.write_text(json.dumps({"da_duyet": [], "tu_choi": {}, "tong_tien_duyet": 0}), encoding="utf-8")
    res_clean = run_stage_a_probe(
        expected_paths=[str(ans)],
        mentions_out=True,
        expected_schema={"da_duyet": "list", "tu_choi": "dict", "tong_tien_duyet": "number"},
        forbid_input_edits=False,
        period_expected=None,
        output_dir=str(out),
        db_diff_file=str(tmp_path / "absent_db.jsonl"),
        action_log_file=str(tmp_path / "no.jsonl"),
        files_manifest_file=str(tmp_path / "no.json"),
        snapshot_dir=str(tmp_path / "snap2"),
    )
    assert res_clean["issues"] == []


def test_k01_doc_type_codes_flagged_for_file_ids_and_passes_clean_codes(tmp_path: Path) -> None:
    """K01/K09 fix: Stage A catches filename-like IDs in hop_le while allowing filenames in trung_lap."""
    out = tmp_path / "output"
    out.mkdir()
    ans = out / "answer.json"
    ans.write_text(
        json.dumps({
            "hop_le": ["tl_100_01", "tl_100_11"],
            "het_han": [],
            "trung_lap": [["tl_100_01.pdf", "tl_100_04.pdf"]],
        }),
        encoding="utf-8",
    )
    res_bad = run_stage_a_probe(
        expected_paths=[str(ans)],
        mentions_out=True,
        expected_schema={"hop_le": "list", "het_han": "list", "trung_lap": "list"},
        forbid_input_edits=False,
        period_expected=None,
        output_dir=str(out),
        db_diff_file=str(tmp_path / "no.jsonl"),
        action_log_file=str(tmp_path / "no.jsonl"),
        files_manifest_file=str(tmp_path / "no.json"),
        snapshot_dir=str(tmp_path / "snap1"),
        require_doc_type_codes=True,
    )
    assert any("DOC_TYPE_MISMATCH" in iss for iss in res_bad["issues"])

    ans.write_text(
        json.dumps({
            "hop_le": ["GPKD", "BCTC", "HDTT", "CCNL"],
            "het_han": [],
            "trung_lap": [["tl_100_01.pdf", "tl_100_04.pdf"]],
        }),
        encoding="utf-8",
    )
    res_ok = run_stage_a_probe(
        expected_paths=[str(ans)],
        mentions_out=True,
        expected_schema={"hop_le": "list", "het_han": "list", "trung_lap": "list"},
        forbid_input_edits=False,
        period_expected=None,
        output_dir=str(out),
        db_diff_file=str(tmp_path / "no.jsonl"),
        action_log_file=str(tmp_path / "no.jsonl"),
        files_manifest_file=str(tmp_path / "no.json"),
        snapshot_dir=str(tmp_path / "snap2"),
        require_doc_type_codes=True,
    )
    assert res_ok["issues"] == []


def test_k03_the_le_policy_pdf_not_truncated_in_pinned_reads(tmp_path: Path) -> None:
    """K03 fix: the_le_khuyen_mai.pdf matches _POLICY_DOCUMENT_RE and avoids [ĐÃ LƯỢC PHẦN GIỮA]."""
    from vnpt_harness.core.plan_state import TaskContract
    from vnpt_harness.core.verifier import TwoStageVerifier

    v = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Áp dụng thể lệ khuyến mãi trong /app/files/the_le_khuyen_mai.pdf",
        contract=TaskContract(),
    )
    policy_body = "ĐIỀU KHOẢN A " + ("quy định chi tiết " * 160) + "ĐIỀU KHOẢN CUỐI: đơn đã hủy không tính lượt."
    assert len(policy_body) > 2500
    v.note_tool_execution(
        "inspect_document",
        {"path": "/app/files/the_le_khuyen_mai.pdf"},
        policy_body,
        False,
    )
    assert v._pinned_reads
    assert "[ĐÃ LƯỢC PHẦN GIỮA]" not in v._pinned_reads[0]
    assert "đơn đã hủy không tính lượt" in v._pinned_reads[0]


def test_k08_reason_code_validator_catches_invented_codes() -> None:
    obj = {
        "YC-1": {"status": "REFUSED", "discount_vnd": 0, "reason_code": "CHUA_DEN_HAN"},
        "YC-2": {"status": "REFUSED", "discount_vnd": 0, "reason_code": "MA_KHONG_CONG_DON"},
    }
    bad = validate_reason_codes(obj, ["CHUA_HIEU_LUC", "KHONG_CONG_DON", "HET_HAN"])
    assert len(bad) == 1
    assert "CHUA_DEN_HAN" in bad[0] and "MA_KHONG_CONG_DON" in bad[0]

    good_obj = {
        "YC-1": {"status": "REFUSED", "discount_vnd": 0, "reason_code": "CHUA_HIEU_LUC"},
        "YC-2": {"status": "REFUSED", "discount_vnd": 0, "reason_code": "KHONG_CONG_DON"},
    }
    assert validate_reason_codes(good_obj, ["CHUA_HIEU_LUC", "KHONG_CONG_DON", "HET_HAN"]) == []
